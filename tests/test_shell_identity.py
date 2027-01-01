"""Exercise the Shell contract in memory; no real HWND, shortcut, or pin writes."""
from contextlib import contextmanager
import ctypes as C
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import shell_identity as identity


def test_windows_abi_layout_and_stable_identity():
    assert C.sizeof(identity._GUID) == 16
    assert C.sizeof(identity._PROPERTYKEY) == 20
    assert identity._PROPVARIANT.value.offset == 8
    assert C.sizeof(identity._PROPVARIANT) == (24 if C.sizeof(C.c_void_p) == 8 else 16)
    assert " " not in identity.APP_USER_MODEL_ID
    assert len(identity.APP_USER_MODEL_ID) <= 128


def test_window_icon_precedes_identity_and_partial_failure_is_removed(tmp_path, monkeypatch):
    icon = tmp_path / "品牌.ico"
    icon.write_bytes(b"test")
    calls = []

    def write(hwnd, values):
        calls.append((hwnd, values))
        if len(calls) == 1:
            raise OSError("second property failed")

    monkeypatch.setattr(identity, "_windows", lambda: SimpleNamespace(window_values=write))
    with pytest.raises(OSError, match="second property"):
        identity.set_window_identity(123, icon)
    assert calls == [(123, ((3, f"{icon.resolve()},0"), (5, identity.APP_USER_MODEL_ID))),
                     (123, ((3, None), (5, None)))]


def test_owned_shortcuts_never_enumerate_pins_or_touch_missing_links(tmp_path, monkeypatch):
    executable = tmp_path / "SpeakingAudioMakerApp.exe"
    executable.touch()
    desktop, programs = tmp_path / "桌面", tmp_path / "Programs"
    desktop.mkdir()
    programs.mkdir()
    shortcut = desktop / f"{identity.APP_NAME}.lnk"
    shortcut.write_bytes(b"owned link")
    pin = tmp_path / "User Pinned" / "TaskBar" / shortcut.name
    pin.parent.mkdir(parents=True)
    pin.write_bytes(b"user pin")
    calls = []
    api = SimpleNamespace(
        known_folder=lambda folder: desktop if folder is identity._DESKTOP else programs,
        shortcut_identity=lambda *arguments: calls.append(arguments))
    monkeypatch.setattr(identity, "_windows", lambda: api)
    assert identity.set_owned_shortcut_identities(executable) == (shortcut,)
    assert calls == [(shortcut, executable.resolve(), identity.APP_USER_MODEL_ID)]
    assert pin.read_bytes() == b"user pin"


def test_shortcut_alias_to_unrelated_file_is_rejected(tmp_path, monkeypatch):
    executable = tmp_path / "SpeakingAudioMakerApp.exe"
    executable.touch()
    desktop, programs = tmp_path / "Desktop", tmp_path / "Programs"
    desktop.mkdir()
    programs.mkdir()
    external = tmp_path / "other.lnk"
    external.write_bytes(b"external")
    shortcut = desktop / f"{identity.APP_NAME}.lnk"
    try:
        shortcut.symlink_to(external)
    except OSError:
        pytest.skip("Windows developer symlink privilege unavailable")
    api = SimpleNamespace(known_folder=lambda folder: desktop if folder is identity._DESKTOP else programs,
                          shortcut_identity=lambda *_: pytest.fail("must not open an external link"))
    monkeypatch.setattr(identity, "_windows", lambda: api)
    with pytest.raises(ValueError, match="重定向"):
        identity.set_owned_shortcut_identities(executable)
    assert external.read_bytes() == b"external"


class MemoryStore:
    """A real COM-shaped vtable validates pointer sizes, slots, and string lifetime."""
    def __init__(self, failure_property=None):
        self.writes, self.releases = [], 0

        @C.WINFUNCTYPE(identity._U, identity._P)
        def release(_):
            self.releases += 1
            return 0

        @C.WINFUNCTYPE(identity._HR, identity._P,
                       C.POINTER(identity._PROPERTYKEY), C.POINTER(identity._PROPVARIANT))
        def write(_, key, value):
            pid, variant = key.contents.pid, value.contents
            text = C.wstring_at(variant.text) if variant.vt == 31 else None
            self.writes.append((pid, variant.vt, text))
            return -2147467259 if pid == failure_property else 0

        self.callbacks = release, write
        self.table = (identity._P * 8)()
        self.table[2], self.table[6] = C.cast(release, identity._P), C.cast(write, identity._P)
        self.instance = identity._P(C.cast(self.table, identity._P).value)
        self.pointer = C.cast(C.pointer(self.instance), identity._P)


def window_api(store, *, owner=None):
    api = identity._WindowsShell.__new__(identity._WindowsShell)
    events = []

    @contextmanager
    def com():
        events.append("initialize")
        try:
            yield
        finally:
            events.append("uninitialize")

    def get_store(hwnd, iid, output):
        C.cast(output, C.POINTER(identity._P)).contents.value = store.pointer.value
        return 0

    def get_owner(hwnd, output):
        C.cast(output, C.POINTER(identity._U)).contents.value = identity.os.getpid() if owner is None else owner
        return 1

    api.com = com
    api.shell = SimpleNamespace(SHGetPropertyStoreForWindow=get_store)
    api.user = SimpleNamespace(GetWindowThreadProcessId=get_owner)
    return api, events


