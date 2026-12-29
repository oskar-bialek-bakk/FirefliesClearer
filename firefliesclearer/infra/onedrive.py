"""OneDrive upload state, read from the Windows Cloud Files API.

A file inside a OneDrive folder becomes a placeholder once OneDrive has taken
it over, and its in-sync flag is set only while the cloud copy matches the
local one. Files outside OneDrive, not yet uploaded, or with a pending change
all report False. Reading the state never downloads the file.
"""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path

_FILE_READ_ATTRIBUTES = 0x80
_SHARE_ALL = 0x7
_OPEN_EXISTING = 3
_BACKUP_SEMANTICS_AND_OPEN_REPARSE_POINT = 0x02200000
_PLACEHOLDER_INFO_BASIC = 0
_IN_SYNC = 1
_BUFFER_SIZE = 8192


class OneDriveDurability:
    def is_durable(self, path: Path) -> bool:
        if sys.platform != "win32":
            return False
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        cldapi = ctypes.WinDLL("cldapi")
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        cldapi.CfGetPlaceholderInfo.restype = ctypes.c_long
        cldapi.CfGetPlaceholderInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]

        handle = kernel32.CreateFileW(
            str(path),
            _FILE_READ_ATTRIBUTES,
            _SHARE_ALL,
            None,
            _OPEN_EXISTING,
            _BACKUP_SEMANTICS_AND_OPEN_REPARSE_POINT,
            None,
        )
        if handle == wintypes.HANDLE(-1).value:
            return False
        try:
            buffer = ctypes.create_string_buffer(_BUFFER_SIZE)
            returned = wintypes.DWORD()
            hresult = cldapi.CfGetPlaceholderInfo(
                handle, _PLACEHOLDER_INFO_BASIC, buffer, _BUFFER_SIZE, ctypes.byref(returned)
            )
        finally:
            kernel32.CloseHandle(handle)
        if hresult != 0:
            return False
        _pin_state, in_sync_state = (ctypes.c_int * 2).from_buffer(buffer)
        return bool(in_sync_state == _IN_SYNC)
