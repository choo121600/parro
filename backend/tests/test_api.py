"""Phase 3 backend API surface (key-independent) via FastAPI TestClient.

Exercises the runnable service: event/session lifecycle, join, text Q&A gate
(post/thread/hide/rate-limit 429), and the caption WS accept. No live provider
required.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("PARRO_DB_PATH", ":memory:")
    from app.main import app

    with TestClient(app) as c:  # `with` triggers lifespan (db/hub/qna wired)
        yield c


def test_event_session_join_qna_flow(client):
    ev = client.post("/events", json={"name": "Apache Community Meetup"}).json()
    assert ev["id"] and ev["join_token"]

    s = client.post(f"/events/{ev['id']}/sessions", json={"title": "Keynote"}).json()
    client.post(f"/events/{ev['id']}/sessions", json={"title": "Deep Dive"})
    sessions = client.get(f"/events/{ev['id']}/sessions").json()
    assert len(sessions) == 2                                # event > multiple sessions

    p = client.post(f"/events/{ev['id']}/join", json={"chosen_language": "ko"}).json()

    r = client.post(f"/sessions/{s['id']}/questions", json={"participant_id": p["id"], "text": "how does retry work"})
    assert r.status_code == 200
    thread = client.get(f"/sessions/{s['id']}/questions").json()
    assert len(thread) == 1
    qid = thread[0]["id"]

    client.post(f"/questions/{qid}/hide")
    assert client.get(f"/sessions/{s['id']}/questions").json() == []   # hidden removed


def test_text_qna_rate_limit_returns_429(client):
    ev = client.post("/events", json={"name": "M"}).json()
    s = client.post(f"/events/{ev['id']}/sessions", json={"title": "T"}).json()
    codes = [
        client.post(f"/sessions/{s['id']}/questions", json={"participant_id": "p1", "text": f"q{i}"}).status_code
        for i in range(6)
    ]
    assert codes.count(200) == 5 and codes[-1] == 429     # default budget 5/window


def test_caption_ws_accepts_valid_direction(client):
    ev = client.post("/events", json={"name": "M"}).json()
    s = client.post(f"/events/{ev['id']}/sessions", json={"title": "T"}).json()
    with client.websocket_connect(f"/sessions/{s['id']}/captions/en-ko") as ws:
        assert ws is not None                               # accepted + subscribed
