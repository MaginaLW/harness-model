"""POSIX handle, atomicity, and failure contracts plus POSIX real-FS integration."""

from __future__ import annotations

import errno
import importlib
import json
import os
import stat
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from initialization_helpers import fixture_git as git

from aiflow.errors import AiflowError
from aiflow.resource_bundle import RESOURCE_KINDS, build_bundle

ROOT = Path(__file__).resolve().parents[2]
FAKE_ROOT = ROOT / "synthetic-posix-fixture"
SOURCE = ROOT / "src/aiflow/initialization_posix.py"
try:
    SOURCE.lstat()
except FileNotFoundError:
    pytestmark = pytest.mark.skip(reason="initialization POSIX helper is not implemented")
else:
    posix_fs = importlib.import_module("aiflow.initialization_posix")
    if posix_fs.__file__ is None or Path(posix_fs.__file__).resolve() != SOURCE.resolve():
        raise ImportError("initialization POSIX helper is not from the tested checkout")


class FakePosixApi:
    """In-memory POSIX fd/inode simulator with no host filesystem side effects."""

    O_NOFOLLOW, O_DIRECTORY, O_CLOEXEC = 0x20000, 0x10000, 0x80000
    O_RDONLY, O_RDWR, O_CREAT, O_EXCL = 0x0, 0x2, 0x40, 0x80

    def __init__(self, *, include_fstatvfs: bool = True) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.inodes: dict[int, dict[str, Any]] = {}
        self.fds: dict[int, dict[str, Any]] = {}
        self.fail: dict[str, OSError] = {}
        self.next_inode, self.next_fd, self.partial_write = 100, 10, False
        self.override_mode: int | None = None
        self.override_after_link_links: int | None = None
        self.override_after_link_inode: int | None = None
        self.bad_read_return: Any = None
        self.bad_open_return: Any = None
        self.namemax, self.fs_flags = 255, 4096
        if include_fstatvfs:
            self.fstatvfs = self._wrap("fstatvfs", self._fstatvfs)
        for name in (
            "open",
            "mkdir",
            "link",
            "unlink",
            "fstat",
            "fsync",
            "lseek",
            "read",
            "write",
            "close",
        ):
            setattr(self, name, self._wrap(name, getattr(self, f"_{name}")))
        self._seed_path(FAKE_ROOT)

    def _wrap(self, name: str, func: Any) -> Any:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, args, kwargs))
            if name in self.fail:
                raise self.fail[name]
            return func(*args, **kwargs)

        return wrapped

    def _alloc(self, mode: int, content: bytes = b"") -> int:
        ino = self.next_inode
        self.next_inode += 1
        self.inodes[ino] = {
            "mode": mode,
            "links": 2 if stat.S_ISDIR(mode) else 1,
            "content": content,
            "children": {} if stat.S_ISDIR(mode) else None,
        }
        return ino

    def _seed_path(self, path: Path) -> int:
        if not hasattr(self, "_root_inode"):
            self._root_inode = self._alloc(stat.S_IFDIR | 0o755)
        cur = self._root_inode
        for part in path.parts[1:]:
            children = self.inodes[cur]["children"]
            cur = children.setdefault(part, self._alloc(stat.S_IFDIR | 0o755))
        return cur

    def seed_file(self, path: Path, content: bytes = b"", *, mode: int | None = None) -> int:
        ino = self._alloc((stat.S_IFREG | 0o644) if mode is None else mode, content)
        self.inodes[self._seed_path(path.parent)]["children"][path.name] = ino
        return ino

    def seed_symlink(self, path: Path) -> int:
        ino = self._alloc(stat.S_IFLNK | 0o777, b"target")
        self.inodes[self._seed_path(path.parent)]["children"][path.name] = ino
        return ino

    def _resolve(self, path_str: str) -> int:
        parts = list(Path(path_str).parts)
        cur = self._root_inode
        for part in parts[1:-1]:
            children = self.inodes[cur]["children"]
            if children is None or part not in children:
                raise FileNotFoundError(errno.ENOENT, part)
            cur = children[part]
            if stat.S_ISLNK(self.inodes[cur]["mode"]):
                raise OSError(errno.ELOOP, "symlink")
        children = self.inodes[cur]["children"]
        if len(parts) == 1:
            return cur
        if children is None or parts[-1] not in children:
            raise FileNotFoundError(errno.ENOENT, path_str)
        return children[parts[-1]]

    def _open(self, path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        del mode
        if self.bad_open_return is not None:
            return self.bad_open_return
        if dir_fd is not None:
            children = self.inodes[self.fds[dir_fd]["inode"]]["children"]
            if children is None:
                raise NotADirectoryError(errno.ENOTDIR, "not dir")
            if flags & self.O_CREAT:
                if path in children and (flags & self.O_EXCL):
                    raise FileExistsError(errno.EEXIST, path)
                ino = children.setdefault(path, self._alloc(stat.S_IFREG | 0o644))
            elif path not in children:
                raise FileNotFoundError(errno.ENOENT, path)
            else:
                ino = children[path]
        else:
            ino = self._resolve(path)
        node = self.inodes[ino]
        if (flags & self.O_NOFOLLOW) and stat.S_ISLNK(node["mode"]):
            raise OSError(errno.ELOOP, "symlink")
        if (flags & self.O_DIRECTORY) and not stat.S_ISDIR(node["mode"]):
            raise NotADirectoryError(errno.ENOTDIR, "not dir")
        fd = self.next_fd
        self.next_fd += 1
        self.fds[fd] = {"inode": ino, "flags": flags, "pos": 0}
        return fd

    def _mkdir(self, path: str, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
        del mode
        children = self.inodes[self.fds[dir_fd]["inode"]]["children"]
        if children is None:
            raise NotADirectoryError(errno.ENOTDIR, "not dir")
        if path in children:
            raise FileExistsError(errno.EEXIST, path)
        children[path] = self._alloc(stat.S_IFDIR | 0o755)

    def _link(
        self, src: str, dst: str, *, src_dir_fd: int | None = None, dst_dir_fd: int | None = None
    ) -> None:
        sc = self.inodes[self.fds[src_dir_fd]["inode"]]["children"]
        dc = self.inodes[self.fds[dst_dir_fd]["inode"]]["children"]
        if src not in sc:
            raise FileNotFoundError(errno.ENOENT, src)
        if dst in dc:
            raise FileExistsError(errno.EEXIST, dst)
        ino = dc[dst] = sc[src]
        self.inodes[ino]["links"] += 1
        if self.override_after_link_links is not None:
            self.inodes[ino]["links"] = self.override_after_link_links + 1
        if self.override_after_link_inode is not None:
            for rec in self.fds.values():
                if rec["inode"] == ino:
                    rec["inode"] = self.override_after_link_inode
                    self.inodes[self.override_after_link_inode] = {
                        "mode": stat.S_IFREG | 0o644,
                        "links": 1,
                        "content": b"",
                        "children": None,
                    }

    def _unlink(self, path: str, *, dir_fd: int | None = None) -> None:
        children = self.inodes[self.fds[dir_fd]["inode"]]["children"]
        if path not in children:
            raise FileNotFoundError(errno.ENOENT, path)
        self.inodes[children.pop(path)]["links"] -= 1

    def _fstat(self, fd: int) -> SimpleNamespace:
        node = self.inodes[ino := self.fds[fd]["inode"]]
        return SimpleNamespace(
            st_mode=self.override_mode if self.override_mode is not None else node["mode"],
            st_dev=777,
            st_ino=ino,
            st_nlink=node["links"],
            st_size=len(node["content"]),
        )

    def _fstatvfs(self, fd: int) -> SimpleNamespace:
        return SimpleNamespace(f_flag=self.fs_flags, f_namemax=self.namemax)

    def _fsync(self, fd: int) -> None:
        if fd not in self.fds:
            raise OSError(errno.EBADF, "bad fd")

    def _lseek(self, fd: int, pos: int, how: int) -> int:
        self.fds[fd]["pos"] = pos
        return pos

    def _read(self, fd: int, amount: int) -> bytes:
        if self.bad_read_return is not None:
            return self.bad_read_return
        rec = self.fds[fd]
        chunk = self.inodes[rec["inode"]]["content"][rec["pos"] : rec["pos"] + amount]
        rec["pos"] += len(chunk)
        return chunk

    def _write(self, fd: int, data: bytes) -> int:
        rec = self.fds[fd]
        node = self.inodes[rec["inode"]]
        w = max(0, len(data) - 1) if self.partial_write else len(data)
        p = rec["pos"]
        node["content"] = node["content"][:p] + data[:w] + node["content"][p + w :]
        rec["pos"] += w
        return w

    def _close(self, fd: int) -> None:
        if fd not in self.fds:
            raise OSError(errno.EBADF, "bad fd")
        del self.fds[fd]


@pytest.fixture
def api() -> FakePosixApi:
    return FakePosixApi()


def _patch_os_sys(
    api: FakePosixApi,
    monkeypatch: pytest.MonkeyPatch,
    *,
    os_name="posix",
    impl="cpython",
    ver=(3, 11, 0),
    drop: str | None = None,
) -> None:
    attrs = {n: getattr(api, n) for n in posix_fs._REQUIRED_API} | {
        "name": os_name,
        "fstatvfs": api.fstatvfs,
    }
    if drop:
        attrs.pop(drop, None)
    monkeypatch.setattr(posix_fs, "os", SimpleNamespace(**attrs))
    monkeypatch.setattr(
        posix_fs,
        "sys",
        SimpleNamespace(implementation=SimpleNamespace(name=impl), version_info=ver),
    )


def test_runtime_binding_open_and_unsafe_type_guards(
    api: FakePosixApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    for kw in ({"os_name": "nt"}, {"impl": "pypy"}, {"ver": (3, 10, 9)}, {"drop": "O_NOFOLLOW"}):
        _patch_os_sys(api, monkeypatch, **kw)
        with pytest.raises(AiflowError):
            posix_fs.PosixFilesystem()
    _patch_os_sys(api, monkeypatch)
    fs = posix_fs.PosixFilesystem()
    h = fs.open_directory(FAKE_ROOT)
    assert fs.volume(h)["filesystem"] == "POSIX"
    fs.close(h)
    assert not api.fds

    broken = SimpleNamespace(
        **{n: getattr(api, n) for n in posix_fs._REQUIRED_API if n != "O_CLOEXEC"}
    )
    with pytest.raises(AiflowError):
        posix_fs.PosixFilesystem(api=broken)

    api.seed_file(FAKE_ROOT / "reg", b"data")
    api.seed_symlink(FAKE_ROOT / "link")
    api.seed_file(FAKE_ROOT / "fifo", mode=stat.S_IFIFO | 0o644)
    api.inodes[api.seed_file(FAKE_ROOT / "hardlinked", b"abc")]["links"] = 2
    fs = posix_fs.PosixFilesystem(api=api)
    a, r = fs._pin_ancestor(FAKE_ROOT.parent), fs.open_directory(FAKE_ROOT, share_write=True)
    fs.close(r)
    fs.close(a)
    for fn in (
        lambda: fs._pin_ancestor(FAKE_ROOT / "link"),
        lambda: fs.open_directory(FAKE_ROOT / "reg"),
        lambda: fs.open_file(FAKE_ROOT),
        lambda: fs.open_file(FAKE_ROOT / "fifo"),
        lambda: fs.open_file(FAKE_ROOT / "hardlinked"),
    ):
        with pytest.raises(AiflowError):
            fn()
    api.override_mode = stat.S_IFLNK | 0o777
    with pytest.raises(AiflowError):
        fs.open_file(FAKE_ROOT / "reg")
    assert not api.fds


def test_atomic_create_write_rename_and_guard_validations(api: FakePosixApi) -> None:
    fs = posix_fs.PosixFilesystem(api=api)
    root = fs.open_directory(FAKE_ROOT, share_write=True)
    ai = fs.create_directory(root, ".ai", share_write=True)
    pending = fs.create_file(ai, ".repository-id.pending", allow_rename=True)
    payload = b"11111111-2222-4333-8444-555555555555\n"
    fs.write(pending, payload)
    fs.flush(pending)
    assert fs.read(pending, len(payload)) == payload
    fs.rename_no_replace(pending, FAKE_ROOT / ".ai/repository-id")
    assert fs.identity(pending)["links"] == 1 and fs.read(pending, len(payload)) == payload

    sec = fs.create_file(ai, ".repository-id.pending", allow_rename=True)
    fs.write(sec, b"replacement\n")
    with pytest.raises(AiflowError) as err:
        fs.rename_no_replace(sec, FAKE_ROOT / ".ai/repository-id")
    assert (
        err.value.code == "INITIALIZATION_POSIX_FAILED"
        and err.value.details["errno"] == errno.EEXIST
    )

    large = fs.create_file(root, "large.bin")
    data = b"A" * (130 * 1024)
    fs.write(large, data)
    assert fs.read(large, len(data)) == data
    with pytest.raises(AiflowError):
        fs.read(large, len(data) - 1)
    for h in (large, sec, pending, ai, root):
        fs.close(h)
    assert not api.fds

    parent = fs.open_directory(FAKE_ROOT)
    for name in ("", "..", "../escape", "child/name", "a\0b", "\ud800", "x" * 256):
        with pytest.raises(AiflowError):
            fs.create_file(parent, name)
    for bad_path in (Path("relative/path"), FAKE_ROOT / "a\0b"):
        with pytest.raises(AiflowError):
            fs.open_directory(bad_path)
    for bad_h in (None, True, -1, 999):
        with pytest.raises(AiflowError):
            fs.identity(bad_h)
    fs.close(parent)


def test_io_os_errors_rename_guards_and_volume_fallback(api: FakePosixApi) -> None:
    api.seed_file(FAKE_ROOT / "file", b"x")
    fs = posix_fs.PosixFilesystem(api=api)
    f, root = fs.open_file(FAKE_ROOT / "file", writable=True), fs.open_directory(FAKE_ROOT)
    for fn in (
        lambda: fs.create_directory(f, "s"),
        lambda: fs.write(f, b"x"),
        lambda: fs.write(root, b"d"),
    ):
        with pytest.raises(AiflowError):
            fn()
    api.partial_write = True
    short = fs.create_file(root, "short")
    with pytest.raises(AiflowError):
        fs.write(short, b"hello")
    api.partial_write = False
    for lim in (-1, True, 1024 * 1024 + 1):
        with pytest.raises(AiflowError):
            fs.read(f, lim)
    api.bad_read_return, api.bad_open_return = b"123456", -1
    with pytest.raises(AiflowError):
        fs.read(f, 4)
    with pytest.raises(AiflowError):
        fs.open_file(FAKE_ROOT / "file")
    api.bad_read_return = api.bad_open_return = None
    for h in (short, root, f):
        fs.close(h)

    no_vfs = posix_fs.PosixFilesystem(api=FakePosixApi(include_fstatvfs=False))
    rh = no_vfs.open_directory(FAKE_ROOT)
    assert no_vfs.volume(rh) == {"filesystem": "POSIX", "flags": 0, "max_component": 255}
    no_vfs.close(rh)

    root, item = fs.open_directory(FAKE_ROOT), fs.create_file(fs.open_directory(FAKE_ROOT), "item")
    for op, fn in [
        ("mkdir", lambda: fs.create_directory(root, "d")),
        ("read", lambda: fs.read(item, 4)),
        ("write", lambda: fs.write(item, b"abc")),
        ("fsync", lambda: fs.flush(item)),
        ("fstat", lambda: fs.identity(item)),
        ("fstatvfs", lambda: fs.volume(root)),
        ("close", lambda: fs.close(item)),
    ]:
        api.fail[op] = OSError(errno.EIO, "injected")
        with pytest.raises(AiflowError):
            fn()
        api.fail.clear()

    ai = fs.create_directory(root, ".ai")
    for attr, val in (
        ("fail", {"unlink": OSError(errno.EPERM, "denied")}),
        ("override_after_link_links", 2),
        ("override_after_link_inode", 9999),
    ):
        p = fs.create_file(ai, f".p-{attr}", allow_rename=True)
        setattr(api, attr, val)
        with pytest.raises(AiflowError):
            fs.rename_no_replace(p, FAKE_ROOT / f".ai/dest-{attr}")
        api.fail.clear()
        api.override_after_link_links = api.override_after_link_inode = None
        fs.close(p)


def test_initialization_dispatch_and_real_posix_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import aiflow.initialization as initialization

    bundle, root = tmp_path / "bundle", tmp_path / "repo"
    m, res = build_bundle(ROOT)
    for rel, data in res.items():
        (bundle / rel).parent.mkdir(parents=True, exist_ok=True)
        (bundle / rel).write_bytes(data)
    (bundle / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
    root.mkdir()
    git(root, "init", "--template=", "-b", "feature")
    (root / "pyproject.toml").write_bytes(b'[project]\nname = "posix-d"\nversion = "0.0.0"\n')
    (root / "app.py").write_bytes(b'"""fixture."""\n')
    git(root, "add", "pyproject.toml", "app.py")
    git(
        root,
        "-c",
        "user.name=AI Flow Test",
        "-c",
        "user.email=init@example.invalid",
        "commit",
        "-m",
        "baseline",
    )

    proposal = initialization.preview_initialization(root, bundle_root=bundle)
    decision = initialization.build_policy_review(proposal, "independent-test-reviewer")

    class FakePosixBackend(posix_fs.PosixFilesystem):
        def __init__(self) -> None:
            fake = FakePosixApi()
            for anc in (*reversed(root.parents), root):
                ino, real = fake._seed_path(anc), anc.lstat()
                fake.inodes[ino]["real_dev"], fake.inodes[ino]["real_ino"] = (
                    real.st_dev,
                    real.st_ino,
                )
            orig = fake._fstat
            fake._fstat = lambda fd: SimpleNamespace(
                st_mode=orig(fd).st_mode,
                st_dev=fake.inodes[fake.fds[fd]["inode"]].get("real_dev", orig(fd).st_dev),
                st_ino=fake.inodes[fake.fds[fd]["inode"]].get("real_ino", orig(fd).st_ino),
                st_nlink=orig(fd).st_nlink,
                st_size=orig(fd).st_size,
            )
            fake.fstat = fake._wrap("fstat", fake._fstat)
            super().__init__(api=fake)

        def volume(self, handle: int) -> dict[str, str | int]:
            return {"filesystem": "FAT32", "flags": 0, "max_component": 255}

    monkeypatch.setattr(initialization, "_platform_name", lambda: "posix")
    monkeypatch.setattr(initialization, "PosixFilesystem", FakePosixBackend)
    with pytest.raises(AiflowError) as err:
        initialization.apply_initialization(root, proposal, decision, bundle_root=bundle)
    assert err.value.code == "INITIALIZATION_FILESYSTEM_UNSUPPORTED"

    if os.name == "posix":
        monkeypatch.undo()
        assert (
            initialization.apply_initialization(root, proposal, decision, bundle_root=bundle)[
                "phase"
            ]
            == "installed"
        )
        assert (
            initialization.apply_initialization(root, proposal, decision, bundle_root=bundle)[
                "phase"
            ]
            == "already_complete"
        )
        (root / ".ai/repository-id").unlink()
        (root / ".ai/init-complete.json").unlink()
        (root / ".ai" / next(iter(RESOURCE_KINDS))).unlink()
        (root / ".ai/.repository-id.pending").write_bytes(
            (proposal["repository_id"] + "\n").encode("utf-8")
        )
        assert (
            initialization.apply_initialization(
                root, deepcopy(proposal), deepcopy(decision), bundle_root=bundle
            )["phase"]
            == "resumed"
        )
