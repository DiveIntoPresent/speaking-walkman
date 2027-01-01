"""Desktop and installer gates without opening a native window or synthesis."""
from pathlib import Path
from types import SimpleNamespace
import threading

from fastapi import FastAPI
import pytest

from app import desktop
from app.paths import InstanceLock, default_data_root, atomic_json


@pytest.fixture
def close_workers(monkeypatch):
    """Defer worker start so tests can inspect the synchronous native callback."""
    queued, timers, real_thread = [], [], threading.Thread

    class DeferredThread:
        def __init__(self, *, target, daemon, args=()):
            assert daemon
            self.target = lambda: target(*args)

        def start(self):
            queued.append(self.target)

    def run_next():
        callback, errors = queued.pop(0), []

        def run():
            try:
                callback()
            except BaseException as error:
                errors.append(error)

        worker = real_thread(target=run, daemon=True)
        worker.start()
        worker.join(timeout=2)
        assert not worker.is_alive(), "exit check did not finish off the UI thread"
        if errors:
            raise errors[0]

    class DeferredTimer:
        def __init__(self, interval, function, args=()):
            self.interval, self.function, self.args, self.cancelled = interval, function, args, False
        def start(self): timers.append(self)
        def cancel(self): self.cancelled = True

    def finish():
        for timer in list(timers):
            if timer.interval == .2 and not timer.cancelled:
                timers.remove(timer)
                timer.function(*timer.args)

    monkeypatch.setattr(desktop.threading, "Thread", DeferredThread)
    monkeypatch.setattr(desktop.threading, "Timer", DeferredTimer)
    return SimpleNamespace(queued=queued, run_next=run_next, timers=timers, finish=finish)


def test_installed_data_path_is_stable_and_does_not_probe_exe_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "用户"))
    monkeypatch.setattr("app.paths.portable_root", lambda: tmp_path / "portable")
    assert default_data_root() == tmp_path / "用户" / "SpeakingAudioMaker"
    assert not (tmp_path / "portable").exists()


def test_instance_lock_excludes_second_process_handle_and_releases(tmp_path):
    path = tmp_path / "instance.lock"
    first, second = InstanceLock(path), InstanceLock(path)
    assert first.acquire()
    try:
        assert not second.acquire()
    finally:
        first.release()
    assert second.acquire()
    second.release()


def test_maintenance_does_not_stop_a_busy_recording(tmp_path, monkeypatch):
    atomic_json(tmp_path / "instance.json", {"base": "http://127.0.0.1:9999", "token": "local"})
    calls = []
    def request(state, method, path):
        calls.append((method, path))
        return 200, {"busy": True}
    monkeypatch.setattr(desktop, "instance_request", request)
    with InstanceLock(tmp_path / "instance.lock"):
        assert desktop.prepare_maintenance(tmp_path, timeout=.01) == 20
    assert calls == [("GET", "/api/desktop/status")]


def test_maintenance_stops_only_verified_idle_instance(tmp_path, monkeypatch):
    atomic_json(tmp_path / "instance.json", {"base": "http://127.0.0.1:9999", "token": "local"})
    active = InstanceLock(tmp_path / "instance.lock")
    assert active.acquire()
    def request(state, method, path):
        if method == "GET":
            return 200, {"busy": False}
        assert path == "/api/desktop/prepare-update"
        active.release()
        return 200, {"ready": True}
    monkeypatch.setattr(desktop, "instance_request", request)
    assert desktop.prepare_maintenance(tmp_path) == 0


