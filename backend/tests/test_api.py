"""Observable role, CSRF, persistence and question API contracts."""

from __future__ import annotations

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("PARRO_DB_PATH", ":memory:")
    monkeypatch.setenv("PARRO_ADMIN_USERNAME", "test-admin")
    monkeypatch.setenv("PARRO_ADMIN_PASSWORD_HASH", PasswordHasher().hash("test-only-password"))
    monkeypatch.setenv("PARRO_PUBLIC_URL", "http://testserver")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    from app.main import app

    with TestClient(app, headers={"Origin": "http://testserver"}) as c:
        yield c


def login(client):
    response = client.post("/api/admin/login", json={"username": "test-admin", "password": "test-only-password"})
    assert response.status_code == 200, response.text
    headers = {"X-Parro-Role": "admin", "X-CSRF-Token": response.json()["csrf_token"]}
    return headers


def create(client, headers, titles=("Talk 1", "Talk 2", "Workshop")):
    response = client.post("/api/events", headers=headers, json={"name": "airflow asia meetup", "rooms": [{"title": title} for title in titles]})
    assert response.status_code == 200, response.text
    event = response.json()
    rooms = client.get(f"/api/events/{event['id']}/sessions", headers=headers).json()
    return event, rooms


def join(client, event):
    response = client.post(f"/api/events/{event['id']}/join", json={"join_token": event["join_token"], "chosen_language": "ko"})
    assert response.status_code == 200, response.text
    return {"X-Parro-Role": "audience", "X-CSRF-Token": response.json()["csrf_token"]}


def question(client, room, audience, request_id="request-1", text="다음 발표는 언제인가요?"):
    return client.post(f"/api/rooms/{room['id']}/questions", headers=audience, json={"nickname": "참가자", "text": text, "client_request_id": request_id})


def test_admin_restores_configurable_rooms(client):
    admin = login(client)
    event, rooms = create(client, admin, ("Main stage", "Lab"))
    assert [room["title"] for room in rooms] == ["Lab", "Main stage"]
    assert client.get("/api/events", headers=admin).json()[0]["id"] == event["id"]
    assert client.get(f"/api/events/{event['id']}", headers=admin).json()["name"] == "airflow asia meetup"
    public = client.get(f"/api/join/{event['join_token']}").json()
    assert {room["id"] for room in public["rooms"]} == {room["id"] for room in rooms}
    assert "secret" not in str(public)
    response = client.get("/api/me?role=admin")
    assert response.json()["authenticated"] is True
    assert "no-store" in response.headers["cache-control"]


def test_admin_mutations_require_cookie_role_origin_and_csrf(client):
    payload = {"name": "Denied", "rooms": [{"title": "Room"}]}
    assert client.post("/api/events", json=payload).status_code == 403
    assert client.post("/api/events", headers={"X-Parro-Role": "admin"}, json=payload).status_code == 401
    admin = login(client)
    assert client.post("/api/events", headers={"X-Parro-Role": "admin"}, json=payload).status_code == 403
    assert client.post("/api/events", headers={**admin, "Origin": "https://attacker.example"}, json=payload).status_code == 403
    assert client.post("/api/events", headers={**admin, "X-CSRF-Token": "wrong"}, json=payload).status_code == 403
    assert client.post("/events", json=payload).status_code == 404


def test_login_cookie_logout_and_missing_bootstrap(client, monkeypatch):
    bad = client.post("/api/admin/login", json={"username": "test-admin", "password": "incorrect"})
    assert bad.status_code == 401
    admin = login(client)
    assert client.cookies.get("parro_admin_session")
    assert client.post("/api/admin/logout", headers=admin, json={}).status_code == 200
    assert not client.get("/api/me?role=admin").json()["authenticated"]
    monkeypatch.delenv("PARRO_ADMIN_PASSWORD_HASH")
    assert client.get("/api/me?role=admin").json()["setup_required"]
    assert client.post("/api/admin/login", json={"username": "test-admin", "password": "test-only-password"}).status_code == 503


