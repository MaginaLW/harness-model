"""Win32 ABI and failure contracts using a bounded in-memory kernel API."""

from __future__ import annotations

import ctypes
import importlib
import os
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiflow.errors import AiflowError

ROOT = Path(__file__).resolve().parents[2]
FAKE_ROOT = ROOT / "synthetic-windows-fixture"
SOURCE = ROOT / "src/aiflow/initialization_windows.py"
try:
    SOURCE.lstat()
except FileNotFoundError:
    pytestmark = pytest.mark.skip(reason="initialization Windows helper is not implemented")
else:
    windows = importlib.import_module("aiflow.initialization_windows")
    if windows.__file__ is None or Path(windows.__file__).resolve() != SOURCE.resolve():
        raise ImportError("initialization Windows helper is not from the tested checkout")


def integer(v: object) -> int:
    return int(getattr(v, "value", v) or 0)


def put_u32(ptr: object, val: int) -> None:
    ctypes.memmove(ptr, struct.pack("<I", val), 4)


class FakeKernel:
    """Only the documented initialization APIs; no host filesystem access."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self.handles: dict[int, dict] = {}
        self.fail: dict[str, int] = {}
        self.last_error, self.partial_write, self.attributes, self.links = 5, False, 0, 1
        self.filesystem, self.creation_information, self.io_status = "NTFS", 2, 0
        self.native_names: list[str] = []
        self.native_roots: list[int] = []
        callbacks = {
            "CreateFileW": lambda _p, _a, _s, _sec, _d, flags, _t: self._new(
                directory=bool(integer(flags) & 0x02000000)
            ),
            "NtCreateFile": self._create,
            "RtlNtStatusToDosError": lambda _s: 183,
            "GetFileInformationByHandle": self._information,
            "GetVolumeInformationByHandleW": self._volume,
            "ReadFile": self._read,
            "WriteFile": self._write,
            "SetFilePointerEx": self._seek,
            "FlushFileBuffers": lambda _h: 1,
            "SetFileInformationByHandle": lambda *_a: 1,
            "CloseHandle": lambda _h: 1,
        }
        for name, cb in callbacks.items():
            setattr(self, name, self._fn(name, cb))

    def _fn(self, name: str, cb: object):
        def call(*args: object):
            self.calls.append((name, args))
            return self.fail[name] if name in self.fail else cb(*args)

        return call

    def _new(self, *, directory: bool) -> int:
        h = 100 + len(self.handles)
        self.handles[h] = {"directory": directory, "content": b"", "position": 0}
        return h

    def _create(self, output, _acc, attributes, iosb, _alloc, *args):
        assert ctypes.sizeof(attributes._obj) == 48 and ctypes.sizeof(iosb._obj) == 16
        raw = ctypes.string_at(attributes, 48)
        assert (
            struct.unpack_from("<I", raw)[0] == 48 and struct.unpack_from("<I", raw, 24)[0] == 0x40
        )
        self.native_roots.append(struct.unpack_from("<Q", raw, 8)[0])
        nr = ctypes.string_at(struct.unpack_from("<Q", raw, 16)[0], 16)
        nlen, nmax = struct.unpack_from("<HH", nr)
        assert nlen <= nmax and nlen % 2 == 0
        self.native_names.append(
            ctypes.string_at(struct.unpack_from("<Q", nr, 8)[0], nlen).decode("utf-16-le")
        )
        h = self._new(directory=bool(integer(args[3]) & 1))
        ctypes.memmove(output, struct.pack("<Q", h), 8)
        ctypes.memmove(iosb, struct.pack("<QQ", self.io_status, self.creation_information), 16)
        return 0

    def _information(self, handle, output):
        rec = self.handles[integer(handle)]
        attrs = (0x10 if rec["directory"] else 0x80) | self.attributes
        sz = len(rec["content"])
        assert ctypes.sizeof(output._obj) == 52
        ctypes.memmove(
            output,
            struct.pack(
                "<13I",
                attrs,
                0,
                0,
                0,
                0,
                0,
                0,
                7,
                sz >> 32,
                sz & 0xFFFFFFFF,
                self.links,
                0,
                integer(handle),
            ),
            52,
        )
        return 1

    def _volume(self, _h, _n, _ns, serial, component, flags, fs_buf, fs_sz):
        enc = self.filesystem.encode("utf-16-le") + b"\0\0"
        assert len(enc) <= integer(fs_sz) * 2
        ctypes.memmove(fs_buf, enc, len(enc))
        if serial:
            put_u32(serial, 123)
        put_u32(component, 255)
        put_u32(flags, 0)
        return 1

    def _seek(self, handle, pos, output, method):
        assert integer(method) == 0
        self.handles[integer(handle)]["position"] = integer(pos)
        if output:
            ctypes.memmove(output, struct.pack("<q", integer(pos)), 8)
        return 1

    def _read(self, handle, output, size, count, _ov):
        rec = self.handles[integer(handle)]
        data = rec["content"][rec["position"] : rec["position"] + integer(size)]
        ctypes.memmove(output, data, len(data))
        put_u32(count, len(data))
        rec["position"] += len(data)
        return 1

    def _write(self, handle, src, size, count, _ov):
        rec = self.handles[integer(handle)]
        w = 0 if self.partial_write else integer(size)
        p = rec["position"]
        rec["content"] = rec["content"][:p] + ctypes.string_at(src, w)
        rec["position"] += w
        put_u32(count, w)
        return 1


@pytest.fixture
def kernel(monkeypatch: pytest.MonkeyPatch) -> FakeKernel:
    api = FakeKernel()
    monkeypatch.setattr(ctypes, "get_last_error", lambda: api.last_error, raising=False)
    monkeypatch.setattr(ctypes, "set_last_error", lambda _v: None, raising=False)
    return api


def _native_env(monkeypatch: pytest.MonkeyPatch, kernel: FakeKernel, loader) -> None:
    monkeypatch.setattr(windows, "ctypes", SimpleNamespace(**{**vars(ctypes), "WinDLL": loader}))
    monkeypatch.setattr(windows, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        windows,
        "sys",
        SimpleNamespace(implementation=SimpleNamespace(name="cpython"), version_info=(3, 11)),
    )


def test_default_loader_and_runtime_abi_guards(
    kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: pytest.fail("loaded DLL"), raising=False)
    fs = windows.WindowsFilesystem(api=kernel)
    fs.close(fs.open_directory(FAKE_ROOT, share_write=True))

    if os.name != "nt":
        with pytest.raises(AiflowError):
            windows.WindowsFilesystem()

    loaded = []
    _native_env(monkeypatch, kernel, lambda n, **kw: loaded.append((n, kw)) or kernel)
    fs2 = windows.WindowsFilesystem()
    fs2.close(fs2.open_directory(FAKE_ROOT))
    assert loaded == [("kernel32", {"use_last_error": True}), ("ntdll", {"use_last_error": True})]

    _native_env(monkeypatch, kernel, lambda *a, **k: (_ for _ in ()).throw(OSError("no dll")))
    with pytest.raises(AiflowError) as err:
        windows.WindowsFilesystem()
    assert err.value.code == "INITIALIZATION_UNSUPPORTED"

    monkeypatch.setattr(
        windows, "ctypes", SimpleNamespace(**{**vars(ctypes), "sizeof": lambda _v: 4})
    )
    before = len(kernel.calls)
    with pytest.raises(AiflowError):
        windows.WindowsFilesystem(api=kernel)
    assert len(kernel.calls) == before


@pytest.mark.parametrize("reason", ["os", "interpreter", "version"])
def test_default_api_checks_runtime_before_loading_dll(
    kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    _native_env(monkeypatch, kernel, lambda *a, **k: pytest.fail("loaded DLL"))
    if reason == "os":
        monkeypatch.setattr(windows, "os", SimpleNamespace(name="posix"))
    else:
        monkeypatch.setattr(
            windows,
            "sys",
            SimpleNamespace(
                implementation=SimpleNamespace(
                    name="pypy" if reason == "interpreter" else "cpython"
                ),
                version_info=(3, 12) if reason == "version" else (3, 11),
            ),
        )
    with pytest.raises(AiflowError):
        windows.WindowsFilesystem()


@pytest.mark.parametrize("share_write,expected", [(False, 1), (True, 3)])
def test_open_dir_and_ancestor_pin_flags(
    kernel: FakeKernel, share_write: bool, expected: int
) -> None:
    fs = windows.WindowsFilesystem(api=kernel)
    anc = fs._pin_ancestor(FAKE_ROOT.parent)
    root = fs.open_directory(FAKE_ROOT, share_write=share_write)
    calls = [a for n, a in kernel.calls if n == "CreateFileW"]
    assert (
        integer(calls[0][1]) == 0xA0
        and not (integer(calls[0][1]) & 1)
        and integer(calls[0][2]) == 3
        and integer(calls[0][4]) == 3
        and integer(calls[0][5]) == 0x02200000
    )
    assert (
        integer(calls[1][1]) == 0x1000A1
        and integer(calls[1][2]) == expected
        and integer(calls[1][5]) & 0x02200000
    )
    assert fs.identity(anc)["file_id"] == anc and fs.identity(root)["file_id"] == root
    fs.close(root)
    fs.close(anc)


@pytest.mark.parametrize(
    "op",
    ["open", "identity", "close", "reparse_pin", "reparse_dir", "reparse_file", "invalid_handle"],
)
def test_pin_reparse_and_open_handle_guards(kernel: FakeKernel, op: str) -> None:
    fs = windows.WindowsFilesystem(api=kernel)
    if op == "invalid_handle":
        kernel.fail["CreateFileW"] = 0
        with pytest.raises(AiflowError):
            fs.open_directory(FAKE_ROOT)
        return
    if op in {"reparse_pin", "reparse_dir", "reparse_file"}:
        kernel.attributes = 0x400
        with pytest.raises(AiflowError):
            fs._pin_ancestor(FAKE_ROOT) if op == "reparse_pin" else (
                fs.open_directory(FAKE_ROOT)
                if op == "reparse_dir"
                else fs.open_file(FAKE_ROOT / "f")
            )
        assert any(n == "CloseHandle" for n, _ in kernel.calls)
        return
    if op == "open":
        kernel.fail["CreateFileW"] = ctypes.c_void_p(-1).value
    elif op == "identity":
        kernel.fail["GetFileInformationByHandle"] = 0
    else:
        h = fs._pin_ancestor(FAKE_ROOT)
        kernel.fail["CloseHandle"] = 0
    with pytest.raises(AiflowError) as err:
        fs.close(h) if op == "close" else fs._pin_ancestor(FAKE_ROOT)
    assert err.value.code == "INITIALIZATION_WINDOWS_FAILED" and err.value.details["winerror"] == 5
    if op == "identity":
        assert any(n == "CloseHandle" for n, _ in kernel.calls)
    if op == "close":
        kernel.fail.clear()
        fs.close(h)


def test_atomic_create_open_file_and_io_roundtrip(kernel: FakeKernel) -> None:
    fs = windows.WindowsFilesystem(api=kernel)
    parent = fs.open_directory(FAKE_ROOT, share_write=True)
    child = fs.create_directory(parent, ".ai", share_write=True)
    f = fs.create_file(child, "init-state.json")
    calls = [a for n, a in kernel.calls if n == "NtCreateFile"]
    assert kernel.native_roots == [parent, child] and kernel.native_names == [
        ".ai",
        "init-state.json",
    ]
    assert (
        integer(calls[0][7]) == integer(calls[1][7]) == 2
        and integer(calls[0][8]) & 1
        and integer(calls[1][8]) & 0x40
    )
    assert all(
        integer(c[1]) & 0x100000
        and integer(c[8]) & 0x20
        and integer(c[8]) & 0x200000
        and not (integer(c[6]) & 4)
        for c in calls
    )

    data = b"same object bytes\n"
    fs.write(f, data)
    fs.flush(f)
    assert (
        fs.read(f, len(data)) == data
        and fs.read(f, len(data)) == data
        and fs.identity(f)["size"] == len(data)
    )
    assert all(
        integer(a[0]) == f
        for n, a in kernel.calls
        if n in {"WriteFile", "ReadFile", "FlushFileBuffers"}
    )
    with pytest.raises(AiflowError):
        fs.write(f, b"second")
    assert kernel.handles[f]["content"] == data

    ro = fs.open_file(FAKE_ROOT / "ro", writable=False, allow_rename=False)
    rw = fs.open_file(FAKE_ROOT / "rw", writable=True, allow_rename=True)
    open_calls = [a for n, a in kernel.calls if n == "CreateFileW" and integer(a[5]) == 0x00200000]
    assert integer(open_calls[0][1]) == 0x80000000 and integer(open_calls[0][2]) == 1
    assert integer(open_calls[1][1]) == 0xC0010000 and integer(open_calls[1][2]) == 1
    kernel.handles[rw]["content"] = b"owner data"
    with pytest.raises(AiflowError):
        fs.write(rw, b"replacement")
    assert kernel.handles[rw]["content"] == b"owner data"
    for h in (rw, ro, f, child, parent):
        fs.close(h)


@pytest.mark.parametrize(
    "name",
    [
        "",
        ".",
        "..",
        "../escape",
        "child/name",
        "child\\name",
        "C:evil",
        "a\0b",
        "\ud800",
        "x" * 256,
        "😀" * 128,
        "CON.txt",
        "aux",
        "trailing.",
        "trailing ",
    ],
)
def test_invalid_child_names_rejected_before_api(kernel: FakeKernel, name: str) -> None:
    fs = windows.WindowsFilesystem(api=kernel)
    p = fs.open_directory(FAKE_ROOT, share_write=True)
    before = len(kernel.calls)
    with pytest.raises(AiflowError):
        fs.create_directory(p, name)
    assert not any(c == "NtCreateFile" for c, _ in kernel.calls[before:])
    fs.close(p)


@pytest.mark.parametrize("bad_handle", [None, True, 0, 999])
def test_bad_paths_handles_limits_and_oversized_reads(
    kernel: FakeKernel, bad_handle: object
) -> None:
    fs = windows.WindowsFilesystem(api=kernel)
    with pytest.raises(AiflowError):
        fs.open_file(FAKE_ROOT / "\ud800")
    with pytest.raises(AiflowError):
        fs.identity(bad_handle)
    assert not kernel.calls

    f = fs.open_file(FAKE_ROOT / "file")
    kernel.handles[f]["content"] = b"12345"
    with pytest.raises(AiflowError):
        fs.read(f, 4)
    for lim in (-1, True, "4", None):
        b = len(kernel.calls)
        with pytest.raises(AiflowError):
            fs.read(f, lim)
        assert not any(n == "ReadFile" for n, _ in kernel.calls[b:])

    def oversized(_h, _b, sz, cnt, _ov):
        put_u32(cnt, integer(sz) + 1)
        return 1

    kernel.ReadFile = oversized
    with pytest.raises(AiflowError):
        fs.read(f, 4)
    with pytest.raises(AiflowError):
        fs.create_file(f, "child")
    fs.close(f)


@pytest.mark.parametrize(
    "api_name",
    ["ReadFile", "WriteFile", "SetFilePointerEx", "FlushFileBuffers", "GetFileInformationByHandle"],
)
def test_native_io_failures_and_partial_write(kernel: FakeKernel, api_name: str) -> None:
    fs = windows.WindowsFilesystem(api=kernel)
    parent = fs.open_directory(FAKE_ROOT, share_write=True)
    h = fs.create_file(parent, "r.json")
    kernel.partial_write = True
    with pytest.raises(AiflowError):
        fs.write(h, b"partial")
    kernel.partial_write = False
    h2 = fs.create_file(parent, "r2.json")
    kernel.fail[api_name] = 0
    acts = {
        "ReadFile": lambda: fs.read(h2, 4),
        "WriteFile": lambda: fs.write(h2, b"data"),
        "SetFilePointerEx": lambda: fs.read(h2, 4),
        "FlushFileBuffers": lambda: fs.flush(h2),
        "GetFileInformationByHandle": lambda: fs.identity(h2),
    }
    with pytest.raises(AiflowError):
        acts[api_name]()
    kernel.fail.clear()
    for x in (h2, h, parent):
        fs.close(x)


@pytest.mark.parametrize("status", [0x103, 0x40000000, 0x80000005, 0xC0000022, 0xC0000035])
def test_nt_create_statuses_and_information_checks(kernel: FakeKernel, status: int) -> None:
    fs = windows.WindowsFilesystem(api=kernel)
    parent = fs.open_directory(FAKE_ROOT, share_write=True)
    kernel.fail["NtCreateFile"] = status
    before = len(kernel.calls)
    with pytest.raises(AiflowError):
        fs.create_directory(parent, ".ai", share_write=True)
    calls = kernel.calls[before:]
    assert (
        [n for n, _ in calls].count("NtCreateFile") == 1
        and any(n == "RtlNtStatusToDosError" for n, _ in calls)
        and not any(n == "CreateFileW" for n, _ in calls)
    )
    kernel.fail.clear()
    for info in (0, 1, 3, 99):
        kernel.creation_information = info
        with pytest.raises(AiflowError):
            fs.create_directory(parent, ".ai", share_write=True)
        assert any(n == "CloseHandle" for n, _ in kernel.calls)
    fs.close(parent)


@pytest.mark.parametrize("padding", [0, 1, 2, 3])
def test_volume_rename_publication_and_close_guards(kernel: FakeKernel, padding: int) -> None:
    fs = windows.WindowsFilesystem(api=kernel)
    parent = fs.open_directory(FAKE_ROOT, share_write=True)
    assert fs.volume(parent) == {"filesystem": "NTFS", "flags": 0, "max_component": 255}
    kernel.fail["GetVolumeInformationByHandleW"] = 0
    with pytest.raises(AiflowError):
        fs.volume(parent)
    kernel.fail.clear()

    h = fs.create_file(parent, ".repository-id.pending", allow_rename=True)
    target = FAKE_ROOT / ".ai" / ("repository-id" + "x" * padding + "😀")
    fs.rename_no_replace(h, target)
    call = next(a for n, a in kernel.calls if n == "SetFileInformationByHandle")
    raw = ctypes.string_at(call[2], integer(call[3]))
    length = struct.unpack_from("<I", raw, 16)[0]
    assert (
        integer(call[0]) == h
        and integer(call[1]) == 3
        and struct.unpack_from("<I", raw)[0] == 0
        and struct.unpack_from("<Q", raw, 8)[0] == 0
    )
    assert (
        length == len(str(target).encode("utf-16-le"))
        and raw[20 : 20 + length].decode("utf-16-le").replace("\\", "/")
        == str(target).replace("\\", "/")
        and raw[20 + length : 20 + length + 2] == b"\0\0"
    )
    kernel.fail["SetFileInformationByHandle"] = 0
    with pytest.raises(AiflowError):
        fs.rename_no_replace(h, target)
    kernel.fail.clear()

    before = len(kernel.calls)
    with pytest.raises(AiflowError):
        fs.rename_no_replace(h, Path("relative/repository-id"))
    assert not any(n == "SetFileInformationByHandle" for n, _ in kernel.calls[before:])

    ro = fs.open_file(FAKE_ROOT / "ro")
    with pytest.raises(AiflowError):
        fs.rename_no_replace(ro, target)
    kernel.fail["CloseHandle"] = 0
    with pytest.raises(AiflowError):
        fs.close(ro)
    kernel.fail.clear()
    fs.close(ro)
    cnt = sum(n == "CloseHandle" for n, _ in kernel.calls)
    with pytest.raises(AiflowError):
        fs.close(ro)
    assert sum(n == "CloseHandle" for n, _ in kernel.calls) == cnt
    fs.close(h)
    fs.close(parent)
