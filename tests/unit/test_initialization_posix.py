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
from initialization_helpers import snapshot_tree as tree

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
        self.override_links: int | None = None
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
        parts = list(path.parts)
        if not hasattr(self, "_root_inode"):
            self._root_inode = self._alloc(stat.S_IFDIR | 0o755)
        cur = self._root_inode
        for part in parts[1:]:
            children = self.inodes[cur]["children"]
            if part not in children:
                children[part] = self._alloc(stat.S_IFDIR | 0o755)
            cur = children[part]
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
        if not parts:
            raise FileNotFoundError(errno.ENOENT, "empty")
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
            if dir_fd not in self.fds:
                raise OSError(errno.EBADF, "bad dir_fd")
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
        assert dir_fd is not None
        children = self.inodes[self.fds[dir_fd]["inode"]]["children"]
        if children is None:
            raise NotADirectoryError(errno.ENOTDIR, "not dir")
        if path in children:
            raise FileExistsError(errno.EEXIST, path)
        children[path] = self._alloc(stat.S_IFDIR | 0o755)

    def _link(
        self, src: str, dst: str, *, src_dir_fd: int | None = None, dst_dir_fd: int | None = None
    ) -> None:
        assert src_dir_fd is not None and dst_dir_fd is not None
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
        assert dir_fd is not None
        children = self.inodes[self.fds[dir_fd]["inode"]]["children"]
        if path not in children:
            raise FileNotFoundError(errno.ENOENT, path)
        self.inodes[children.pop(path)]["links"] -= 1

    def _fstat(self, fd: int) -> SimpleNamespace:
        if fd not in self.fds:
            raise OSError(errno.EBADF, "bad fd")
        node = self.inodes[ino := self.fds[fd]["inode"]]
        return SimpleNamespace(
            st_mode=self.override_mode if self.override_mode is not None else node["mode"],
            st_dev=777,
            st_ino=ino,
            st_nlink=self.override_links if self.override_links is not None else node["links"],
            st_size=len(node["content"]),
        )

    def _fstatvfs(self, fd: int) -> SimpleNamespace:
        if fd not in self.fds:
            raise OSError(errno.EBADF, "bad fd")
        return SimpleNamespace(f_flag=self.fs_flags, f_namemax=self.namemax)

    def _fsync(self, fd: int) -> None:
        if fd not in self.fds:
            raise OSError(errno.EBADF, "bad fd")

    def _lseek(self, fd: int, pos: int, how: int) -> int:
        assert how == 0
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


@pytest.mark.parametrize(
    "kw", [{"os_name": "nt"}, {"impl": "pypy"}, {"ver": (3, 10, 9)}, {"drop": "O_NOFOLLOW"}]
)
def test_default_api_rejects_unsupported_runtime(
    api: FakePosixApi, monkeypatch: pytest.MonkeyPatch, kw: dict[str, Any]
) -> None:
    _patch_os_sys(api, monkeypatch, **kw)
    with pytest.raises(AiflowError) as error:
        posix_fs.PosixFilesystem()
    assert error.value.code == "INITIALIZATION_UNSUPPORTED"


