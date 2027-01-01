"""Thin native window around the authenticated loopback UI; no JS file bridge."""
from __future__ import annotations

import ctypes
import http.client
import json
import logging
import os
from pathlib import Path
import shutil
import threading
import time
import uuid
from urllib.parse import urlsplit
import webbrowser
from pydantic import BaseModel, ConfigDict, Field

from .paths import (InstanceLock, clear_readonly, default_data_root, io_path,
                    is_reparse, read_json, remove_file_retry, resource_root, rmdir_retry)


class ExitDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    accept: bool


def installer_active() -> bool:
    """A running installer holds this local-session mutex until update ends."""
    if os.name != "nt":
        return False
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenMutexW(0x00100000, False, "Local\\SpeakingAudioMaker-Installer")
    if handle:
        kernel.CloseHandle(handle)
        return True
    return ctypes.get_last_error() == 5  # Fail closed if another user owns it.


def local_address(instance):
    parsed = urlsplit(instance["base"])
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}
            or parsed.username or parsed.password or parsed.path not in {"", "/"}
            or parsed.query or parsed.fragment or not isinstance(instance.get("token"), str)
            or not instance["token"]):
        raise ValueError("实例地址或访问凭证无效。")
    port = parsed.port or 80
    if not 1 <= port <= 65535:
        raise ValueError("实例端口无效。")
    return parsed.hostname, port


def instance_request(instance, method, path):
    host, port = local_address(instance)
    connection = http.client.HTTPConnection(host, port, timeout=3)
    try:
        connection.request(method, path, headers={"X-App-Token": instance["token"]})
        response = connection.getresponse()
        content = response.read(128 * 1024)
        return response.status, json.loads(content) if content else {}
    finally:
        connection.close()


def prepare_maintenance(root: Path, timeout=20) -> int:
    """0: safely stopped; 20: busy; 21: unknown/unresponsive. Never kill a task."""
    root = Path(root)
    lock = InstanceLock(root / "instance.lock", create=False)
    if lock.acquire():
        lock.release()
        return 0
    try:
        state = read_json(root / "instance.json")
        if not isinstance(state, dict):
            return 21
        code, status = instance_request(state, "GET", "/api/desktop/status")
        if not isinstance(status, dict):
            return 21
        if code == 404:  # Compatibility with the last portable release.
            code, status = instance_request(state, "GET", "/api/compute")
            if code != 200 or not isinstance(status, dict):
                return 21
            busy = status.get("job_active") or status.get("status") == "testing"
        elif code == 200:
            busy = status.get("busy", True)
        else:
            return 21
        if busy:
            return 20
        endpoint = "/api/desktop/prepare-update" if "busy" in status else "/api/shutdown"
        code, _ = instance_request(state, "POST", endpoint)
        if code == 409:
            return 20
        if code != 200:
            return 21
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if lock.acquire():
                lock.release()
                return 0
            time.sleep(.15)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException):
        return 21
    return 21


def cleanup_user_data(root: Path):
    """Only called after an explicit uninstall confirmation, never for upgrades."""
    supplied = Path(root)
    expected = default_data_root()
    if supplied.absolute() != expected.absolute() or supplied.resolve() != expected.absolute():
        raise ValueError("拒绝清理非默认应用数据目录。")
    if not supplied.exists():
        return
    if prepare_maintenance(supplied) != 0:
        raise RuntimeError("软件尚未完全退出，未删除个人数据。")
    if is_reparse(supplied):
        raise ValueError("数据目录是联接，未删除个人数据。")
    def failed(error):
        raise error
    for current, dirs, files in os.walk(io_path(supplied), followlinks=False, onerror=failed):
        if any(is_reparse(Path(current) / name) for name in [*dirs, *files]):
            raise ValueError("数据目录含外部链接，未删除个人数据。")
    for current, dirs, files in os.walk(io_path(supplied), topdown=False, followlinks=False, onerror=failed):
        for name in files:
            path = Path(current) / name
            clear_readonly(path)
            remove_file_retry(path, missing_ok=False)
        for name in dirs:
            path = Path(current) / name
            clear_readonly(path)
            rmdir_retry(path)
    rmdir_retry(supplied)


def webview2_available() -> bool:
    if os.name != "nt":
        return False
    import winreg
    suffix = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    for hive, key in ((winreg.HKEY_CURRENT_USER, "Software\\" + suffix),
                      (winreg.HKEY_LOCAL_MACHINE, "Software\\WOW6432Node\\" + suffix)):
        try:
            with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as handle:
                value = str(winreg.QueryValueEx(handle, "pv")[0])
                if value and value != "0.0.0.0":
                    return True
        except OSError:
            pass
    return False


