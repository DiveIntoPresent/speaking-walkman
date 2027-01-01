"""Duplicate launch must stay loopback-only and work in windowed frozen builds."""
from types import SimpleNamespace
import http.client
import ssl
import sys
import os
from pathlib import Path
import subprocess

import pytest

import launcher


def test_installer_shortcut_identity_runs_without_user_data_or_model(tmp_path, monkeypatch):
    from app import paths, shell_identity, desktop
    calls = []
    monkeypatch.setattr(sys, "argv", ["app", "--install-shell-identity"])
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(paths, "default_data_root", lambda: tmp_path / "do-not-create")
    monkeypatch.setattr(shell_identity, "set_owned_shortcut_identities", calls.append)
    monkeypatch.setattr(desktop, "installer_active", lambda: pytest.fail("must run during installer mutex"))
    assert launcher.main() == 0
    assert calls == [__import__("pathlib").Path(sys.executable)]
    assert not (tmp_path / "do-not-create").exists()


def test_source_launcher_cannot_rewrite_installed_shortcuts(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["app", "--install-shell-identity"])
    monkeypatch.delattr(sys, "frozen", raising=False)
    with pytest.raises(ValueError, match="已安装程序"):
        launcher.main()


def test_install_shell_identity_failure_exits_without_modal_or_data_creation(tmp_path):
    result = subprocess.run([sys.executable, str(Path(launcher.__file__).resolve()),
                             "--install-shell-identity"],
                            env={**os.environ, "LOCALAPPDATA": str(tmp_path),
                                 "PYTHONIOENCODING": "utf-8"},
                            capture_output=True, encoding="utf-8", timeout=10)
    assert result.returncode == 1
    assert "快捷方式身份仅由已安装程序配置" in result.stderr
    assert not (tmp_path / "SpeakingAudioMaker").exists()


@pytest.fixture
def fake_http(monkeypatch):
    class Connection:
        def __init__(self, host, port, *, timeout):
            self.host, self.port, self.timeout = host, port, timeout
            self.calls, self.closed = [], False
        def request(self, method, path, *, headers):
            self.calls.append((method, path, headers))
        def getresponse(self):
            return SimpleNamespace(status=200)
        def close(self):
            self.closed = True
    connections = []
    def create(host, port, *, timeout):
        connection = Connection(host, port, timeout=timeout)
        connections.append(connection)
        return connection
    monkeypatch.setattr(launcher.http.client, "HTTPConnection", create)
    return connections


@pytest.mark.parametrize("base,host,port", [("http://127.0.0.1:51830", "127.0.0.1", 51830),
                                           ("http://localhost:8080/", "localhost", 8080),
                                           ("http://localhost", "localhost", 80)])
def test_instance_probe_uses_direct_http_and_closes_connection(fake_http, base, host, port):
    assert launcher.instance_is_ready({"base": base, "token": "local-secret"})
    connection = fake_http[0]
    assert (connection.host, connection.port, connection.timeout) == (host, port, 2)
    assert connection.calls == [("GET", "/api/info", {"X-App-Token": "local-secret"})]
    assert connection.closed


def test_instance_probe_never_initializes_ssl_or_uses_environment_proxy(monkeypatch, fake_http):
    def unexpected_ssl(*args, **kwargs):
        raise FileNotFoundError("frozen runtime CA data is unavailable")
    monkeypatch.setattr(ssl, "_create_default_https_context", unexpected_ssl)
    monkeypatch.setenv("HTTP_PROXY", "http://unreachable.invalid:9999")
    monkeypatch.setenv("HTTPS_PROXY", "http://unreachable.invalid:9999")
    monkeypatch.setenv("NO_PROXY", "")
    assert launcher.instance_is_ready({"base": "http://127.0.0.1:1234", "token": "local"})
    assert fake_http[0].host == "127.0.0.1"


@pytest.mark.parametrize("base", ["https://127.0.0.1:1234", "http://example.com", "http://127.0.0.1.evil.example",
                                  "http://user@localhost:1234", "http://localhost:0", "http://localhost:65536",
                                  "http://localhost:bad", "http://localhost:1234/path", "http://localhost:1234?q=x",
                                  "http://localhost:1234#fragment"])
def test_instance_probe_rejects_nonlocal_or_malformed_addresses(fake_http, base):
    with pytest.raises(ValueError):
        launcher.instance_is_ready({"base": base, "token": "local"})
    assert fake_http == []


def test_instance_probe_handles_not_ready_and_always_closes(monkeypatch, fake_http):
    assert launcher.instance_is_ready({"base": "http://localhost:1234", "token": "local"})
    connection = fake_http[0]
    connection.closed = False
    monkeypatch.setattr(launcher.http.client, "HTTPConnection", lambda *args, **kwargs: connection)
    connection.getresponse = lambda: SimpleNamespace(status=503)
    assert not launcher.instance_is_ready({"base": "http://localhost:1234", "token": "local"})
    assert connection.closed
    connection.closed = False
    def malformed():
        raise http.client.BadStatusLine("broken HTTP")
    connection.getresponse = malformed
    with pytest.raises(http.client.BadStatusLine):
        launcher.instance_is_ready({"base": "http://localhost:1234", "token": "local"})
    assert connection.closed