@pytest.mark.skipif(not hasattr(C, "WINFUNCTYPE"), reason="Windows COM ABI")
def test_native_window_store_writes_unicode_and_releases_interface():
    store = MemoryStore()
    api, events = window_api(store)
    api.window_values(123, ((3, "C:\\安装 目录\\品牌.ico,0"), (5, identity.APP_USER_MODEL_ID)))
    assert store.writes == [(3, 31, "C:\\安装 目录\\品牌.ico,0"), (5, 31, identity.APP_USER_MODEL_ID)]
    assert store.releases == 1 and events == ["initialize", "uninitialize"]


@pytest.mark.skipif(not hasattr(C, "WINFUNCTYPE"), reason="Windows COM ABI")
def test_cleanup_attempts_both_properties_and_releases_after_failure():
    store = MemoryStore(failure_property=3)
    api, events = window_api(store)
    with pytest.raises(OSError, match="80004005"):
        api.window_values(123, ((3, None), (5, None)))
    assert store.writes == [(3, 0, None), (5, 0, None)]
    assert store.releases == 1 and events[-1] == "uninitialize"


@pytest.mark.skipif(not hasattr(C, "WINFUNCTYPE"), reason="Windows COM ABI")
def test_foreign_window_is_rejected_before_getting_property_store():
    store = MemoryStore()
    api, events = window_api(store, owner=identity.os.getpid() + 1)
    with pytest.raises(ValueError, match="当前进程"):
        api.window_values(123, ((5, identity.APP_USER_MODEL_ID),))
    assert not store.writes and not events


@pytest.mark.skipif(identity.os.name != "nt", reason="Windows ShellLink integration")
def test_temporary_shortcut_round_trip_preserves_target_and_rejects_foreign_target(tmp_path, monkeypatch):
    """Use real COM against an artificial .lnk under pytest's artifact directory."""
    api = identity._WindowsShell()
    desktop, programs = tmp_path / "Desktop", tmp_path / "Programs"
    desktop.mkdir()
    programs.mkdir()
    executable, unrelated = tmp_path / "SpeakingAudioMakerApp.exe", tmp_path / "other.exe"
    executable.touch()
    unrelated.touch()
    shortcut = desktop / f"{identity.APP_NAME}.lnk"
    api.known_folder = lambda folder: desktop if folder is identity._DESKTOP else programs
    monkeypatch.setattr(identity, "_windows", lambda: api)

    @contextmanager
    def link_interfaces():
        with api.com():
            link, persist, store = identity._P(), identity._P(), identity._P()
            try:
                identity._checked(api.ole.CoCreateInstance(C.byref(identity._CLSID_LINK), None, 1,
                    C.byref(identity._IID_LINK), C.byref(link)), "create test ShellLink")
                query = identity._method(link, 0, identity._HR,
                                         C.POINTER(identity._GUID), C.POINTER(identity._P))
                identity._checked(query(link, C.byref(identity._IID_PERSIST), C.byref(persist)), "persist")
                identity._checked(query(link, C.byref(identity._IID_STORE), C.byref(store)), "store")
                yield link, persist, store
            finally:
                for pointer in (store, persist, link):
                    identity._release(pointer)

    def create_link(target):
        with link_interfaces() as (link, persist, _):
            identity._checked(identity._method(link, 20, identity._HR, C.c_wchar_p)(
                link, str(target)), "set test target")
            identity._checked(identity._method(persist, 6, identity._HR, C.c_wchar_p, C.c_int)(
                persist, str(shortcut), 1), "save test link")

    create_link(unrelated)
    original = shortcut.read_bytes()
    with pytest.raises(ValueError, match="目标不是本应用"):
        identity.set_owned_shortcut_identities(executable)
    assert shortcut.read_bytes() == original

    create_link(executable)
    assert identity.set_owned_shortcut_identities(executable) == (shortcut,)
    with link_interfaces() as (link, persist, store):
        identity._checked(identity._method(persist, 5, identity._HR, C.c_wchar_p, identity._U)(
            persist, str(shortcut), 0), "load saved test link")
        target = C.create_unicode_buffer(32768)
        identity._checked(identity._method(link, 3, identity._HR, C.POINTER(C.c_wchar), C.c_int,
            identity._P, identity._U)(link, target, len(target), None, 4), "read saved target")
        assert Path(target.value).resolve() == executable.resolve()
        key, variant = identity._PROPERTYKEY(identity._FMTID, 5), identity._PROPVARIANT()
        clear = api.ole.PropVariantClear
        clear.argtypes, clear.restype = [C.POINTER(identity._PROPVARIANT)], identity._HR
        try:
            identity._checked(identity._method(store, 5, identity._HR,
                C.POINTER(identity._PROPERTYKEY), C.POINTER(identity._PROPVARIANT))(
                    store, C.byref(key), C.byref(variant)), "read saved app identity")
            assert variant.vt == 31
            assert C.wstring_at(variant.text) == identity.APP_USER_MODEL_ID
        finally:
            clear(C.byref(variant))


@pytest.mark.parametrize("result,balanced", [(0, True), (1, True), (-2147417850, False)])
def test_com_initialization_balances_only_successful_calls(result, balanced):
    calls = []
    api = identity._WindowsShell.__new__(identity._WindowsShell)
    api.ole = SimpleNamespace(CoInitializeEx=lambda *_: result,
                              CoUninitialize=lambda: calls.append("uninitialize"))
    with api.com():
        calls.append("body")
    assert calls == (["body", "uninitialize"] if balanced else ["body"])