def test_data_cleanup_requires_exact_app_directory_and_preserves_external_files(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    root = default_data_root()
    root.mkdir()
    (root / "sample.txt").write_text("private")
    external = tmp_path / "saved.mp3"
    external.write_bytes(b"outside")
    with pytest.raises(ValueError):
        desktop.cleanup_user_data(tmp_path)
    desktop.cleanup_user_data(root)
    assert not root.exists() and external.read_bytes() == b"outside"


def test_window_close_hides_busy_and_exits_idle(tmp_path, close_workers):
    events = []
    busy = [True]
    window = desktop.DesktopWindow("http://127.0.0.1:1234/?token=local", tmp_path, lambda: busy[0], lambda: events.append("stop"))
    window.window = SimpleNamespace(hide=lambda: events.append("hide"), show=lambda: events.append("show"), restore=lambda: events.append("restore"), evaluate_js=lambda _:True,
                                    destroy=lambda: events.append("destroy"))
    window.tray = SimpleNamespace(notify=lambda *_: None, stop=lambda: None)
    assert window.on_closing() is False
    assert events == ["hide"] and window.hidden
    window.show()
    assert not window.hidden
    busy[0] = False
    assert window.on_closing() is False and len(close_workers.queued) == 1
    assert "stop" not in events
    close_workers.run_next()
    request = window._exit_pending["request_id"]
    assert not window.exiting
    window.decide_exit(request, True)
    close_workers.finish()
    assert window.exiting and events[-2:] == ["stop", "destroy"]
    assert window.on_closing() is True


def test_external_navigation_never_replaces_local_ui_or_opens_file(tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(desktop.webbrowser, "open", opened.append)
    window = desktop.DesktopWindow("http://127.0.0.1:1234/?token=local", tmp_path, lambda: False, lambda: None)
    for uri, cancel in (("http://127.0.0.1:1234/api/file", False), ("blob:http://127.0.0.1:1234/abc", False), ("blob:https://example.org/abc", True), ("https://example.org/guide", True), ("file:///C:/secret.txt", True), ("javascript:alert(1)", True)):
        event = SimpleNamespace(Uri=uri, Cancel=False)
        window.navigation(None, event)
        assert event.Cancel == cancel
    assert opened == ["https://example.org/guide"]


def test_unsaved_edit_can_cancel_native_close(tmp_path, close_workers):
    stopped=[]
    window=desktop.DesktopWindow("http://127.0.0.1:1234",tmp_path,lambda:False,lambda:stopped.append(True))
    window.window=SimpleNamespace(evaluate_js=lambda _: True,
                                 show=lambda:None, restore=lambda:None, destroy=lambda:None)
    assert window.on_closing() is False and not stopped
    close_workers.run_next()
    assert not stopped and not window.exiting
    old_id = window._exit_pending["request_id"]
    assert window.decide_exit(old_id, False) == {"accepted": False}
    assert window.on_closing() is False
    close_workers.run_next()
    request_id = window._exit_pending["request_id"]
    assert request_id != old_id
    with pytest.raises(ValueError):
        window.decide_exit(old_id, True)
    window.decide_exit(request_id, True)
    close_workers.finish()
    assert stopped and window.exiting
    assert window.on_closing() is True


def test_update_route_rechecks_busy_and_blocks_job_admission(monkeypatch):
    service = SimpleNamespace(active=True, lock=threading.RLock(), compute_status=lambda: {"status": "idle"}, _worker_shutdown_failed=False)
    app = FastAPI()
    app.state.service = service
    stopped = []
    class Timer:
        def __init__(self, seconds, function): self.function = function
        def start(self): stopped.append(self.function)
    monkeypatch.setattr(desktop.threading, "Timer", Timer)
    desktop.attach_desktop_routes(app, None, lambda: None)
    endpoint = next(route.endpoint for route in app.routes if route.path == "/api/desktop/prepare-update")
    assert endpoint().status_code == 409
    assert not stopped
    service.active = False
    assert endpoint() == {"ready": True}
    assert service._worker_shutdown_failed and len(stopped) == 1


def test_update_never_discards_native_unsaved_changes():
    service=SimpleNamespace(active=False,lock=threading.RLock(),compute_status=lambda:{"status":"idle"},_worker_shutdown_failed=False)
    app=FastAPI();app.state.service=service
    controller=SimpleNamespace(has_unsaved_changes=lambda:True,request_exit=lambda **_:None)
    desktop.attach_desktop_routes(app,controller,lambda:None)
    endpoint=next(route.endpoint for route in app.routes if route.path=="/api/desktop/prepare-update")
    assert endpoint().status_code==409
    assert not service._worker_shutdown_failed


def test_tray_exit_can_cancel_busy_or_unsaved_work(tmp_path, close_workers):
    stopped=[]
    controller=desktop.DesktopWindow("http://127.0.0.1:1234",tmp_path,lambda:True,lambda:stopped.append(True))
    controller.window=SimpleNamespace(show=lambda:None,restore=lambda:None,evaluate_js=lambda _:True,
        destroy=lambda:None)
    request = controller.request_exit()
    close_workers.run_next()
    assert not stopped
    controller.decide_exit(request["request_id"], False)
    assert not stopped
    request = controller.request_exit()
    close_workers.run_next()
    controller.decide_exit(request["request_id"], True)
    close_workers.finish()
    assert stopped and controller.exiting


def test_taskbar_properties_are_installed_before_show_and_removed_before_destroy(tmp_path, monkeypatch):
    from app import shell_identity
    events = []
    icon = tmp_path / "assets" / "icons" / "speaking-audio-maker.ico"
    icon.parent.mkdir(parents=True)
    icon.write_bytes(b"fixture")
    monkeypatch.setattr(desktop, "resource_root", lambda: tmp_path)
    monkeypatch.setattr(shell_identity, "set_window_identity",
                        lambda hwnd, path: events.append(("set", hwnd, path)))
    monkeypatch.setattr(shell_identity, "clear_window_identity",
                        lambda hwnd: events.append(("clear", hwnd)))
    controller = desktop.DesktopWindow("http://127.0.0.1:1234", tmp_path,
                                       lambda: False, lambda: events.append("stop"))
    controller.window = SimpleNamespace(native=SimpleNamespace(
        Handle=SimpleNamespace(ToInt64=lambda: 4321)), evaluate_js=lambda _: False)
    controller.attach_shell_identity()
    assert events == [("set", 4321, icon)]
    assert controller.shell_identity_status == "configured"
    controller.exiting = True  # The worker/API accepted exit; native close runs next.
    assert controller.on_closing() is True
    assert events[-2:] == [("clear", 4321), "stop"]
    assert controller.shell_hwnd is None


def test_cancel_close_or_hide_busy_keeps_taskbar_identity(tmp_path, monkeypatch, close_workers):
    from app import shell_identity
    cleared = []
    monkeypatch.setattr(shell_identity, "clear_window_identity", cleared.append)
    controller = desktop.DesktopWindow("http://127.0.0.1:1234", tmp_path, lambda: True, lambda: None)
    controller.shell_hwnd = 4321
    controller.window = SimpleNamespace(hide=lambda: None)
    controller.tray = SimpleNamespace(notify=lambda *_: None)
    assert controller.on_closing() is False
    assert controller.shell_hwnd == 4321 and cleared == []
    controller.is_busy = lambda: False
    controller.window = SimpleNamespace(evaluate_js=lambda _: True, create_confirmation_dialog=lambda *_: False,
                                        show=lambda:None, restore=lambda:None)
    assert controller.on_closing() is False
    close_workers.run_next()
    assert controller.shell_hwnd == 4321 and cleared == []


def test_native_close_returns_before_js_and_coalesces_close_and_tray_requests(tmp_path, close_workers):
    ui_thread, checks, prompts, stopped = threading.get_ident(), [], [], []
    controller = desktop.DesktopWindow("http://127.0.0.1:1234", tmp_path,
                                       lambda: False, lambda: stopped.append(True))
    def evaluate(_):
        checks.append(threading.get_ident())
        return True
    def confirm(*_):
        prompts.append(threading.get_ident())
        return False
    controller.window = SimpleNamespace(show=lambda:None, restore=lambda:None,
        evaluate_js=evaluate, create_confirmation_dialog=confirm, destroy=lambda:None)

    assert controller.on_closing() is False
    assert checks == prompts == stopped == []
    assert len(close_workers.queued) == 1
    assert controller.on_closing() is False
    controller.request_exit()  # A simultaneous tray exit shares the pending guard.
    assert len(close_workers.queued) == 1 and checks == prompts == []
    close_workers.run_next()
    assert len(checks) == 1 and prompts == []
    assert checks[0] != ui_thread
    assert not stopped and not controller.exiting
    controller.decide_exit(controller._exit_pending["request_id"], False)
    assert controller.on_closing() is False  # Cancellation released the guard.
    assert len(close_workers.queued) == 1
    close_workers.run_next()
    assert len(checks) == 2 and prompts == [] and not controller.exiting


def test_api_exit_can_finish_while_a_native_close_check_is_still_queued(tmp_path, close_workers):
    events = []
    controller = desktop.DesktopWindow("http://127.0.0.1:1234", tmp_path,
                                       lambda: False, lambda: events.append("stop"))
    controller.window = SimpleNamespace(destroy=lambda: events.append("destroy"),
        evaluate_js=lambda _: pytest.fail("accepted API exit must not query a closed webview"))
    assert controller.on_closing() is False
    controller.exit()  # Maintenance/shutdown already accepted the exit.
    assert controller.on_closing() is True
    close_workers.run_next()
    assert controller.exiting and events == ["stop", "destroy", "stop"]


def test_renderer_failure_is_scheduled_on_owner_ui_thread_not_worker(tmp_path, close_workers, monkeypatch):
    import sys
    calls = []
    monkeypatch.setitem(sys.modules, "System", SimpleNamespace(Action=lambda callback: callback))
    controller = desktop.DesktopWindow("http://127.0.0.1:1234", tmp_path, lambda: False, lambda: None)
    native = SimpleNamespace(BeginInvoke=lambda action: calls.append(action))
    controller.window = SimpleNamespace(native=native, show=lambda: None, restore=lambda: None,
                                         evaluate_js=lambda _: False)
    controller._fallback_dialog = lambda request_id: calls.append(("ui-dialog", request_id))
    request_id = controller.request_exit()["request_id"]
    close_workers.run_next()
    assert len(calls) == 1 and callable(calls[0])
    assert controller._exit_pending["phase"] == "fallback"
    with pytest.raises(ValueError):
        controller.decide_exit(request_id, True)  # An old HTML accept cannot beat the fallback.
    calls.pop()()  # Represents the owner UI dispatcher, not the worker.
    assert calls == [("ui-dialog", request_id)]
    controller.decide_exit(request_id, False, fallback=True)
    assert controller._exit_pending is None and not controller.exiting


def test_exit_http_auth_stale_decisions_and_legacy_shutdown_share_the_guard(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.server import create_app
    token = "isolated-native-exit-test-token"
    auth = {"X-App-Token": token}
    app = create_app(tmp_path, token=token, edition="trial", model_config={"id": "test"})
    controller = desktop.DesktopWindow("http://127.0.0.1:1234", tmp_path, lambda: False, lambda: None)
    scheduled = []
    class Timer:
        def __init__(self, interval, function, args=()):
            self.function, self.args = function, args
        def start(self): scheduled.append(self)
    # No UI dispatcher in this API test. The native tests cover dispatch separately.
    def request_exit(source="page"):
        if not controller._exit_pending:
            controller._exit_pending = {"request_id": "f" * 32, "phase": "page"}
        return {"desktop": True, "request_id": controller._exit_pending["request_id"]}
    monkeypatch.setattr(controller, "request_exit", request_exit)
    attach = desktop.attach_desktop_routes(app, controller, lambda: None)
    with TestClient(app) as client:
        assert client.post("/api/desktop/exit-request").status_code == 403
        assert client.post("/api/desktop/exit-request", headers=auth | {"Origin": "https://foreign.example"}).status_code == 403
        requested = client.post("/api/desktop/exit-request", headers=auth).json()
        assert requested == client.post("/api/shutdown", headers=auth).json()
        assert not app.state.service.cancel_event.is_set()
        assert client.post("/api/desktop/exit-decision", headers=auth,
                           json={"request_id": "e" * 32, "accept": True}).status_code == 409
        assert client.post("/api/desktop/exit-decision", headers=auth,
                           json={"request_id": requested["request_id"], "accept": False}).json() == {"accepted": False}
        assert not app.state.service._worker_shutdown_failed
        request_exit()
        monkeypatch.setattr(desktop.threading, "Timer", Timer)
        response = client.post("/api/desktop/exit-decision", headers=auth,
                               json={"request_id": requested["request_id"], "accept": True})
        assert response.json() == {"accepted": True}
        assert app.state.service._worker_shutdown_failed and len(scheduled) == 1
        assert client.post("/api/desktop/exit-decision", headers=auth,
                           json={"request_id": requested["request_id"], "accept": True}).status_code == 409


def test_busy_close_without_tray_still_returns_before_any_dialog(tmp_path, close_workers):
    checks = []
    controller = desktop.DesktopWindow("http://127.0.0.1:1234", tmp_path, lambda: True, lambda: None)
    controller.window = SimpleNamespace(show=lambda: None, restore=lambda: None,
                                         evaluate_js=lambda script: checks.append(script) or True)
    assert controller.on_closing() is False
    assert checks == [] and len(close_workers.queued) == 1
    close_workers.run_next()
    assert len(checks) == 1 and '"busy": true' in checks[0]
    assert controller._exit_pending["phase"] == "page"
