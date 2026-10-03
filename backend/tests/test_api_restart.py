import asyncio

import pytest
from argon2 import PasswordHasher
from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_event_questions_and_revocations_survive_restart(monkeypatch, tmp_path):
    monkeypatch.setenv("PARRO_DB_PATH", str(tmp_path / "event.sqlite3"))
    monkeypatch.setenv("PARRO_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("PARRO_ADMIN_PASSWORD_HASH", PasswordHasher().hash("restart-test-password"))
    monkeypatch.setenv("PARRO_PUBLIC_URL", "http://testserver")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    from app.main import app

    with TestClient(app, headers={"Origin": "http://testserver"}) as client:
        session = client.post("/api/admin/login", json={"username": "operator", "password": "restart-test-password"}).json()
        admin = {"X-Parro-Role": "admin", "X-CSRF-Token": session["csrf_token"]}
        event = client.post("/api/events", headers=admin, json={"name": "Persistent meetup", "rooms": [{"title": "Stable room"}]}).json()
        room_id = event["rooms"][0]["id"]
        invitation = client.post(f"/api/rooms/{room_id}/speaker-invites", headers=admin, json={}).json()
        speaker_session = client.post("/api/speaker/exchange", json={"secret": invitation["secret"]}).json()
        assert speaker_session["authenticated"]
        joined = client.post(f"/api/events/{event['id']}/join", json={"join_token": event["join_token"], "chosen_language": "ko"}).json()
        audience = {"X-Parro-Role": "audience", "X-CSRF-Token": joined["csrf_token"]}
        body = {"nickname": "Participant", "text": "Survives restart", "client_request_id": "stable-request"}
        question = client.post(f"/api/rooms/{room_id}/questions", headers=audience, json=body).json()
        assert client.post(f"/api/speaker-invites/{invitation['id']}/revoke", headers=admin, json={}).status_code == 200
        cookies = dict(client.cookies)

    with TestClient(app, headers={"Origin": "http://testserver"}, cookies=cookies) as restarted:
        assert restarted.get("/api/me?role=admin").json()["authenticated"]
        assert restarted.get(f"/api/events/{event['id']}", headers=admin).json()["join_token"] == event["join_token"]
        assert restarted.get(f"/api/events/{event['id']}/sessions", headers=admin).json()[0]["id"] == room_id
        assert restarted.get(f"/api/rooms/{room_id}/questions", headers=admin).json()[0]["id"] == question["id"]
        assert restarted.post(f"/api/rooms/{room_id}/questions", headers=audience, json=body).json()["id"] == question["id"]
        assert not restarted.get("/api/me?role=speaker").json()["authenticated"]
        assert restarted.post("/api/speaker/exchange", json={"secret": invitation["secret"]}).status_code == 410


def shutdown_app(monkeypatch, timed_close, text_close, calls):
    import app.main as main
    import app.translation.providers.openai_text as text
    import app.translation.providers.openai_timed as timed

    monkeypatch.setenv("PARRO_DB_PATH", ":memory:")
    monkeypatch.setenv("OPENAI_API_KEY", "offline-lifecycle-only")

    class TextTranslator:
        def __init__(self, *args, **kwargs):
            pass

        async def translate_to(self, *args):
            raise AssertionError("No question or external translation belongs to this lifecycle test")

        async def close(self):
            calls.append("text")
            await text_close()

    class TimedInterpreter:
        def __init__(self, *args, **kwargs):
            pass

        async def close(self):
            calls.append("timed")
            await timed_close()

    monkeypatch.setattr(text, "OpenAITextTranslator", TextTranslator)
    monkeypatch.setattr(timed, "OpenAITimedInterpreter", TimedInterpreter)
    original_connect = main.connect
    original_qna_close = main.QnAService.close

    async def connect(path):
        assert path == ":memory:"
        conn = await original_connect(path)
        original_close = conn.close

        async def close():
            calls.append("SQLite")
            await original_close()

        conn.close = close
        return conn

    async def qna_close(self):
        calls.append("qna")
        await original_qna_close(self)

    monkeypatch.setattr(main, "connect", connect)
    monkeypatch.setattr(main.QnAService, "close", qna_close)
    return FastAPI(lifespan=main.lifespan)


@pytest.mark.asyncio
@pytest.mark.parametrize("body_fails", [False, True])
async def test_production_lifespan_preserves_failures_after_all_owners_close(monkeypatch, body_fails):
    calls = []
    timed_failure = ValueError("timed cleanup failure")
    text_failure = OSError("text cleanup failure")
    original = RuntimeError("body failure")

    async def timed_close():
        raise timed_failure

    async def text_close():
        raise text_failure

    app = shutdown_app(monkeypatch, timed_close, text_close, calls)
    with pytest.raises(RuntimeError if body_fails else ExceptionGroup) as caught:
        async with app.router.lifespan_context(app):
            conn = app.state.db
            if body_fails:
                raise original
    failures = caught.value.__cause__ if body_fails else caught.value
    if body_fails:
        assert caught.value is original
    assert isinstance(failures, ExceptionGroup)
    assert failures.exceptions == (timed_failure, text_failure)
    assert calls == ["timed", "qna", "text", "SQLite"]
    assert app.state.qna._worker is None
    with pytest.raises(ValueError):
        await conn.execute("SELECT 1")


@pytest.mark.asyncio
async def test_repeated_production_shutdown_cancellation_awaits_every_owner(monkeypatch):
    calls = []
    ready, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def timed_close():
        closing.set()
        await release.wait()

    async def text_close():
        return None

    app = shutdown_app(monkeypatch, timed_close, text_close, calls)

    async def owner():
        async with app.router.lifespan_context(app):
            ready.set()
            await asyncio.Future()

    task = asyncio.create_task(owner())
    try:
        await asyncio.wait_for(ready.wait(), timeout=2)
        conn = app.state.db
        task.cancel()
        await asyncio.wait_for(closing.wait(), timeout=2)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
        assert calls == ["timed", "qna", "text", "SQLite"]
        assert app.state.qna._worker is None
        with pytest.raises(ValueError):
            await conn.execute("SELECT 1")
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
