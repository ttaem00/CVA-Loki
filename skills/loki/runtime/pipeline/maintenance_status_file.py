"""Read and diagnose the fixed maintenance status files."""

import ctypes

from ctypes import wintypes

from functools import cache

import os

_GENERIC_READ = 0x80000000

_SHARE_READ_WRITE_DELETE = 0x00000001 | 0x00000002 | 0x00000004

_OPEN_EXISTING = 3

_INVALID_HANDLE = ctypes.c_void_p(-1).value

@cache
def _kernel32():
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    api.CreateFileW.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    api.CloseHandle.restype = wintypes.BOOL
    return api

def _open_windows(path, access):
    handle = _kernel32().CreateFileW(
        os.fspath(path), access, _SHARE_READ_WRITE_DELETE, None, _OPEN_EXISTING, 0, None
    )
    if handle == _INVALID_HANDLE:
        code = ctypes.get_last_error()
        raise OSError(0, ctypes.FormatError(code), os.fspath(path), code)
    return handle

def _open_windows_reader(path, encoding):
    import msvcrt

    handle = _open_windows(path, _GENERIC_READ)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        _kernel32().CloseHandle(handle)
        raise
    try:
        return os.fdopen(fd, encoding=encoding)
    except BaseException:
        os.close(fd)
        raise
