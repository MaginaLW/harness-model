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
        raw = ctypes.string_at(attributes, 48)
        assert (
            struct.unpack_from("<I", raw)[0] == 48 and struct.unpack_from("<I", raw, 24)[0] == 0x40
        )
        self.native_roots.append(struct.unpack_from("<Q", raw, 8)[0])
        nr = ctypes.string_at(struct.unpack_from("<Q", raw, 16)[0], 16)
        nlen, _ = struct.unpack_from("<HH", nr)
        self.native_names.append(
            ctypes.string_at(struct.unpack_from("<Q", nr, 8)[0], nlen).decode("utf-16-le")
        )
        h = self._new(directory=bool(integer(args[3]) & 1))
        ctypes.memmove(output, struct.pack("<Q", h), 8)
        ctypes.memmove(iosb, struct.pack("<QQ", self.io_status, self.creation_information), 16)
        return 0

    def _information(self, handle, output):
        rec = self.handles[integer(handle)]
        attrs, sz = (0x10 if rec["directory"] else 0x80) | self.attributes, len(rec["content"])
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
        ctypes.memmove(fs_buf, enc, len(enc))
        if serial:
            put_u32(serial, 123)
        put_u32(component, 255)
        put_u32(flags, 0)
        return 1

    def _seek(self, handle, pos, output, method):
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
        w, p = (0 if self.partial_write else integer(size)), rec["position"]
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

    for os_n, impl, ver in (
        ("posix", "cpython", (3, 11)),
        ("nt", "pypy", (3, 11)),
        ("nt", "cpython", (3, 12)),
    ):
        _native_env(monkeypatch, kernel, lambda *a, **k: pytest.fail("loaded DLL"))
        monkeypatch.setattr(windows, "os", SimpleNamespace(name=os_n))
        monkeypatch.setattr(
            windows,
            "sys",
            SimpleNamespace(implementation=SimpleNamespace(name=impl), version_info=ver),
        )
        with pytest.raises(AiflowError):
            windows.WindowsFilesystem()

    monkeypatch.setattr(
        windows, "ctypes", SimpleNamespace(**{**vars(ctypes), "sizeof": lambda _v: 4})
    )
    before = len(kernel.calls)
    with pytest.raises(AiflowError):
        windows.WindowsFilesystem(api=kernel)
    assert len(kernel.calls) == before


def test_pin_reparse_open_and_handle_guards(kernel: FakeKernel) -> None:
    fs = windows.WindowsFilesystem(api=kernel)
    anc, root = fs._pin_ancestor(FAKE_ROOT.parent), fs.open_directory(FAKE_ROOT, share_write=True)
    calls = [a for n, a in kernel.calls if n == "CreateFileW"]
    assert (
        integer(calls[0][1]) == 0xA0
        and integer(calls[1][2]) == 3
        and fs.identity(root)["file_id"] == root
    )
    fs.close(root)
    fs.close(anc)

    kernel.attributes = 0x400
    for fn in (
        lambda: fs._pin_ancestor(FAKE_ROOT),
        lambda: fs.open_directory(FAKE_ROOT),
        lambda: fs.open_file(FAKE_ROOT / "f"),
    ):
        with pytest.raises(AiflowError):
            fn()
    kernel.attributes = 0

    for fail_key, fn in (
        ("CreateFileW", lambda: fs._pin_ancestor(FAKE_ROOT)),
        ("GetFileInformationByHandle", lambda: fs._pin_ancestor(FAKE_ROOT)),
    ):
        kernel.fail[fail_key] = ctypes.c_void_p(-1).value if fail_key == "CreateFileW" else 0
        with pytest.raises(AiflowError) as err:
            fn()
        assert (
            err.value.code == "INITIALIZATION_WINDOWS_FAILED" and err.value.details["winerror"] == 5
        )
        kernel.fail.clear()


def test_atomic_create_io_roundtrip_and_invalid_inputs(kernel: FakeKernel) -> None:
    fs = windows.WindowsFilesystem(api=kernel)
    parent = fs.open_directory(FAKE_ROOT, share_write=True)
    child = fs.create_directory(parent, ".ai", share_write=True)
    f = fs.create_file(child, "init-state.json")
    assert kernel.native_roots == [parent, child] and kernel.native_names == [
        ".ai",
        "init-state.json",
    ]

    data = b"same object bytes\n"
    fs.write(f, data)
    fs.flush(f)
    assert fs.read(f, len(data)) == data and fs.identity(f)["size"] == len(data)
    with pytest.raises(AiflowError):
        fs.write(f, b"second")
    for h in (f, child, parent):
        fs.close(h)

    p = fs.open_directory(FAKE_ROOT, share_write=True)
    before = len(kernel.calls)
    for bad in ("", "..", "child/name", "C:evil", "a\0b", "CON.txt", "trailing ", "x" * 256):
        with pytest.raises(AiflowError):
            fs.create_directory(p, bad)
    assert not any(c == "NtCreateFile" for c, _ in kernel.calls[before:])
    for bad_h in (None, True, 0, 999):
        with pytest.raises(AiflowError):
            fs.identity(bad_h)
    fs.close(p)


def test_native_io_failures_nt_statuses_volume_and_rename(kernel: FakeKernel) -> None:
    fs = windows.WindowsFilesystem(api=kernel)
    parent = fs.open_directory(FAKE_ROOT, share_write=True)
    h = fs.create_file(parent, "r.json")
    kernel.partial_write = True
    with pytest.raises(AiflowError):
        fs.write(h, b"partial")
    kernel.partial_write = False
    for api_name, fn in [
        ("ReadFile", lambda: fs.read(h, 4)),
        ("WriteFile", lambda: fs.write(h, b"data")),
        ("FlushFileBuffers", lambda: fs.flush(h)),
        ("GetFileInformationByHandle", lambda: fs.identity(h)),
    ]:
        kernel.fail[api_name] = 0
        with pytest.raises(AiflowError):
            fn()
        kernel.fail.clear()

    kernel.fail["NtCreateFile"] = 0xC0000035
    with pytest.raises(AiflowError):
        fs.create_directory(parent, ".ai", share_write=True)
    kernel.fail.clear()
    for info in (0, 1, 3):
        kernel.creation_information = info
        with pytest.raises(AiflowError):
            fs.create_directory(parent, ".ai", share_write=True)
    kernel.creation_information = 2

    assert fs.volume(parent) == {"filesystem": "NTFS", "flags": 0, "max_component": 255}
    rh = fs.create_file(parent, ".repository-id.pending", allow_rename=True)
    target = FAKE_ROOT / ".ai/repository-id-😀"
    fs.rename_no_replace(rh, target)
    call = next(a for n, a in kernel.calls if n == "SetFileInformationByHandle")
    raw = ctypes.string_at(call[2], integer(call[3]))
    length = struct.unpack_from("<I", raw, 16)[0]
    assert raw[20 : 20 + length].decode("utf-16-le").replace("\\", "/") == str(target).replace(
        "\\", "/"
    )
    kernel.fail["SetFileInformationByHandle"] = 0
    with pytest.raises(AiflowError):
        fs.rename_no_replace(rh, target)
    kernel.fail.clear()
    for x in (rh, h, parent):
        fs.close(x)