def test_question_submission_idempotency_isolation_and_hide(client):
    admin = login(client)
    event, rooms = create(client, admin)
    audience = join(client, event)
    response = question(client, rooms[0], audience)
    assert response.status_code == 200, response.text
    q = response.json()
    assert q["nickname"] == "참가자"
    assert q["source_text"] == "다음 발표는 언제인가요?"
    assert q["translation_status"] == "unavailable"
    assert q["translated_text"] is None
    assert question(client, rooms[0], audience).json()["id"] == q["id"]
    assert question(client, rooms[0], audience, text="다른 내용").status_code in (409, 422)
    assert client.get(f"/api/rooms/{rooms[0]['id']}/questions", headers=admin).json()[0]["id"] == q["id"]
    assert client.get(f"/api/rooms/{rooms[1]['id']}/questions", headers=admin).json() == []
    assert client.post(f"/api/rooms/{rooms[1]['id']}/questions/{q['id']}/hide", headers=admin, json={}).status_code == 404
    assert client.post(f"/api/rooms/{rooms[0]['id']}/questions/{q['id']}/hide", headers=audience, json={}).status_code == 403
    assert client.post(f"/api/rooms/{rooms[0]['id']}/questions/{q['id']}/hide", headers=admin, json={}).status_code == 200
    assert client.get(f"/api/rooms/{rooms[0]['id']}/questions", headers=admin).json() == []


def test_role_spoofing_and_wrong_event_rejected(client):
    admin = login(client)
    event, rooms = create(client, admin)
    another, other_rooms = create(client, admin, ("Other",))
    assert client.post(f"/api/events/{event['id']}/join", json={"join_token": event["join_token"], "chosen_language": "ko", "role": "admin"}).status_code == 422
    assert client.post(f"/api/events/{another['id']}/join", json={"join_token": event["join_token"], "chosen_language": "ko"}).status_code == 404
    audience = join(client, event)
    assert question(client, other_rooms[0], audience).status_code == 403
    assert question(client, rooms[0], audience).status_code == 200
    assert client.get("/api/events", headers=audience).status_code == 403


def test_speaker_invite_is_not_admin_and_revokes_existing_session(client):
    admin = login(client)
    event, rooms = create(client, admin)
    issued = client.post(f"/api/rooms/{rooms[0]['id']}/speaker-invites", headers=admin, json={}).json()
    assert issued["secret"]
    listed = client.get(f"/api/rooms/{rooms[0]['id']}/speaker-invites", headers=admin).json()
    assert "secret" not in str(listed) and "hash" not in str(listed)
    exchange = client.post("/api/speaker/exchange", json={"secret": issued["secret"]})
    assert exchange.status_code == 200, exchange.text
    speaker = {"X-Parro-Role": "speaker", "X-CSRF-Token": exchange.json()["csrf_token"]}
    assert client.get(f"/api/rooms/{rooms[0]['id']}", headers=speaker).status_code == 200
    assert client.get(f"/api/rooms/{rooms[1]['id']}/questions", headers=speaker).status_code == 403
    assert client.get("/api/events", headers=speaker).status_code == 403
    assert client.post(f"/api/speaker-invites/{issued['id']}/revoke", headers=admin, json={}).status_code == 200
    assert client.get(f"/api/rooms/{rooms[0]['id']}/questions", headers=speaker).status_code == 401
    assert not client.get("/api/me?role=speaker").json()["authenticated"]
    assert client.post("/api/speaker/exchange", json={"secret": issued["secret"]}).status_code == 410


def test_question_rate_limit_and_retry_after(client):
    admin = login(client)
    event, rooms = create(client, admin)
    audience = join(client, event)
    responses = [question(client, rooms[0], audience, f"q-{i}") for i in range(6)]
    assert [r.status_code for r in responses] == [200, 200, 200, 200, 200, 429]
    assert responses[-1].headers["retry-after"] == "30"


def test_reissuing_room_invitation_revokes_old_cookie_and_secret(client):
    admin = login(client)
    _, rooms = create(client, admin)
    path = f"/api/rooms/{rooms[0]['id']}/speaker-invites"
    first = client.post(path, headers=admin, json={}).json()
    assert client.post("/api/speaker/exchange", json={"secret": first["secret"]}).status_code == 200
    second = client.post(path, headers=admin, json={}).json()
    assert first["id"] != second["id"]
    assert not client.get("/api/me?role=speaker").json()["authenticated"]
    assert client.post("/api/speaker/exchange", json={"secret": first["secret"]}).status_code == 410
    assert client.post("/api/speaker/exchange", json={"secret": second["secret"]}).status_code == 200


