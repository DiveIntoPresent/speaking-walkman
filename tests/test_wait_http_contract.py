"""HTTP validation and compatibility for per-Part response waits."""
import pytest
from fastapi.testclient import TestClient

from app.server import create_app


TOKEN = "wait-contract-local-token-0123456789"
AUTH = {"X-App-Token": TOKEN}
ZERO = dict(part1=0, part2=0, part3=0, unclassified=0)


@pytest.fixture
def connection(tmp_path, monkeypatch):
    app = create_app(tmp_path, TOKEN, "trial", model_config={"id": "test"})
    monkeypatch.setattr(app.state.service, "_ensure_worker", lambda: None)
    with TestClient(app) as client:
        yield app, client


@pytest.mark.parametrize("bad", [-1, 601, 1.5, True, "20", None])
def test_bad_wait_on_create_or_update_does_not_change_saved_project(connection, bad):
    app, client = connection
    p = client.post("/api/projects", headers=AUTH, json={"text": "Q: Ready?"}).json()
    before = app.state.store.load(p["id"])
    settings = {"unanswered_pause_seconds": {**ZERO, "part2": bad}}
    response = client.post("/api/projects", headers=AUTH,
        json={"text": "Q: Ready?", "settings": settings})
    assert response.status_code in (400, 422)
    response = client.put(f'/api/projects/{p["id"]}', headers=AUTH, json={"settings": settings})
    assert response.status_code in (400, 422)
    assert app.state.store.load(p["id"]) == before
    assert app.state.service.active is None


def test_wait_defaults_and_extremes_round_trip_without_affecting_spoken_usage(connection):
    _, client = connection
    text = "Q: First?\nA:\nPart: 2\nQ: Second?\nA: An answer.\nPart:\nQ: Third?\n"
    p = client.post("/api/projects", headers=AUTH, json={"text": text, "name": "My saved title"}).json()
    assert p["settings"]["unanswered_pause_seconds"] == ZERO
    assert [item["part"] for item in p["items"]] == [None, 2, None]
    waits = dict(part1=1, part2=180, part3=60, unclassified=600)
    changed = client.put(f'/api/projects/{p["id"]}', headers=AUTH,
        json={"settings": {**p["settings"], "unanswered_pause_seconds": waits}}).json()
    assert changed["settings"]["unanswered_pause_seconds"] == waits
    assert changed["name"] == "My saved title" and changed["text"] == text
    assert changed["ready_ids"] == p["ready_ids"]
    assert changed["question_only_count"] == 2 and changed["qa_count"] == 1
    assert client.get(f'/api/projects/{p["id"]}', headers=AUTH).json()["settings"] == changed["settings"]
