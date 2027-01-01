"""Windows taskbar identity, without touching Shell caches or user pins.

Call set_process_identity before creating any UI. Set window properties from
pywebview's synchronous before_show callback, and clear them only after a close
has been accepted, while the HWND still exists. COM interfaces stay on the
calling thread and are released before each function returns.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes as C
import os
from pathlib import Path
import time
import uuid

from .paths import is_unc_path


APP_USER_MODEL_ID = "SpeakingAudioMaker.Desktop"
APP_NAME = "口语随身听制作器"
_P = C.c_void_p
_U = C.c_uint32
_HR = C.c_int32


class _GUID(C.Structure):
    _fields_ = [("data1", _U), ("data2", C.c_uint16),
                ("data3", C.c_uint16), ("data4", C.c_ubyte * 8)]


def _guid(value):
    return _GUID.from_buffer_copy(uuid.UUID(value).bytes_le)


class _PROPERTYKEY(C.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", _U)]


class _Value(C.Union):
    # PROPVARIANT's largest union members contain a count and a pointer.
    _fields_ = [("text", _P), ("alignment", C.c_uint64),
                ("space", C.c_byte * (16 if C.sizeof(_P) == 8 else 8))]


class _PROPVARIANT(C.Structure):
    _anonymous_ = ("value",)
    _fields_ = [("vt", C.c_uint16), ("reserved", C.c_uint16 * 3),
                ("value", _Value)]


_FMTID = _guid("9f4c2855-9f79-4b39-a8d0-e1d42de1d5f3")
_IID_STORE = _guid("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99")
_IID_LINK = _guid("000214f9-0000-0000-c000-000000000046")
_IID_PERSIST = _guid("0000010b-0000-0000-c000-000000000046")
_CLSID_LINK = _guid("00021401-0000-0000-c000-000000000046")
_DESKTOP = _guid("b4bfcc3a-db2c-424c-b029-7fe99a87c641")
_PROGRAMS = _guid("a77f5d77-2e2b-44c3-a6a2-aba601054a51")


def _checked(result, operation):
    # A truncated identity is not a successful identity assignment.
    if result != 0:
        raise OSError(f"{operation}: HRESULT 0x{result & 0xffffffff:08x}")


def _method(obj, slot, result, *arguments):
    table = C.cast(obj, C.POINTER(C.POINTER(_P))).contents
    return C.WINFUNCTYPE(result, _P, *arguments)(table[slot])


def _release(obj):
    if obj.value:
        _method(obj, 2, _U)(obj)


class _WindowsShell:
    def __init__(self):
        self.shell = C.WinDLL("shell32")
        self.ole = C.WinDLL("ole32")
        self.user = C.WinDLL("user32")
        signatures = (
            (self.shell.SetCurrentProcessExplicitAppUserModelID, [C.c_wchar_p], _HR),
            (self.shell.SHGetPropertyStoreForWindow,
             [_P, C.POINTER(_GUID), C.POINTER(_P)], _HR),
            (self.shell.SHGetKnownFolderPath,
             [C.POINTER(_GUID), _U, _P, C.POINTER(_P)], _HR),
            (self.shell.SHChangeNotify, [C.c_int32, _U, _P, _P], None),
            (self.ole.CoInitializeEx, [_P, _U], _HR),
            (self.ole.CoUninitialize, [], None),
            (self.ole.CoTaskMemFree, [_P], None),
            (self.ole.CoCreateInstance,
             [C.POINTER(_GUID), _P, _U, C.POINTER(_GUID), C.POINTER(_P)], _HR),
            (self.user.GetWindowThreadProcessId, [_P, C.POINTER(_U)], _U),
        )
        for function, arguments, result in signatures:
            function.argtypes, function.restype = arguments, result

    @contextmanager
    def com(self):
        result = self.ole.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
        # An existing apartment of either model is already initialized.
        if result < 0 and result != -2147417850:  # RPC_E_CHANGED_MODE
            _checked(result, "CoInitializeEx")
        try:
            yield
        finally:
            if result >= 0:  # Includes S_FALSE; balance only our successful call.
                self.ole.CoUninitialize()

    def set_value(self, store, property_id, text):
        key, value = _PROPERTYKEY(_FMTID, property_id), _PROPVARIANT()
        # SetValue copies this borrowed buffer. Never PropVariantClear it.
        buffer = C.create_unicode_buffer(text) if text is not None else None
        if buffer is not None:
            value.vt, value.text = 31, C.cast(buffer, _P).value  # VT_LPWSTR
        _checked(_method(store, 6, _HR, C.POINTER(_PROPERTYKEY),
                         C.POINTER(_PROPVARIANT))(store, C.byref(key), C.byref(value)),
                 "IPropertyStore.SetValue")

    def window_values(self, hwnd, values):
        owner = _U()
        if (not self.user.GetWindowThreadProcessId(hwnd, C.byref(owner))
                or owner.value != os.getpid()):
            raise ValueError("拒绝修改不属于当前进程的窗口属性")
        with self.com():
            store = _P()
            try:
                _checked(self.shell.SHGetPropertyStoreForWindow(
                    hwnd, C.byref(_IID_STORE), C.byref(store)), "window property store")
                errors = []
                for property_id, text in values:
                    try:
                        self.set_value(store, property_id, text)
                    except OSError as error:
                        if text is not None:
                            raise
                        errors.append(error)  # Still try to remove every property.
                if errors:
                    raise errors[0]
                # Window properties take effect immediately; Commit has no effect.
            finally:
                _release(store)

    def known_folder(self, folder_id):
        value = _P()
        try:
            _checked(self.shell.SHGetKnownFolderPath(
                C.byref(folder_id), 0, None, C.byref(value)), "known folder")
            return Path(C.wstring_at(value))
        finally:
            if value.value:
                self.ole.CoTaskMemFree(value)

    def shortcut_identity(self, path, executable, app_id):
        with self.com():
            link, persist, store = _P(), _P(), _P()
            try:
                _checked(self.ole.CoCreateInstance(C.byref(_CLSID_LINK), None, 1,
                    C.byref(_IID_LINK), C.byref(link)), "create ShellLink")
                query = _method(link, 0, _HR, C.POINTER(_GUID), C.POINTER(_P))
                _checked(query(link, C.byref(_IID_PERSIST), C.byref(persist)), "IPersistFile")
                load_fn = _method(persist, 5, _HR, C.c_wchar_p, _U)
                save_fn = _method(persist, 6, _HR, C.c_wchar_p, C.c_int)
                retry_hresults = {0x80030020, 0x80030021, 0x80070005}
                def _with_retry(call, op):
                    deadline = time.monotonic() + 2.5
                    delay = .04
                    while True:
                        hr = call()
                        if hr == 0 or (hr & 0xFFFFFFFF) not in retry_hresults or time.monotonic() >= deadline:
                            _checked(hr, op)
                            return
                        time.sleep(delay)
                        delay = min(delay * 1.6, .25)
                _with_retry(lambda: load_fn(persist, str(path), 2), "load shortcut")
                target = C.create_unicode_buffer(32768)
                _checked(_method(link, 3, _HR, C.POINTER(C.c_wchar), C.c_int,
                    _P, _U)(link, target, len(target), None, 4), "read shortcut target")
                expanded = os.path.expandvars(target.value) if target.value else ""
                if not expanded or is_unc_path(expanded) or Path(expanded).resolve() != executable:
                    raise ValueError(f"快捷方式目标不是本应用：{path}")
                _checked(query(link, C.byref(_IID_STORE), C.byref(store)), "shortcut property store")
                self.set_value(store, 5, app_id)
                _checked(_method(store, 7, _HR)(store), "commit shortcut properties")
                _with_retry(lambda: save_fn(persist, str(path), 1), "save shortcut")
                item = C.create_unicode_buffer(str(path))
                self.shell.SHChangeNotify(0x2000, 0x1005, C.cast(item, _P), None)
            finally:
                for obj in (store, persist, link):
                    _release(obj)


def _windows():
    if os.name != "nt":
        raise OSError("Windows Shell identity is only available on Windows")
    return _WindowsShell()


def set_process_identity():
    """Assign the stable ID to this process before native windows or tray UI."""
    _checked(_windows().shell.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID),
             "SetCurrentProcessExplicitAppUserModelID")


def set_window_identity(hwnd: int, icon_path: Path):
    """Set the direct ICO resource first, then the matching ID to refresh Shell."""
    icon_path = Path(icon_path).resolve(strict=True)
    if not hwnd or icon_path.suffix.lower() != ".ico" or not icon_path.is_file():
        raise ValueError("A live HWND and an existing ICO file are required")
    api = _windows()
    try:
        api.window_values(hwnd, ((3, f"{icon_path},0"), (5, APP_USER_MODEL_ID)))
    except OSError:
        try:
            api.window_values(hwnd, ((3, None), (5, None)))
        except OSError:
            pass
        raise


def clear_window_identity(hwnd: int):
    """Remove our window properties before its accepted close destroys the HWND."""
    if hwnd:
        _windows().window_values(hwnd, ((3, None), (5, None)))


def set_owned_shortcut_identities(executable: Path):
    """Update only this app's existing Desktop/Programs links, never user pins.

    Call during shortcut creation/installation, with the installed EXE path.
    Missing links are skipped; a link pointing elsewhere is rejected unchanged.
    """
    executable = Path(executable).resolve(strict=True)
    if executable.name.lower() != "speakingaudiomakerapp.exe" or not executable.is_file():
        raise ValueError("Expected the installed SpeakingAudioMakerApp.exe")
    api = _windows()
    paths = (api.known_folder(_DESKTOP).resolve() / f"{APP_NAME}.lnk",
             api.known_folder(_PROGRAMS).resolve() / APP_NAME / f"{APP_NAME}.lnk")
    changed = []
    for path in paths:
        # Do not follow a user-replaced link/junction into an unrelated directory.
        if path.is_symlink() or path.resolve() != path.absolute():
            raise ValueError(f"快捷方式路径已重定向：{path}")
        if path.is_file():
            api.shortcut_identity(path, executable, APP_USER_MODEL_ID)
            changed.append(path)
    return tuple(changed)