class DesktopWindow:
    def __init__(self, url, data_root, is_busy, stop_server):
        self.url, self.data_root = url, Path(data_root)
        self.is_busy, self.stop_server = is_busy, stop_server
        self.window = None
        self.tray = None
        self.exiting = False
        self.hidden = False
        self.shell_hwnd = None
        self.shell_identity_status = "not_set"
        self._exit_check = threading.RLock()
        self._exit_pending = None

    def show(self):
        if self.window:
            self.window.show()
            self.window.restore()
            self.hidden = False

    def has_unsaved_changes(self, timeout=2.0):
        window = self.window
        if not window:
            return False
        result = {"dirty": True}
        done = threading.Event()
        def check():
            try:
                result["dirty"] = bool(window.evaluate_js(
                    "!window.samHasUnsavedChanges || Boolean(window.samHasUnsavedChanges())"))
            except Exception:
                result["dirty"] = True
            finally:
                done.set()
        threading.Thread(target=check, daemon=True).start()
        return result["dirty"] if done.wait(timeout) else True

    def request_exit(self, source="native"):
        """The native closing event only queues work, never waits for JS/dialogs."""
        if not self.window:
            self.exit()
            return {"desktop": True, "exiting": True}
        with self._exit_check:
            if self.exiting:
                return {"desktop": True, "exiting": True}
            if self._exit_pending:
                request_id = self._exit_pending["request_id"]
                # Recheck liveness on repeated close, without stacking dialogs.
                if (self._exit_pending["phase"] == "page" and self._exit_pending.get("ack")
                        and not self._exit_pending.get("dispatching")):
                    self._exit_pending["dispatching"] = True
                    threading.Thread(target=self._dispatch_exit, args=(request_id,), daemon=True).start()
                return {"desktop": True, "request_id": request_id}
            request_id = uuid.uuid4().hex
            self._exit_pending = {"request_id": request_id, "phase": "page", "source": source,
                                  "dispatching": True}
            threading.Thread(target=self._dispatch_exit, args=(request_id,), daemon=True).start()
            return {"desktop": True, "request_id": request_id}

    def _dispatch_exit(self, request_id):
        if not self.window:
            self.exit()
            return
        watchdog = threading.Timer(3, self._fallback_exit, args=(request_id,))
        watchdog.daemon = True
        watchdog.start()
        try:
            with self._exit_check:
                if not self._pending(request_id, "page"):
                    return
            self.show()
            payload = json.dumps({"request_id": request_id, "busy": bool(self.is_busy())})
            acknowledged = self.window.evaluate_js(
                f"Boolean(window.samRequestExit && window.samRequestExit({payload}))")
            with self._exit_check:
                if acknowledged is True and self._pending(request_id, "page"):
                    self._exit_pending["ack"] = True
                    return
                fallback_already = acknowledged is True and self._pending(request_id, "fallback")
            if fallback_already:
                threading.Thread(target=self._clear_page_exit, args=(request_id,), daemon=True).start()
                return
            self._fallback_exit(request_id)
        except Exception:
            self._fallback_exit(request_id)
        finally:
            watchdog.cancel()
            with self._exit_check:
                if self._pending(request_id):
                    self._exit_pending["dispatching"] = False

    def _pending(self, request_id, phase=None):
        return bool(not self.exiting and self._exit_pending
                    and self._exit_pending["request_id"] == request_id
                    and (phase is None or self._exit_pending["phase"] == phase))

    def decide_exit(self, request_id, accept, *, fallback=False):
        with self._exit_check:
            if not self._pending(request_id, "fallback" if fallback else "page"):
                raise ValueError("退出确认已失效，请重新操作。")
            if not accept:
                self._exit_pending = None
                return {"accepted": False}
            self._exit_pending["phase"] = "accepted"
            timer = threading.Timer(.2, self._finish_exit, args=(request_id,))
            timer.daemon = True
            timer.start()
            return {"accepted": True}

    def _finish_exit(self, request_id):
        with self._exit_check:
            if not self._pending(request_id, "accepted"):
                return
        self.exit()

    def _fallback_exit(self, request_id):
        with self._exit_check:
            if not self._pending(request_id, "page"):
                return
            self._exit_pending["phase"] = "fallback"
        try:
            # Schedule, don't synchronously Invoke from a closing event. The
            # owner/UI-thread Win32 dialog avoids pythonnet worker modal loops.
            from System import Action
            self.window.native.BeginInvoke(Action(lambda: self._fallback_dialog(request_id)))
        except Exception:
            with self._exit_check:
                if self._pending(request_id, "fallback"):
                    self._exit_pending = None
            logging.getLogger(__name__).exception("Unable to display the exit fallback")

    def _fallback_dialog(self, request_id):
        with self._exit_check:
            if not self._pending(request_id, "fallback"):
                return
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
        user32.MessageBoxW.restype = ctypes.c_int
        hwnd = int(self.window.native.Handle.ToInt64())
        text = "页面暂时无法响应，无法确认是否有未保存的修改。\n确定将放弃未保存修改并退出；取消将返回软件。"
        if self.is_busy():
            text += "\n正在进行的任务也会停止，已完成进度保留。"
        accepted = user32.MessageBoxW(hwnd, text, "退出软件", 0x00000001 | 0x00000030 | 0x00000100) == 1
        try:
            self.decide_exit(request_id, accepted, fallback=True)
            if not accepted:
                threading.Thread(target=self._clear_page_exit, args=(request_id,), daemon=True).start()
        except ValueError:
            pass

    def _clear_page_exit(self, request_id):
        try:
            self.window.evaluate_js(f"window.samCancelExit && window.samCancelExit({json.dumps(request_id)})")
        except Exception:
            pass  # A nonresponsive page can recover on the next request.

    def on_closing(self):
        if self.exiting:
            self.clear_shell_identity()
            self.stop_server()
            return True
        if self.is_busy():
            if self.tray:
                self.window.hide()
                self.hidden = True
                try:
                    self.tray.notify("录音正在继续，双击托盘图标可返回。", "口语随身听制作器")
                except Exception:
                    pass
            else:
                # If the OS tray is unavailable, offer the same asynchronous
                # stop/return dialog; never block the native closing callback.
                self.request_exit(source="close-without-tray")
            return False
        # WinForms invokes this callback synchronously on its UI thread. Cancel
        # this close before checking JavaScript, whose result needs that thread.
        self.request_exit()
        return False

    def exit(self):
        with self._exit_check:
            if self.exiting:
                return
            self.exiting = True
            self._exit_pending = None
        self.stop_server()
        if self.window:
            self.window.destroy()
        if self.tray:
            self.tray.stop()

    def navigation(self, sender, event):
        uri = str(event.Uri)
        parsed, local = urlsplit(uri), urlsplit(self.url)
        if parsed.scheme == local.scheme and parsed.netloc == local.netloc:
            return
        if parsed.scheme == "blob":
            inner = urlsplit(uri[5:])
            if inner.scheme == local.scheme and inner.netloc == local.netloc:
                return  # TXT Blob downloads created by the local editor.
        event.Cancel = True
        if parsed.scheme in {"https", "http"} and parsed.hostname and not parsed.username and not parsed.password:
            webbrowser.open(uri)

    def attach_navigation_guard(self):
        # Installed before the initial document loads. External pages never
        # replace the authenticated application's native window.
        self.window.native.webview.NavigationStarting += self.navigation

    def attach_shell_identity(self):
        if os.name != "nt":
            return
        from .shell_identity import set_window_identity
        try:
            hwnd = int(self.window.native.Handle.ToInt64())
            set_window_identity(hwnd, resource_root() / "assets" / "icons" / "speaking-audio-maker.ico")
            self.shell_hwnd = hwnd
            self.shell_identity_status = "configured"
        except (OSError, ValueError, AttributeError):
            self.shell_identity_status = "failed"
            logging.getLogger(__name__).exception("Unable to set the application taskbar identity")

    def clear_shell_identity(self):
        if self.shell_hwnd is not None:
            from .shell_identity import clear_window_identity
            try:
                clear_window_identity(self.shell_hwnd)
            except OSError:
                logging.getLogger(__name__).exception("Unable to clear the application window identity")
            finally:
                self.shell_hwnd = None

    def create(self, *, tray=True, webview_module=None):
        if os.name == "nt":
            from .shell_identity import set_process_identity
            set_process_identity()
        if webview_module is None:
            if not webview2_available():
                raise RuntimeError("缺少 WebView2 运行组件。请重新运行本软件安装包，安装器会自动准备组件。")
            import webview as webview_module
        webview_module.settings["ALLOW_DOWNLOADS"] = True
        webview_module.settings["ALLOW_FILE_URLS"] = False
        webview_module.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
        webview_module.settings["REMOTE_DEBUGGING_PORT"] = None
        controller = self
        class FolderPicker:
            def _is_home_page(self):
                current = urlsplit(controller.window.get_current_url() or "")
                local = urlsplit(controller.url)
                return (current.scheme == local.scheme and current.netloc == local.netloc
                        and current.path in {"", "/"})

            def choose_migration_folder(self):
                if not self._is_home_page() or controller.is_busy():
                    return None
                selected = controller.window.create_file_dialog(webview_module.FileDialog.FOLDER,
                    allow_multiple=False)
                return str(selected[0]) if selected else None

            def choose_export_folder(self):
                if not self._is_home_page():
                    return None
                selected = controller.window.create_file_dialog(webview_module.FileDialog.FOLDER,
                    allow_multiple=False)
                return str(selected[0]) if selected else None
        self.window = webview_module.create_window("口语随身听制作器", self.url,
            width=1180, height=820, min_size=(760, 580), text_select=True, zoomable=True, js_api=FolderPicker())
        self.window.events.closing += self.on_closing
        self.window.events.closed += self.stop_server
        self.window.events.before_show += self.attach_navigation_guard
        self.window.events.before_show += self.attach_shell_identity
        if tray:
            try:
                import pystray
                from PIL import Image
                with Image.open(resource_root() / "assets" / "icons" / "speaking-audio-maker.png") as source:
                    image = source.convert("RGBA")
                image.thumbnail((64, 64), Image.Resampling.LANCZOS)
                self.tray = pystray.Icon("SpeakingAudioMaker", image, "口语随身听制作器",
                    menu=pystray.Menu(pystray.MenuItem("打开制作器", lambda *_: self.show(), default=True),
                                     pystray.MenuItem("退出", lambda *_: self.request_exit())))
                self.tray.run_detached()
            except Exception:
                self.tray = None
        return webview_module

    def run(self, *, tray=True):
        webview = self.create(tray=tray)
        try:
            webview.start(gui="edgechromium", private_mode=True,
                          storage_path=str(self.data_root / "webview"), debug=False,
                          icon=str(resource_root() / "assets" / "icons" / "speaking-audio-maker.ico"))
        finally:
            self.stop_server()
            if self.tray:
                self.tray.stop()