def test_default_api_binds_posix_os_and_missing_injected_symbol(
    api: FakePosixApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_os_sys(api, monkeypatch)
    fs = posix_fs.PosixFilesystem()
    h = fs.open_directory(FAKE_ROOT)
    assert fs.volume(h)["filesystem"] == "POSIX"
    fs.close(h)
    assert not api.fds

    broken = SimpleNamespace(
        **{n: getattr(api, n) for n in posix_fs._REQUIRED_API if n != "O_CLOEXEC"}
    )
    with pytest.raises(AiflowError) as err:
        posix_fs.PosixFilesystem(api=broken)
    assert err.value.code == "INITIALIZATION_UNSUPPORTED"


@pytest.mark.parametrize("share_write", [False, True])
def test_open_directory_and_pin_ancestor_flags(api: FakePosixApi, share_write: bool) -> None:
    fs = posix_fs.PosixFilesystem(api=api)
    a, r = fs._pin_ancestor(FAKE_ROOT.parent), fs.open_directory(FAKE_ROOT, share_write=share_write)
    flags = api.O_RDONLY | api.O_DIRECTORY | api.O_NOFOLLOW | api.O_CLOEXEC
    assert [c[1][1] for c in api.calls if c[0] == "open"][:2] == [flags, flags]
    assert fs.identity(a)["attributes"] & 0x10 and fs.identity(r)["attributes"] & 0x10
    fs.close(r)
    fs.close(a)
    assert not api.fds


@pytest.mark.parametrize(
    "op", ["pin", "open_dir", "open_file", "post_open_symlink", "fifo", "hardlink"]
)
def test_unsafe_types_and_links_rejected_without_fd_leaks(api: FakePosixApi, op: str) -> None:
    api.seed_file(FAKE_ROOT / "reg", b"data")
    api.seed_symlink(FAKE_ROOT / "link")
    api.seed_file(FAKE_ROOT / "fifo", mode=stat.S_IFIFO | 0o644)
    ino = api.seed_file(FAKE_ROOT / "hardlinked", b"abc")
    api.inodes[ino]["links"] = 2
    fs = posix_fs.PosixFilesystem(api=api)
    if op == "post_open_symlink":
        api.override_mode = stat.S_IFLNK | 0o777
    targets = {
        "pin": lambda: fs._pin_ancestor(FAKE_ROOT / "link"),
        "open_dir": lambda: fs.open_directory(FAKE_ROOT / "reg"),
        "open_file": lambda: fs.open_file(FAKE_ROOT),
        "post_open_symlink": lambda: fs.open_file(FAKE_ROOT / "reg"),
        "fifo": lambda: fs.open_file(FAKE_ROOT / "fifo"),
        "hardlink": lambda: fs.open_file(FAKE_ROOT / "hardlinked"),
    }
    with pytest.raises(AiflowError):
        targets[op]()
    assert not api.fds


def test_open_file_allow_rename_lifecycle_and_parent_cleanup(api: FakePosixApi) -> None:
    api.seed_file(FAKE_ROOT / ".ai/.repository-id.pending", b"uuid\n")
    fs = posix_fs.PosixFilesystem(api=api)
    ro = fs.open_file(FAKE_ROOT / ".ai/.repository-id.pending", writable=False, allow_rename=False)
    rw = fs.open_file(FAKE_ROOT / ".ai/.repository-id.pending", writable=True, allow_rename=True)
    calls = [(a, k) for n, a, k in api.calls if n == "open"]
    assert calls[0][0][1] == (api.O_RDONLY | api.O_NOFOLLOW | api.O_CLOEXEC)
    assert calls[1][0][1] == (api.O_RDONLY | api.O_DIRECTORY | api.O_NOFOLLOW | api.O_CLOEXEC)
    assert (
        calls[2][0][1] == (api.O_RDWR | api.O_NOFOLLOW | api.O_CLOEXEC) and "dir_fd" in calls[2][1]
    )
    fs.rename_no_replace(rw, FAKE_ROOT / ".ai/repository-id")
    assert fs.read(rw, 64) == b"uuid\n"
    fs.close(rw)
    fs.close(ro)

    api.seed_file(FAKE_ROOT / ".ai/pending", b"uuid\n")
    with pytest.raises(AiflowError):
        fs.open_file(FAKE_ROOT / ".ai/missing", allow_rename=True)
    for attr, val in (
        ("fail", {"fstat": OSError(errno.EIO, "io")}),
        ("override_mode", stat.S_IFREG | 0o644),
    ):
        setattr(api, attr, val)
        with pytest.raises(AiflowError):
            fs.open_file(FAKE_ROOT / ".ai/pending", allow_rename=True)
        assert not api.fds
    api.fail.clear()
    api.override_mode = None

    h = fs.open_file(FAKE_ROOT / ".ai/pending", allow_rename=True)
    pfd, orig_close = fs._handles[h].parent_fd, api.close
    api.close = lambda fd: (
        (_ for _ in ()).throw(OSError(errno.EIO, "pfail")) if fd == pfd else orig_close(fd)
    )
    with pytest.raises(AiflowError) as e:
        fs.close(h)
    assert e.value.code == "INITIALIZATION_POSIX_FAILED"
    api.close = orig_close
    h2 = fs.open_file(FAKE_ROOT / ".ai/pending", allow_rename=True)
    api.fail["close"] = OSError(errno.EIO, "both")
    with pytest.raises(AiflowError) as e2:
        fs.close(h2)
    assert e2.value.code == "INITIALIZATION_POSIX_FAILED"
    api.fail.clear()


def test_atomic_create_write_chunking_and_rename(api: FakePosixApi) -> None:
    fs = posix_fs.PosixFilesystem(api=api)
    root = fs.open_directory(FAKE_ROOT, share_write=True)
    ai = fs.create_directory(root, ".ai", share_write=True)
    pending = fs.create_file(ai, ".repository-id.pending", allow_rename=True)
    cc = next(
        (a, k)
        for n, a, k in api.calls
        if n == "open" and "dir_fd" in k and a[0] == ".repository-id.pending"
    )
    assert (
        cc[0][1] == (api.O_CREAT | api.O_EXCL | api.O_RDWR | api.O_NOFOLLOW | api.O_CLOEXEC)
        and cc[1]["dir_fd"] == ai
    )
    payload = b"11111111-2222-4333-8444-555555555555\n"
    fs.write(pending, payload)
    fs.flush(pending)
    assert fs.read(pending, len(payload)) == payload and fs.read(pending, len(payload)) == payload
    bid = fs.identity(pending)
    fs.rename_no_replace(pending, FAKE_ROOT / ".ai/repository-id")
    assert (
        fs.identity(pending) == bid
        and fs.identity(pending)["links"] == 1
        and fs.read(pending, len(payload)) == payload
    )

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


@pytest.mark.parametrize(
    "name",
    [
        "",
        ".",
        "..",
        "../escape",
        "child/name",
        "child\\name",
        "a\0b",
        "bad\nname",
        "del\x7fname",
        "\ud800",
        "x" * 256,
        "😀" * 64,
    ],
)
def test_invalid_child_names_rejected_before_api_calls(api: FakePosixApi, name: str) -> None:
    fs = posix_fs.PosixFilesystem(api=api)
    parent = fs.open_directory(FAKE_ROOT)
    before = len(api.calls)
    with pytest.raises(AiflowError) as err:
        fs.create_file(parent, name)
    assert err.value.code == "INITIALIZATION_POSIX_INVALID" and len(api.calls) == before
    fs.close(parent)


@pytest.mark.parametrize(
    "bad_path", [Path("relative/path"), FAKE_ROOT / "a\0b", FAKE_ROOT / "\ud800"]
)
def test_invalid_abs_paths_and_handles_rejected_before_api(
    api: FakePosixApi, bad_path: Path
) -> None:
    fs = posix_fs.PosixFilesystem(api=api)
    with pytest.raises(AiflowError) as e1:
        fs.open_directory(bad_path)
    assert e1.value.code == "INITIALIZATION_POSIX_INVALID" and not api.calls
    for bad_h in (None, True, -1, 999):
        with pytest.raises(AiflowError) as e2:
            fs.identity(bad_h)
        assert e2.value.code == "INITIALIZATION_POSIX_INVALID" and not api.calls


def test_io_guards_corrupt_returns_and_volume_fallback(api: FakePosixApi) -> None:
    api.seed_file(FAKE_ROOT / "file", b"x")
    fs = posix_fs.PosixFilesystem(api=api)
    f = fs.open_file(FAKE_ROOT / "file", writable=True)
    root = fs.open_directory(FAKE_ROOT)
    for fn in (
        lambda: fs.create_directory(f, "s"),
        lambda: fs.create_file(f, "s"),
        lambda: fs.write(f, b"x"),
        lambda: fs.write(root, b"d"),
    ):
        with pytest.raises(AiflowError):
            fn()
    c = fs.create_file(root, "new")
    fs.write(c, b"1")
    with pytest.raises(AiflowError):
        fs.write(c, b"2")
    api.partial_write = True
    short = fs.create_file(root, "short")
    with pytest.raises(AiflowError) as ew:
        fs.write(short, b"hello")
    assert ew.value.code == "INITIALIZATION_POSIX_FAILED"
    api.partial_write = False
    for lim in (-1, True, "4", None, 1024 * 1024 + 1):
        before = len(api.calls)
        with pytest.raises(AiflowError):
            fs.read(f, lim)
        assert not any(n == "read" for n, _, _ in api.calls[before:])
    api.bad_read_return = b"123456"
    with pytest.raises(AiflowError):
        fs.read(f, 4)
    api.bad_read_return = None
    api.bad_open_return = -1
    with pytest.raises(AiflowError):
        fs.open_file(FAKE_ROOT / "file")
    api.bad_open_return = None
    for h in (short, c, root, f):
        fs.close(h)

    no_vfs = posix_fs.PosixFilesystem(api=FakePosixApi(include_fstatvfs=False))
    rh = no_vfs.open_directory(FAKE_ROOT)
    assert no_vfs.volume(rh) == {"filesystem": "POSIX", "flags": 0, "max_component": 255}
    no_vfs.close(rh)


@pytest.mark.parametrize(
    "op", ["mkdir", "lseek", "read", "write", "fsync", "fstat", "fstatvfs", "close"]
)
def test_os_errors_translate_to_posix_failed(api: FakePosixApi, op: str) -> None:
    fs = posix_fs.PosixFilesystem(api=api)
    root = fs.open_directory(FAKE_ROOT)
    f = fs.create_file(root, "item")
    api.fail[op] = OSError(errno.EIO, "injected")
    acts = {
        "mkdir": lambda: fs.create_directory(root, "d"),
        "lseek": lambda: fs.read(f, 4),
        "read": lambda: fs.read(f, 4),
        "write": lambda: fs.write(f, b"abc"),
        "fsync": lambda: fs.flush(f),
        "fstat": lambda: fs.identity(f),
        "fstatvfs": lambda: fs.volume(root),
        "close": lambda: fs.close(f),
    }
    with pytest.raises(AiflowError) as err:
        acts[op]()
    assert err.value.code == "INITIALIZATION_POSIX_FAILED"
    api.fail.clear()
    fs.close(f)
    fs.close(root)


def test_rename_guards_and_close_idempotency(api: FakePosixApi) -> None:
    fs = posix_fs.PosixFilesystem(api=api)
    root = fs.open_directory(FAKE_ROOT)
    ai = fs.create_directory(root, ".ai")
    plain = fs.create_file(ai, "plain", allow_rename=False)
    with pytest.raises(AiflowError):
        fs.rename_no_replace(plain, FAKE_ROOT / ".ai/dest")
    fs.close(plain)

    p1 = fs.create_file(ai, ".p1", allow_rename=True)
    for bad in (Path("relative/dest"), FAKE_ROOT / "wrong-parent/dest"):
        with pytest.raises(AiflowError):
            fs.rename_no_replace(p1, bad)
    for attr, val in (
        ("fail", {"unlink": OSError(errno.EPERM, "denied")}),
        ("fail", {"fsync": OSError(errno.EIO, "io")}),
        ("override_after_link_links", 2),
        ("override_after_link_inode", 9999),
    ):
        p = fs.create_file(ai, f".p-{attr}-{val}", allow_rename=True)
        setattr(api, attr, val)
        with pytest.raises(AiflowError):
            fs.rename_no_replace(p, FAKE_ROOT / f".ai/dest-{attr}-{val}")
        api.fail.clear()
        api.override_after_link_links = api.override_after_link_inode = None
        fs.close(p)
    for h in (p1, ai, root):
        fs.close(h)
    with pytest.raises(AiflowError):
        fs.close(root)
    api.fail["close"] = OSError(errno.EBADF, "ignored")
    fs._close_raw(999)


def _git_repo(tmp_path: Path, name: str) -> tuple[Path, Path]:
    bundle = tmp_path / "bundle"
    m, res = build_bundle(ROOT)
    for rel, data in res.items():
        (bundle / rel).parent.mkdir(parents=True, exist_ok=True)
        (bundle / rel).write_bytes(data)
    (bundle / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "--template=", "-b", "feature")
    (root / "pyproject.toml").write_bytes(
        f'[project]\nname = "{name}"\nversion = "0.0.0"\n'.encode()
    )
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
    return bundle, root


def test_initialization_dispatch_selects_posix_and_checks_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import aiflow.initialization as initialization

    bundle, root = _git_repo(tmp_path, "posix-dispatch")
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


@pytest.mark.skipif(os.name != "posix", reason="POSIX real filesystem test")
def test_real_posix_preview_apply_resume_replay_and_no_replace(tmp_path: Path) -> None:
    import aiflow.initialization as initialization

    bundle, root = _git_repo(tmp_path, "real-posix")
    proposal = initialization.preview_initialization(root, bundle_root=bundle)
    decision = initialization.build_policy_review(proposal, "independent-test-reviewer")
    assert (
        initialization.apply_initialization(root, proposal, decision, bundle_root=bundle)["phase"]
        == "installed"
    )
    initialization.require_initialization_ready(root)
    assert initialization.inspect_initialization(root)["status"] == "complete"
    assert (root / ".ai/repository-id").read_text("utf-8").strip() == proposal["repository_id"]
    assert not (root / ".ai/.repository-id.pending").exists()

    before = tree(root)
    assert (
        initialization.apply_initialization(root, proposal, decision, bundle_root=bundle)["phase"]
        == "already_complete"
    )
    assert tree(root) == before

    (root / ".ai/repository-id").unlink()
    (root / ".ai/init-complete.json").unlink()
    (root / ".ai" / next(iter(RESOURCE_KINDS))).unlink()
    (root / ".ai/.repository-id.pending").write_bytes(
        (proposal["repository_id"] + "\n").encode("utf-8")
    )
    assert initialization.inspect_initialization(root)["status"] == "incomplete"
    resumed = initialization.apply_initialization(
        root, deepcopy(proposal), deepcopy(decision), bundle_root=bundle
    )
    assert resumed["phase"] == "resumed" and resumed["repository_id"] == proposal["repository_id"]
    assert initialization.inspect_initialization(root)["status"] == "complete"

    fs = posix_fs.PosixFilesystem()
    dfd = fs.open_directory(root / ".ai")
    try:
        pfd = fs.create_file(dfd, ".repository-id.pending", allow_rename=True)
        try:
            fs.write(pfd, b"new-id\n")
            with pytest.raises(AiflowError) as err:
                fs.rename_no_replace(pfd, root / ".ai/repository-id")
            assert (
                err.value.code == "INITIALIZATION_POSIX_FAILED"
                and err.value.details["errno"] == errno.EEXIST
            )
        finally:
            fs.close(pfd)
    finally:
        fs.close(dfd)
