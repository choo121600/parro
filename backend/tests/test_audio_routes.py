"""Actual HTTP/WS authorization; provider and SFU deliberately faked here."""

import base64

import pytest
from starlette.websockets import WebSocketDisconnect

from tests.test_api import client, create, join, login


class Provider:
    async def close(self):
        pass


class Publisher:
    def __init__(self, *args):
        self.resets = 0

    def reset(self):
        self.resets += 1

    async def close(self):
        pass


@pytest.fixture
def audio(client, monkeypatch):
    from app.main import app
    import app.rooms.runtime as runtime
    monkeypatch.setattr(runtime, "LiveKitPublisher", Publisher)
    app.state.audio.provider = Provider()
    app.state.audio.livekit_url = "ws://media.invalid"
    app.state.audio.api_key = "test-key"
    app.state.audio.api_secret = "test-secret-at-least-thirty-two-bytes"
    monkeypatch.setenv("PARRO_LIVEKIT_PUBLIC_URL", "wss://media.invalid")
    admin = login(client)
    event, rooms = create(client, admin)
    room = rooms[0]["id"]
    invite = client.post(f"/api/rooms/{room}/speaker-invites", headers=admin, json={}).json()
    speaker = client.post("/api/speaker/exchange", json={"secret": invite["secret"]}).json()
    headers = {"X-Parro-Role": "speaker", "X-CSRF-Token": speaker["csrf_token"]}
    return client, app, admin, event, rooms, invite, speaker, headers


def claim(c, room, headers):
    response = c.post(f"/api/rooms/{room}/source/claim", headers=headers, json={})
    assert response.status_code == 200, response.text
    return response.json()


def test_speaker_access_does_not_grant_control_and_listener_is_subscribe_only(audio):
    c, _, admin, event, rooms, _, _, speaker = audio
    room = rooms[0]["id"]
    state = claim(c, room, speaker)
    assert c.post(f"/api/rooms/{room}/source/claim", headers=speaker, json={}).status_code == 409
    body = {"expected_epoch": state["control_epoch"], "command_id": "start", "action": "start"}
    assert c.post(f"/api/rooms/{room}/commands", headers=speaker, json=body).status_code == 403
    assert c.post(f"/api/rooms/{rooms[1]['id']}/source/claim", headers=speaker, json={}).status_code == 403
    delegated = c.post(f"/api/rooms/{room}/control/delegate", headers=admin, json={"expected_epoch": state["control_epoch"], "speaker_session_id": state["source_owner_id"]}).json()
    body["expected_epoch"] = delegated["control_epoch"]
    assert c.post(f"/api/rooms/{room}/commands", headers=speaker, json=body).json()["running"]
    audience = join(c, event)
    audience_state = c.get(f"/api/rooms/{room}/state", headers=audience)
    assert audience_state.status_code == 200
    assert not audience_state.json()["can_control"]
    assert c.post(f"/api/rooms/{room}/commands", headers=audience, json=body).status_code == 403
    from livekit.api import TokenVerifier
    token = c.post(f"/api/rooms/{room}/media-token", headers=audience, json={}).json()
    grants = TokenVerifier("test-key", "test-secret-at-least-thirty-two-bytes").verify(token["token"])
    assert grants.video.room == f"parro-{room}"
    assert grants.video.can_subscribe and not grants.video.can_publish and not grants.video.can_publish_data
    assert c.post(f"/api/rooms/{room}/media-token", headers=speaker, json={}).status_code == 403


def test_microphone_requires_csrf_and_contiguous_pcm_frames(audio):
    c, app, _, _, rooms, _, session, speaker = audio
    room = rooms[0]["id"]
    state = claim(c, room, speaker)
    with c.websocket_connect(f"/api/rooms/{room}/audio-input") as socket:
        socket.send_json({"type": "hello", "csrf_token": "wrong", "generation": state["source_generation"], "sample_rate": 24000})
        with pytest.raises(WebSocketDisconnect):
            socket.receive_json()
    with c.websocket_connect(f"/api/rooms/{room}/audio-input") as socket:
        socket.send_json({"type": "hello", "csrf_token": session["csrf_token"], "generation": state["source_generation"], "sample_rate": 24000})
        assert socket.receive_json()["type"] == "ready"
        socket.send_json({"type": "frame", "generation": state["source_generation"], "sample_rate": 24000, "sample_count": 480, "start_sample": 0, "sequence": 7, "pcm": base64.b64encode(b"\0\0" * 480).decode()})
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_json()
        assert closed.value.code == 4400
    assert room not in app.state.audio.inputs
    assert not c.get(f"/api/rooms/{room}/state", headers=speaker).json()["source_ready"]