def attach_desktop_routes(app, controller, stop_server):
    """Routes inherit create_app's loopback, token and Origin middleware."""
    from fastapi.responses import JSONResponse
    service = app.state.service
    if controller:
        app.state.request_desktop_exit = controller.request_exit

    def busy():
        return bool(service.active or service.compute_status().get("job_active"))

    @app.get("/api/desktop/status")
    def status():
        return {"desktop": controller is not None, "busy": busy(), "hidden": bool(controller and controller.hidden),
                "shell_identity": getattr(controller, "shell_identity_status", "not_set")}

    @app.post("/api/desktop/show")
    def show():
        if controller:
            controller.show()
        return {"shown": controller is not None}

    @app.post("/api/desktop/exit-request")
    def exit_request():
        return controller.request_exit(source="page") if controller else {"desktop": False}

    @app.post("/api/desktop/exit-decision")
    def exit_decision(body: ExitDecision):
        if not controller:
            return JSONResponse({"detail": "当前没有桌面退出请求。"}, 409)
        # Never queue a cancel behind a model/export/import service lock. The
        # controller owns its separate short-lived request lock.
        try:
            result = controller.decide_exit(body.request_id, body.accept)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, 409)
        if result["accepted"]:
            if hasattr(service, "begin_shutdown"):
                service.begin_shutdown()
            else:
                service._worker_shutdown_failed = True
        return result

    @app.post("/api/desktop/prepare-update")
    def prepare_update():
        with service.lock:
            if busy():
                return JSONResponse({"detail": "任务运行中，请完成或取消后再安装更新。"}, 409)
        if controller and controller.has_unsaved_changes():
            return JSONResponse({"detail": "尚有未保存修改，请保存或主动退出软件后再安装更新。"}, 409)
        with service.lock:
            if busy():
                return JSONResponse({"detail": "任务运行中，请完成或取消后再安装更新。"}, 409)
            # Stop admission immediately; don't let a new job race the shutdown.
            if hasattr(service, "begin_shutdown"):
                service.begin_shutdown()
            else:
                service._worker_shutdown_failed = True
            threading.Timer(.2, controller.exit if controller else stop_server).start()
            return {"ready": True}
