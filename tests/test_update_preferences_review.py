"""Corrupt optional update settings must never prevent local startup."""
import json
import time
import pytest
from app.updates import UpdateManager, https_url


@pytest.mark.parametrize("stamp", [None, "yesterday", True, [], {}, -1, float("nan"), float("inf"), 10**1000, time.time()+86400])
def test_invalid_saved_timestamp_is_reset_without_crashing(tmp_path, stamp):
    (tmp_path/"update-preferences.json").write_text(json.dumps({"automatic": "false", "last_attempt_epoch": stamp}), "utf-8")
    manager=UpdateManager(tmp_path, {}, "1.0.0", lambda _: pytest.fail("unconfigured update must not fetch"))
    assert manager.status()["automatic"] is True
    assert manager.saved["last_attempt_epoch"] == 0
    manager.startup()
    assert manager.thread is None


@pytest.mark.parametrize("url", ["https://[bad", "https://host.test:bad", "https://host.test:999999", "https://user:pw@host.test", "https://host.test/a b", "http://host.test", None])
def test_invalid_urls_are_false_instead_of_startup_errors(url):
    assert https_url(url) is False


def test_saved_real_timestamp_honors_24_hour_startup_interval(tmp_path):
    config={"manifest_url":"https://example.test/release.json", "download_page":"https://example.test/", "trusted_keys":{"test":"public"}}
    (tmp_path/"update-preferences.json").write_text(json.dumps({"automatic": True,"last_attempt_epoch":time.time()}),"utf-8")
    manager=UpdateManager(tmp_path,config,"1.0.0",lambda _:pytest.fail("less than 24 hours"))
    manager.startup()
    assert manager.thread is None
    for invalid in (None, "false", 0, 1):
        with pytest.raises(ValueError): manager.set_automatic(invalid)
