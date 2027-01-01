from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from app.licensing import b64encode, signature_message
from app.updates import UpdateManager


def setup(tmp_path, version="1.1.0", channel="stable"):
    key = Ed25519PrivateKey.generate()
    config = {"manifest_url": "https://example.test/release.json", "download_page": "https://example.test/tool/",
              "channel": channel, "trusted_keys": {"key": b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))}}
    payload = {"schema": 1, "purpose": "release", "product": "speaking-audio-maker", "major": 1,
               "version": version, "channel": channel, "published_at": "2026-10-24T00:00:00Z", "notes": "更新说明",
               "installer": {"url": "https://example.test/setup.exe", "size": 1024, "sha256": "a"*64}}
    def sign():
        return {"key_id": "key", "payload": dict(payload), "signature": b64encode(key.sign(signature_message(payload)))}
    return UpdateManager(tmp_path, config, "1.0.0", lambda _: sign()), payload, sign


def test_release_requires_signature_stable_channel_major_and_hash(tmp_path):
    manager, payload, sign = setup(tmp_path)
    assert manager.check()["available"]["version"] == "1.1.0"
    for key, value in (("major", 2), ("purpose", "other"), ("version", "1.2.0rc1"), ("channel", "rc")):
        original = payload[key]
        payload[key] = value
        assert manager.check()["state"] == "error"
        payload[key] = original
    payload["installer"]["sha256"] = "bad"
    assert manager.check()["state"] == "error"


def test_tamper_network_failure_and_disable_never_break_use(tmp_path):
    manager, payload, sign = setup(tmp_path)
    signed = sign(); signed["payload"]["notes"] = "tamper"
    manager.fetcher = lambda _: signed
    assert manager.check()["state"] == "error"
    manager.set_automatic(False)
    manager.startup()
    assert manager.thread is None
    manager.set_automatic(True)
    manager.startup()  # manual check counts towards max 24-hour startup frequency
    assert manager.thread is None
    second = UpdateManager(tmp_path, manager.config, manager.version)
    assert second.status()["automatic"] is True
    assert second.status()["last_attempt"]


def test_without_real_configuration_no_network_request(tmp_path):
    def forbidden(_):
        raise AssertionError("must not fetch")
    manager = UpdateManager(tmp_path, {}, "1.0.0", forbidden)
    manager.startup()
    assert manager.check()["state"] == "unavailable"
    assert manager.thread is None