def test_invalid_rooms_do_not_create_partial_event(client):
    admin = login(client)
    response = client.post("/api/events", headers=admin, json={"name": "Invalid", "rooms": [{"title": "Same"}, {"title": "Same"}]})
    assert response.status_code == 422
    assert client.get("/api/events", headers=admin).json() == []


def test_admin_saves_event_glossary_for_live_captions(client):
    admin = login(client)
    event, rooms = create(client, admin)
    url = f"/api/events/{event['id']}/glossary"
    assert client.get(url, headers=admin).json() == {"entries": []}
    entries = [{"term": " Airflow ", "translation": ""}, {"term": "DAG", "translation": "대그"}]
    saved = client.post(url, headers=admin, json={"entries": entries})
    assert saved.status_code == 200, saved.text
    expected = [{"term": "Airflow", "translation": ""}, {"term": "DAG", "translation": "대그"}]
    assert saved.json()["entries"] == expected
    assert client.get(url, headers=admin).json()["entries"] == expected

    from app.events import repo

    # The runtime reads the room's event glossary through the same repository.
    assert client.portal.call(repo.get_room_glossary, client.app.state.db, rooms[0]["id"]) == expected

    duplicate = client.post(url, headers=admin, json={"entries": [{"term": "dag"}, {"term": "DAG"}]})
    assert duplicate.status_code == 422 and duplicate.json()["detail"]["code"] == "duplicate_glossary_term"
    assert client.post(url, headers=admin, json={"entries": [{"term": "   "}]}).status_code == 422
    assert client.post(url, headers=admin, json={"entries": [{"term": "x" * 101}]}).status_code == 422
    assert client.post(url, headers={**admin, "X-CSRF-Token": "wrong"}, json={"entries": []}).status_code == 403
    audience = join(client, event)
    assert client.get(url, headers=audience).status_code == 403
    assert client.post("/api/events/missing/glossary", headers=admin, json={"entries": []}).status_code == 404
    assert client.post(url, headers=admin, json={"entries": []}).json() == {"entries": []}


def test_admin_turns_off_audience_audio_and_questions(client):
    admin = login(client)
    event, rooms = create(client, admin)
    url = f"/api/events/{event['id']}/settings"
    both_on = {"audio_enabled": True, "questions_enabled": True}
    assert client.get(url, headers=admin).json() == both_on
    assert client.get(f"/api/join/{event['join_token']}").json()["settings"] == both_on
    audience = join(client, event)
    assert question(client, rooms[0], audience).status_code == 200

    off = {"audio_enabled": False, "questions_enabled": False}
    assert client.post(url, headers={**admin, "X-CSRF-Token": "wrong"}, json=off).status_code == 403
    assert client.post(url, headers=audience, json=off).status_code == 403
    saved = client.post(url, headers=admin, json=off)
    assert saved.status_code == 200, saved.text
    assert saved.json() == off
    assert client.get(url, headers=admin).json() == off
    assert client.get(f"/api/join/{event['join_token']}").json()["settings"] == off
    assert client.get(f"/api/rooms/{rooms[0]['id']}", headers=admin).json()["settings"] == off  # Speaker page.

    # The audience page follows the room state; the server enforces both switches.
    state = client.get(f"/api/rooms/{rooms[0]['id']}/state", headers=audience).json()
    assert state["audio_enabled"] is False and state["questions_enabled"] is False
    rejected = question(client, rooms[0], audience, "request-2", "또 다른 질문")
    assert rejected.status_code == 403 and rejected.json()["detail"]["code"] == "questions_disabled"
    token = client.post(f"/api/rooms/{rooms[0]['id']}/media-token", headers=audience, json={})
    assert token.status_code == 403 and token.json()["detail"]["code"] == "audio_disabled"

    # Settings belong to one event only.
    other, other_rooms = create(client, admin, ("Other",))
    assert client.get(f"/api/events/{other['id']}/settings", headers=admin).json() == both_on
    assert client.post("/api/events/missing/settings", headers=admin, json=off).status_code == 404
    assert client.post(url, headers=admin, json={"audio_enabled": True}).status_code == 422

    client.post(url, headers=admin, json={"audio_enabled": False, "questions_enabled": True})
    assert question(client, rooms[0], audience, "request-3", "다시 받나요?").status_code == 200