def test_replayed_stop_does_not_close_new_generation_connection(audio):
    c, app, admin, _, rooms, _, session, speaker = audio
    room = rooms[0]["id"]
    state = claim(c, room, speaker)
    with c.websocket_connect(f"/api/rooms/{room}/audio-input") as old:
        old.send_json({"type": "hello", "csrf_token": session["csrf_token"], "generation": state["source_generation"], "sample_rate": 24000})
        assert old.receive_json()["type"] == "ready"
        stopped = {"expected_epoch": state["control_epoch"], "command_id": "stop-A", "action": "stop"}
        current = c.post(f"/api/rooms/{room}/commands", headers=admin, json=stopped).json()
        assert current["source_generation"] > state["source_generation"]
        with pytest.raises(WebSocketDisconnect):
            old.receive_json()
    with c.websocket_connect(f"/api/rooms/{room}/audio-input") as fresh:
        fresh.send_json({"type": "hello", "csrf_token": session["csrf_token"], "generation": current["source_generation"], "sample_rate": 24000})
        assert fresh.receive_json()["type"] == "ready"
        source = app.state.audio.inputs[room]
        assert c.post(f"/api/rooms/{room}/commands", headers=admin, json=stopped).status_code == 200
        assert app.state.audio.inputs[room] is source
        assert source.active and source.publisher.resets == 0


def test_reissuing_invitation_ends_active_microphone_immediately(audio):
    c, app, admin, _, rooms, _, session, speaker = audio
    room = rooms[0]["id"]
    state = claim(c, room, speaker)
    with c.websocket_connect(f"/api/rooms/{room}/audio-input") as socket:
        socket.send_json({"type": "hello", "csrf_token": session["csrf_token"], "generation": state["source_generation"], "sample_rate": 24000})
        assert socket.receive_json()["type"] == "ready"
        assert c.post(f"/api/rooms/{room}/speaker-invites", headers=admin, json={}).status_code == 200
        with pytest.raises(WebSocketDisconnect):
            socket.receive_json()
    assert room not in app.state.audio.inputs
    assert not c.get(f"/api/rooms/{room}/state", headers=admin).json()["source_ready"]


def test_speaker_invite_picks_any_room_of_its_event_and_fences_the_previous_room(audio):
    c, _, admin, event, rooms, invite, _, speaker = audio
    first, second = rooms[0]["id"], rooms[1]["id"]
    # The invitation covers the event: the speaker sees every room of it.
    listed = c.get(f"/api/events/{event['id']}/sessions", headers=speaker).json()
    assert {room["id"] for room in listed} == {room["id"] for room in rooms}
    state = claim(c, first, speaker)
    old_csrf = speaker["X-CSRF-Token"]

    moved = c.post("/api/speaker/room", headers=speaker, json={"room_id": second})
    assert moved.status_code == 200, moved.text
    assert moved.json()["room_id"] == second
    speaker = {"X-Parro-Role": "speaker", "X-CSRF-Token": moved.json()["csrf_token"]}
    assert speaker["X-CSRF-Token"] != old_csrf
    # The new session is scoped to the chosen room only.
    assert c.get(f"/api/rooms/{second}", headers=speaker).status_code == 200
    assert c.get(f"/api/rooms/{first}", headers=speaker).status_code == 403
    # The previous room's source lease belonged to the revoked session: fenced.
    after = c.get(f"/api/rooms/{first}/state", headers=admin).json()
    assert after["source_owner_id"] is None
    assert after["source_generation"] > state["source_generation"]
    claim(c, second, speaker)

    # Revoking the invitation still fences the moved session.
    assert c.post(f"/api/speaker-invites/{invite['id']}/revoke", headers=admin, json={}).status_code == 200
    assert c.get(f"/api/rooms/{second}", headers=speaker).status_code == 401
    assert c.post("/api/speaker/room", headers=speaker, json={"room_id": first}).status_code == 401


def test_speaker_cannot_move_to_another_event_or_without_csrf(audio):
    c, _, admin, _, rooms, _, _, speaker = audio
    _, other_rooms = create(c, admin, ("Elsewhere",))
    assert c.post("/api/speaker/room", headers=speaker, json={"room_id": other_rooms[0]["id"]}).status_code == 404
    assert c.post("/api/speaker/room", headers=speaker, json={"room_id": "missing"}).status_code == 404
    no_csrf = {"X-Parro-Role": "speaker"}
    assert c.post("/api/speaker/room", headers=no_csrf, json={"room_id": rooms[1]["id"]}).status_code == 403
    assert c.post("/api/speaker/room", headers=admin, json={"room_id": rooms[1]["id"]}).status_code == 403
    # A failed move leaves the current session intact.
    assert c.get(f"/api/rooms/{rooms[0]['id']}", headers=speaker).status_code == 200
