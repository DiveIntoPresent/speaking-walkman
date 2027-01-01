from __future__ import annotations

import argparse
import atexit
import ctypes
import http.client
import json
import multiprocessing
import os
from pathlib import Path
import secrets
import socket
import sys
import threading
import time
from urllib.parse import urlsplit
import webbrowser


def show_error(message):
    if os.name == "nt":
        ctypes.windll.user32.MessageBoxW(None, message, "口语随身听制作器", 0x10)
    elif sys.stderr:
        print(message, file=sys.stderr)


def instance_is_ready(existing: dict) -> bool:
    """Probe only the local HTTP server, without proxies or SSL initialization."""
    parsed = urlsplit(existing["base"])
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        raise ValueError("已运行实例的地址不是本机 HTTP 地址。")
    port = parsed.port if parsed.port is not None else 80
    if not 1 <= port <= 65535 or not isinstance(existing["token"], str) or not existing["token"]:
        raise ValueError("已运行实例的端口或令牌无效。")
    connection = http.client.HTTPConnection(parsed.hostname, port, timeout=2)
    try:
        connection.request("GET", "/api/info", headers={"X-App-Token": existing["token"]})
        return connection.getresponse().status == 200
    finally:
        connection.close()


def main():
    from app.build_info import VERSION
    from app.paths import default_data_root, atomic_json, read_json, InstanceLock
    from app.desktop import DesktopWindow, attach_desktop_routes, instance_request, prepare_maintenance, cleanup_user_data, installer_active
    parser = argparse.ArgumentParser(description="本机英文问答录音与字幕工具")
    parser.add_argument("--no-browser", action="store_true", help="Headless compatibility/testing mode")
    parser.add_argument("--no-tray", action="store_true")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--prepare-maintenance", action="store_true")
    parser.add_argument("--install-shell-identity", action="store_true")
    parser.add_argument("--cleanup-data", action="store_true")
    parser.add_argument("--confirm-delete-user-data", action="store_true")
    parser.add_argument("--migrate-from", type=Path)
    parser.add_argument("--migration-preview", action="store_true")
    args = parser.parse_args()
    if args.install_shell_identity:
        if not getattr(sys, "frozen", False) or args.data_dir is not None:
            raise ValueError("快捷方式身份仅由已安装程序配置。")
        from app.shell_identity import set_owned_shortcut_identities
        set_owned_shortcut_identities(Path(sys.executable))
        return 0
    root = (args.data_dir or default_data_root()).absolute()
    if args.prepare_maintenance:
        return prepare_maintenance(root)
    if args.cleanup_data:
        if not args.confirm_delete_user_data:
            raise ValueError("清理个人数据需要明确确认。")
        cleanup_user_data(root)
        return 0
    if installer_active():
        raise RuntimeError("软件正在安装或卸载，请完成后再打开。")
    root.mkdir(parents=True, exist_ok=True)
    if args.self_test:
        from app.engine import selected_model
        import av, onnxruntime, soundfile, kokoro_onnx, fastapi
        from app import exporter
        model = selected_model()
        report = {"status": "passed", "edition": "full", "version": VERSION,
                  "frozen": bool(getattr(sys, "frozen", False)), "model": model["id"],
                  "cpu_provider": "CPUExecutionProvider" in onnxruntime.get_available_providers(),
                  "av": av.__version__, "onnxruntime": onnxruntime.__version__,
                  "model_hash_checked": True, "audio_imports_checked": True}
        if args.report:
            atomic_json(args.report, report)
        if sys.stdout:
            print(json.dumps(report, ensure_ascii=True))
        return 0

    lock = InstanceLock(root / "instance.lock")
    if not lock.acquire():
        if args.migrate_from:
            raise RuntimeError("请先退出新版软件，再通过命令行迁移；也可在软件内使用迁移入口。")
        for _ in range(40):
            try:
                existing = read_json(root / "instance.json")
                if instance_is_ready(existing):
                    if not args.no_browser:
                        code, result = instance_request(existing, "POST", "/api/desktop/show")
                        if code != 200 or not result.get("shown"):
                            raise RuntimeError("已有无窗口实例运行，请先退出测试实例。")
                    if sys.stdout:
                        print("ALREADY_RUNNING", flush=True)
                    return 0
            except (OSError, ValueError, KeyError, http.client.HTTPException):
                pass
            time.sleep(.25)
        raise RuntimeError("软件已在运行，但尚未准备就绪。请稍后从托盘打开。")

    if args.migrate_from:
        try:
            from app.migration import preview_migration, migrate_legacy
            report = (preview_migration if args.migration_preview else migrate_legacy)(args.migrate_from, root)
            if args.report:
                atomic_json(args.report, report)
            if sys.stdout:
                print(json.dumps(report, ensure_ascii=True))
            return 0
        finally:
            lock.release()

    sock, server, controller = None, None, None
    try:
        token = secrets.token_urlsafe(32)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", args.port))
        sock.listen(128)
        port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        url = base + "/?token=" + token
        atomic_json(root / "instance.json", {"pid": os.getpid(), "base": base, "url": url, "token": token})
        import uvicorn
        from app.server import create_app
        def stop_server(*_):
            if server:
                server.should_exit = True
        def shutdown(*_):
            if controller:
                controller.exit()
            else:
                stop_server()
        # Production entitlement is resolved by the server, never a CLI edition.
        app = create_app(root, token=token, on_shutdown=shutdown, port=port)
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False,
                                log_config=None, timeout_graceful_shutdown=5)
        server = uvicorn.Server(config)
        if not args.no_browser:
            controller = DesktopWindow(url, root,
                lambda: app.state.service.is_busy, stop_server)
        attach_desktop_routes(app, controller, stop_server)
        if args.no_browser:
            server.run(sockets=[sock])
        else:
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            deadline = time.monotonic() + 40
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(.05)
            if not server.started:
                raise RuntimeError("本机服务启动失败，请重新打开软件。")
            try:
                controller.run(tray=not args.no_tray)
            finally:
                stop_server()
                thread.join(timeout=10)
        return 0
    finally:
        if server:
            stop_server()
            if 'app' in locals():
                app.state.service.close()
        if sock:
            sock.close()
        try:
            (root / "instance.json").unlink(missing_ok=True)
        except OSError:
            pass
        lock.release()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        if any(flag in sys.argv for flag in ("--no-browser", "--self-test", "--install-shell-identity")):
            if sys.stderr:
                import traceback
                traceback.print_exc()
            raise
        show_error(str(exc))
        raise SystemExit(1)
