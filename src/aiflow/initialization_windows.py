"""Narrow Windows object operations for non-overwriting initialization.

Creation returns the new object's handle directly. Sharing protects held objects;
it is not a sandbox against malicious code running as the same user.
"""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from aiflow.errors import AiflowError
from aiflow.initialization_posix import HandleFilesystem, OwnedHandle

_U32, _U16, _PTR, _I32 = ctypes.c_uint32, ctypes.c_uint16, ctypes.c_void_p, ctypes.c_int32
_SYNCHRONIZE = 0x00100000
_DIRECTORY_ACCESS = _SYNCHRONIZE | 0x01 | 0x20 | 0x80
_FILE_READ, _FILE_WRITE, _DELETE = 0x80000000, 0x40000000, 0x00010000
_INVALID_HANDLE = _PTR(-1).value
_RESERVED_DEVICES = {"con", "prn", "aux", "nul", "conin$", "conout$"} | {
    f"{p}{d}" for p in ("com", "lpt") for d in "123456789¹²³"
}


class _UnicodeString(ctypes.Structure):
    _fields_ = [("length", _U16), ("maximum_length", _U16), ("buffer", _PTR)]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [
        ("length", _U32),
        ("root", _PTR),
        ("name", ctypes.POINTER(_UnicodeString)),
        ("attributes", _U32),
        ("security", _PTR),
        ("quality", _PTR),
    ]


class _StatusPointer(ctypes.Union):
    _fields_ = [("status", _I32), ("pointer", _PTR)]


class _IoStatusBlock(ctypes.Structure):
    _fields_ = [("status", _StatusPointer), ("information", ctypes.c_size_t)]


class _HandleInformation(ctypes.Structure):
    _fields_ = [
        (name, _U32)
        for name in (
            "attributes",
            "creation_low",
            "creation_high",
            "access_low",
            "access_high",
            "write_low",
            "write_high",
            "volume",
            "size_high",
            "size_low",
            "links",
            "index_high",
            "index_low",
        )
    ]


class WindowsFilesystem(HandleFilesystem):
    """Only initialization's fixed handle operations, with an injectable flat API."""

    _platform_label = "Windows"
    _invalid_code = "INITIALIZATION_WINDOWS_INVALID"
    _failed_code = "INITIALIZATION_WINDOWS_FAILED"
    _encoding = "utf-16-le"
    _max_name_bytes = 510
    _forbidden_chars = '/\\:\0*?"<>|'

    def _extra_invalid(self, name: str) -> bool:
        return (
            name.endswith((".", " "))
            or name.split(".", 1)[0].rstrip(" ").casefold() in _RESERVED_DEVICES
        )

    def __init__(self, api: Any = None) -> None:
        if ctypes.sizeof(_PTR) != 8 or (
            ctypes.sizeof(_UnicodeString),
            ctypes.sizeof(_ObjectAttributes),
            ctypes.sizeof(_IoStatusBlock),
        ) != (16, 48, 16):
            raise AiflowError("Windows x64 ABI is required", code="INITIALIZATION_UNSUPPORTED")
        p_u32, p_ptr = ctypes.POINTER(_U32), ctypes.POINTER(_PTR)
        p_oa, p_io = ctypes.POINTER(_ObjectAttributes), ctypes.POINTER(_IoStatusBlock)
        signatures: dict[str, tuple[Any, list[Any]]] = {
            "CreateFileW": (_PTR, [_PTR, _U32, _U32, _PTR, _U32, _U32, _PTR]),
            "NtCreateFile": (
                _I32,
                [p_ptr, _U32, p_oa, p_io, _PTR, _U32, _U32, _U32, _U32, _PTR, _U32],
            ),
            "RtlNtStatusToDosError": (_U32, [_I32]),
            "ReadFile": (_I32, [_PTR, _PTR, _U32, p_u32, _PTR]),
            "WriteFile": (_I32, [_PTR, _PTR, _U32, p_u32, _PTR]),
            "SetFilePointerEx": (_I32, [_PTR, ctypes.c_int64, _PTR, _U32]),
            "FlushFileBuffers": (_I32, [_PTR]),
            "GetFileInformationByHandle": (_I32, [_PTR, ctypes.POINTER(_HandleInformation)]),
            "GetVolumeInformationByHandleW": (
                _I32,
                [_PTR, _PTR, _U32, p_u32, p_u32, p_u32, _PTR, _U32],
            ),
            "SetFileInformationByHandle": (_I32, [_PTR, _I32, _PTR, _U32]),
            "CloseHandle": (_I32, [_PTR]),
        }
        if api is None:
            if (
                os.name != "nt"
                or sys.implementation.name != "cpython"
                or sys.version_info[:2] != (3, 11)
            ):
                raise AiflowError(
                    "Initialization requires Windows x64 and CPython 3.11",
                    code="INITIALIZATION_UNSUPPORTED",
                )
            try:
                kernel = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
                native = getattr(ctypes, "WinDLL")("ntdll", use_last_error=True)
            except OSError as error:
                raise AiflowError(
                    "Initialization Windows APIs are unavailable", code="INITIALIZATION_UNSUPPORTED"
                ) from error
            api = SimpleNamespace(
                **{
                    n: getattr(
                        native if n in {"NtCreateFile", "RtlNtStatusToDosError"} else kernel, n
                    )
                    for n in signatures
                }
            )
        super().__init__(api)
        for name, (result, arguments) in signatures.items():
            function = getattr(api, name)
            function.restype, function.argtypes = result, arguments

    def _failed(self, operation: str, winerror: int | None = None) -> AiflowError:
        if winerror is None:
            winerror = int(getattr(ctypes, "get_last_error")())
        return AiflowError(
            "Initialization Windows operation failed",
            code=self._failed_code,
            details={"operation": operation, "winerror": winerror & 0xFFFFFFFF},
        )

    def _register(self, handle: int | None, ownership: OwnedHandle) -> int:
        if handle in {None, 0, _INVALID_HANDLE}:
            raise self._failed("CreateFileW")
        assert handle is not None
        return self._register_checked(handle, ownership, lambda h: (self.identity(h), True))

    def _open_path(
        self, path: Path, access: int, share: int, flags: int, ownership: OwnedHandle
    ) -> int:
        buffer = ctypes.create_string_buffer(self._encode_abs(path) + b"\0\0")
        return self._register(
            self._api.CreateFileW(buffer, access, share, None, 3, flags, None), ownership
        )

    def _pin_ancestor(self, path: Path) -> int:
        return self._open_path(path, 0xA0, 3, 0x02200000, OwnedHandle(directory=True))

    def open_directory(self, path: Path, *, share_write: bool = False) -> int:
        return self._open_path(
            path,
            _DIRECTORY_ACCESS,
            3 if share_write else 1,
            0x02200000,
            OwnedHandle(directory=True),
        )

    def open_file(self, path: Path, *, writable: bool = False, allow_rename: bool = False) -> int:
        access = _FILE_READ | (_FILE_WRITE if writable else 0) | (_DELETE if allow_rename else 0)
        return self._open_path(
            path, access, 1, 0x00200000, OwnedHandle(False, writable, allow_rename)
        )

    def _create(self, parent: int, name: str, ownership: OwnedHandle, share: int) -> int:
        if not self._owned(parent).directory:
            raise self._invalid()
        encoded = self._encode_child(name)
        buffer = ctypes.create_string_buffer(encoded + b"\0\0")
        string = _UnicodeString(len(encoded), len(encoded) + 2, ctypes.cast(buffer, _PTR))
        attributes = _ObjectAttributes(
            ctypes.sizeof(_ObjectAttributes), parent, ctypes.pointer(string), 0x40, None, None
        )
        iosb, handle = _IoStatusBlock(), _PTR()
        access = (
            _DIRECTORY_ACCESS
            if ownership.directory
            else _FILE_READ
            | _FILE_WRITE
            | _SYNCHRONIZE
            | (_DELETE if ownership.allow_rename else 0)
        )
        options = 0x00200000 | 0x20 | (1 if ownership.directory else 0x40)
        status = int(
            self._api.NtCreateFile(
                ctypes.byref(handle),
                access,
                ctypes.byref(attributes),
                ctypes.byref(iosb),
                None,
                0x80,
                share,
                2,
                options,
                None,
                0,
            )
        )
        if status != 0:
            raise self._failed(
                "NtCreateFile", int(self._api.RtlNtStatusToDosError(_I32(status).value))
            )
        if iosb.status.status != 0 or iosb.information != 2:
            created = handle.value
            if created is not None and created not in {0, _INVALID_HANDLE}:
                self._handles[created] = ownership
                self.close(created)
            raise self._failed("NtCreateFile", 87)
        return self._register(handle.value, ownership)

    def create_directory(self, parent_handle: int, name: str, *, share_write: bool = False) -> int:
        return self._create(
            parent_handle, name, OwnedHandle(directory=True, created=True), 3 if share_write else 1
        )

    def create_file(self, parent_handle: int, name: str, *, allow_rename: bool = False) -> int:
        return self._create(parent_handle, name, OwnedHandle(False, True, allow_rename, True), 1)

    def _seek_start(self, handle: int) -> None:
        if not self._api.SetFilePointerEx(handle, 0, None, 0):
            raise self._failed("SetFilePointerEx")

    def _read_chunk(self, handle: int, amount: int) -> bytes:
        buffer, count = ctypes.create_string_buffer(amount), _U32()
        if not self._api.ReadFile(handle, buffer, amount, ctypes.byref(count), None):
            raise self._failed("ReadFile")
        if count.value > amount:
            raise self._failed("ReadFile", 87)
        return buffer.raw[: count.value]

    def _write_chunk(self, handle: int, chunk: bytes) -> None:
        buffer, count = ctypes.create_string_buffer(chunk), _U32()
        if not self._api.WriteFile(handle, buffer, len(chunk), ctypes.byref(count), None):
            raise self._failed("WriteFile")
        if count.value != len(chunk):
            raise self._failed("WriteFile", 29)

    def flush(self, handle: int) -> None:
        self._owned(handle)
        if not self._api.FlushFileBuffers(handle):
            raise self._failed("FlushFileBuffers")

    def identity(self, handle: int) -> dict[str, int]:
        self._owned(handle)
        info = _HandleInformation()
        if not self._api.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise self._failed("GetFileInformationByHandle")
        return {
            "volume": int(info.volume),
            "file_id": (int(info.index_high) << 32) | info.index_low,
            "links": int(info.links),
            "attributes": int(info.attributes),
            "size": (int(info.size_high) << 32) | info.size_low,
        }

    def volume(self, handle: int) -> dict[str, str | int]:
        self._owned(handle)
        name, filesystem = (_U16 * 256)(), (_U16 * 256)()
        serial, component, flags = _U32(), _U32(), _U32()
        if not self._api.GetVolumeInformationByHandleW(
            handle,
            name,
            256,
            ctypes.byref(serial),
            ctypes.byref(component),
            ctypes.byref(flags),
            filesystem,
            256,
        ):
            raise self._failed("GetVolumeInformationByHandleW")
        try:
            label = bytes(filesystem).decode("utf-16-le").split("\0", 1)[0]
        except UnicodeError as error:
            raise self._invalid() from error
        return {
            "filesystem": label,
            "flags": int(flags.value),
            "max_component": int(component.value),
        }

    def rename_no_replace(self, handle: int, target: Path) -> None:
        if not self._owned(handle).allow_rename:
            raise self._invalid()
        encoded = self._encode_abs(target)

        class Rename(ctypes.Structure):
            _fields_ = [
                ("flags", _U32),
                ("root", _PTR),
                ("length", _U32),
                ("name", ctypes.c_ubyte * (len(encoded) + 2)),
            ]

        if Rename.name.offset != 20:
            raise self._invalid()
        record = Rename(
            0,
            None,
            len(encoded),
            (ctypes.c_ubyte * (len(encoded) + 2)).from_buffer_copy(encoded + b"\0\0"),
        )
        if not self._api.SetFileInformationByHandle(
            handle, 3, ctypes.byref(record), ctypes.sizeof(record)
        ):
            raise self._failed("SetFileInformationByHandle")

    def close(self, handle: int) -> None:
        self._owned(handle)
        if not self._api.CloseHandle(handle):
            raise self._failed("CloseHandle")
        del self._handles[handle]
