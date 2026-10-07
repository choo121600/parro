"""Durable room control, source ownership, and restart fencing tests."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app import db
from app.auth import SessionService
from app.events import repo
from app.rooms import service as room_service_module
from app.rooms.service import RoomConflictError, RoomService


_ADMIN_USERNAME = "room-control-test-admin"
_ADMIN_PASSWORD_HASH = "unit-test-password-hash"


@pytest.fixture
async def room_context(monkeypatch):
    monkeypatch.setenv("PARRO_ADMIN_USERNAME", _ADMIN_USERNAME)
    monkeypatch.setenv("PARRO_ADMIN_PASSWORD_HASH", _ADMIN_PASSWORD_HASH)
    conn = await db.connect(":memory:")
    lock = asyncio.Lock()
    service = RoomService(conn, lock)
    sessions = SessionService(conn)

    event = await repo.create_event(conn, "Control test", "en", "ko")
    room = await repo.create_session(conn, event["id"], "Talk")
    now = datetime.now(UTC)
    admin_id = uuid.uuid4().hex
    fingerprint = hashlib.sha256(
        f"{_ADMIN_USERNAME}\0{_ADMIN_PASSWORD_HASH}".encode("utf-8")
    ).hexdigest()
    await conn.execute(
        "INSERT INTO access_sessions "
        "(id, token_hash, role, csrf_token, admin_fingerprint, created_at, expires_at) "
        "VALUES (?, ?, 'admin', ?, ?, ?, ?)",
        (
            admin_id,
            hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
            uuid.uuid4().hex,
            fingerprint,
            now.isoformat(),
            (now + timedelta(hours=1)).isoformat(),
        ),
    )
    await conn.commit()
    invitation = await sessions.create_invite(room["id"])
    speaker_one = await sessions.exchange_invite(invitation["secret"])
    speaker_two = await sessions.exchange_invite(invitation["secret"])
    await conn.commit()

    yield {
        "conn": conn,
        "service": service,
        "sessions": sessions,
        "room_id": room["id"],
        "admin_id": admin_id,
        "invitation": invitation,
        "speaker_one": speaker_one["id"],
        "speaker_two": speaker_two["id"],
    }
    await conn.close()


def _past_timestamp() -> str:
    return (datetime.now(UTC) - timedelta(seconds=1)).isoformat(timespec="microseconds")


def _future_timestamp(seconds: int = 3) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(timespec="microseconds")


@pytest.mark.asyncio
async def test_concurrent_source_claims_are_single_owner_and_duplicate_tab_is_denied(room_context):
    service = room_context["service"]
    room_id = room_context["room_id"]
    speakers = [room_context["speaker_one"], room_context["speaker_two"]]

    results = await asyncio.gather(
        *(service.claim_source(room_id, speaker) for speaker in speakers),
        return_exceptions=True,
    )

    successes = [result for result in results if isinstance(result, dict)]
    failures = [result for result in results if isinstance(result, BaseException)]
    assert len(successes) == 1
    assert len(failures) == 1 and isinstance(failures[0], RoomConflictError)
    owner = successes[0]["source_owner_id"]
    assert owner in speakers
    assert successes[0]["source_generation"] == 1
    assert set(successes[0]) == {
        "room_id",
        "control_epoch",
        "control_holder",
        "holder_id",
        "source_owner_id",
        "source_generation",
        "running",
        "source_ready",
        "control_lease_expires_at",
        "source_lease_expires_at",
    }
    with pytest.raises(RoomConflictError):
        await service.claim_source(room_id, owner)


@pytest.mark.asyncio
async def test_stale_commands_and_changed_command_id_replay_are_rejected(room_context):
    service = room_context["service"]
    room_id = room_context["room_id"]
    admin_id = room_context["admin_id"]
    speaker_id = room_context["speaker_one"]
    await service.claim_source(room_id, speaker_id)
    delegated = await service.delegate(room_id, admin_id, 0, speaker_id)
    epoch = delegated["control_epoch"]

    with pytest.raises(RoomConflictError, match="epoch is stale"):
        await service.command(room_id, speaker_id, epoch - 1, "stale-command", "start")

    started = await service.command(room_id, speaker_id, epoch, "command-1", "start")
    assert started["running"] is True
    generation = started["source_generation"]
    duplicate = await service.command(room_id, speaker_id, epoch, "command-1", "start")
    assert duplicate == started
    assert duplicate["source_generation"] == generation
    with pytest.raises(RoomConflictError, match="already used"):
        await service.command(room_id, speaker_id, epoch, "command-1", "stop")
    with pytest.raises(RoomConflictError, match="epoch is stale"):
        await service.command(room_id, speaker_id, epoch + 1, "command-1", "start")


@pytest.mark.asyncio
async def test_delayed_command_replay_cannot_undo_later_command(room_context):
    service = room_context["service"]
    room_id = room_context["room_id"]
    admin_id = room_context["admin_id"]
    speaker_id = room_context["speaker_one"]
    await service.claim_source(room_id, speaker_id)

    started = await service.command(room_id, admin_id, 0, "start-A", "start")
    stopped = await service.command(room_id, admin_id, 0, "stop-B", "stop")
    replayed_start = await service.command(room_id, admin_id, 0, "start-A", "start")
    assert started["running"] is True
    assert stopped["running"] is False
    assert replayed_start == stopped
    with pytest.raises(RoomConflictError, match="already used"):
        await service.command(room_id, admin_id, 0, "start-A", "stop")


@pytest.mark.asyncio
async def test_command_history_capacity_requires_epoch_change(room_context, monkeypatch):
    service = room_context["service"]
    room_id = room_context["room_id"]
    admin_id = room_context["admin_id"]
    speaker_id = room_context["speaker_one"]
    await service.claim_source(room_id, speaker_id)
    monkeypatch.setattr(room_service_module, "_MAX_COMMANDS_PER_EPOCH", 2)

    await service.command(room_id, admin_id, 0, "start-1", "start")
    await service.command(room_id, admin_id, 0, "stop-1", "stop")
    with pytest.raises(RoomConflictError, match="history is full"):
        await service.command(room_id, admin_id, 0, "start-2", "start")

    reclaimed = await service.reclaim(room_id, admin_id, 0)
    assert reclaimed["control_epoch"] == 1
    await service.command(room_id, admin_id, 1, "start-2", "start")
    cursor = await room_context["conn"].execute(
        "SELECT control_epoch, command_id FROM room_command_history WHERE room_id=?",
        (room_id,),
    )
    assert [tuple(row) for row in await cursor.fetchall()] == [(1, "start-2")]


@pytest.mark.asyncio
async def test_only_delegated_speaker_can_command_during_handoff(room_context):
    service = room_context["service"]
    room_id = room_context["room_id"]
    admin_id = room_context["admin_id"]
    speaker_one = room_context["speaker_one"]
    speaker_two = room_context["speaker_two"]
    await service.claim_source(room_id, speaker_one)
    delegated = await service.delegate(room_id, admin_id, 0, speaker_one)
    epoch = delegated["control_epoch"]

    with pytest.raises(PermissionError, match="hold room control"):
        await service.command(room_id, admin_id, epoch, "admin-command", "start")
    with pytest.raises(PermissionError, match="hold room control"):
        await service.command(room_id, speaker_two, epoch, "other-speaker", "start")

    started = await service.command(room_id, speaker_one, epoch, "speaker-command", "start")
    assert started["running"] is True


@pytest.mark.asyncio
async def test_invite_revocation_clears_active_source_and_reclaims_control(room_context):
    service = room_context["service"]
    sessions = room_context["sessions"]
    room_id = room_context["room_id"]
    admin_id = room_context["admin_id"]
    speaker_id = room_context["speaker_one"]
    invitation = room_context["invitation"]
    claimed = await service.claim_source(room_id, speaker_id)
    delegated = await service.delegate(room_id, admin_id, 0, speaker_id)
    await service.command(room_id, speaker_id, delegated["control_epoch"], "start-1", "start")

    await sessions.revoke_invite(invitation["invite_id"])
    with pytest.raises(PermissionError, match="not authorized"):
        await service.authorize_source(room_id, speaker_id, claimed["source_generation"], heartbeat=True)

    snapshot = await service.state(room_id, admin_id)
    assert snapshot["control_holder"] == "admin"
    assert snapshot["holder_id"] is None
    assert snapshot["control_epoch"] == delegated["control_epoch"] + 1
    assert snapshot["source_owner_id"] is None
    assert snapshot["source_generation"] == claimed["source_generation"] + 1
    assert snapshot["running"] is False
    assert snapshot["source_ready"] is False


@pytest.mark.asyncio
async def test_expired_source_lease_clears_owner_and_fences_generation(room_context):
    conn = room_context["conn"]
    service = room_context["service"]
    room_id = room_context["room_id"]
    admin_id = room_context["admin_id"]
    speaker_id = room_context["speaker_one"]
    claimed = await service.claim_source(room_id, speaker_id)
    await service.command(room_id, admin_id, 0, "start-1", "start")
    await conn.execute(
        "UPDATE room_sources SET lease_expires_at=? WHERE room_id=?",
        (_past_timestamp(), room_id),
    )
    await conn.commit()

    snapshot = await service.state(room_id, admin_id)
    assert snapshot["source_owner_id"] is None
    assert snapshot["source_generation"] == claimed["source_generation"] + 1
    assert snapshot["source_ready"] is False
    assert snapshot["running"] is False


@pytest.mark.asyncio
async def test_restart_stops_audio_and_increments_both_fences(room_context):
    service = room_context["service"]
    room_id = room_context["room_id"]
    admin_id = room_context["admin_id"]
    speaker_id = room_context["speaker_one"]
    claimed = await service.claim_source(room_id, speaker_id)
    delegated = await service.delegate(room_id, admin_id, 0, speaker_id)
    await service.command(room_id, speaker_id, delegated["control_epoch"], "start-1", "start")

    await service.reset_after_restart()
    snapshot = await service.state(room_id, admin_id)
    assert snapshot["control_holder"] == "admin"
    assert snapshot["control_epoch"] == delegated["control_epoch"] + 1
    assert snapshot["source_owner_id"] is None
    assert snapshot["source_generation"] == claimed["source_generation"] + 1
    assert snapshot["running"] is False
    assert snapshot["source_ready"] is False
    with pytest.raises(PermissionError, match="does not own"):
        await service.authorize_source(room_id, speaker_id, claimed["source_generation"])


@pytest.mark.asyncio
async def test_reclaim_keeps_a_valid_source_and_does_not_renew_its_lease(room_context):
    service = room_context["service"]
    room_id = room_context["room_id"]
    admin_id = room_context["admin_id"]
    speaker_id = room_context["speaker_one"]
    claimed = await service.claim_source(room_id, speaker_id)
    delegated = await service.delegate(room_id, admin_id, 0, speaker_id)
    await service.command(room_id, speaker_id, delegated["control_epoch"], "start-1", "start")

    reclaimed = await service.reclaim(room_id, admin_id, delegated["control_epoch"])
    assert reclaimed["control_holder"] == "admin"
    assert reclaimed["source_owner_id"] == speaker_id
    assert reclaimed["source_generation"] == claimed["source_generation"]
    assert reclaimed["running"] is True
    checked = await service.authorize_source(room_id, speaker_id, claimed["source_generation"])
    assert checked["source_lease_expires_at"] == reclaimed["source_lease_expires_at"]


@pytest.mark.asyncio
async def test_source_authorization_heartbeats_only_when_requested_and_can_check_stopped_owner(room_context):
    conn = room_context["conn"]
    service = room_context["service"]
    room_id = room_context["room_id"]
    speaker_id = room_context["speaker_one"]
    claimed = await service.claim_source(room_id, speaker_id)
    expiry = _future_timestamp()
    await conn.execute(
        "UPDATE room_sources SET lease_expires_at=? WHERE room_id=?", (expiry, room_id)
    )
    await conn.commit()

    with pytest.raises(RoomConflictError, match="not running"):
        await service.authorize_source(room_id, speaker_id, claimed["source_generation"])
    checked = await service.authorize_source(
        room_id,
        speaker_id,
        claimed["source_generation"],
        require_running=False,
    )
    assert checked["running"] is False
    assert checked["source_lease_expires_at"] == expiry

    heartbeated = await service.authorize_source(
        room_id,
        speaker_id,
        claimed["source_generation"],
        heartbeat=True,
        require_running=False,
    )
    assert heartbeated["source_lease_expires_at"] != expiry
    assert heartbeated["source_ready"] is True
    # The lease outlives the microphone socket's stall timeout.
    from app.api.audio_routes import MIC_STALL_SECONDS

    remaining = datetime.fromisoformat(heartbeated["source_lease_expires_at"]) - datetime.now(UTC)
    assert MIC_STALL_SECONDS == 30
    assert timedelta(seconds=MIC_STALL_SECONDS) < remaining <= timedelta(seconds=35)


@pytest.mark.asyncio
async def test_speaker_control_lease_can_be_renewed_only_by_its_holder(room_context):
    service = room_context["service"]
    room_id = room_context["room_id"]
    admin_id = room_context["admin_id"]
    speaker_id = room_context["speaker_one"]
    delegated = await service.delegate(room_id, admin_id, 0, speaker_id)

    renewed = await service.renew_control(room_id, speaker_id, delegated["control_epoch"])
    assert renewed["control_epoch"] == delegated["control_epoch"]
    assert renewed["control_lease_expires_at"] > delegated["control_lease_expires_at"]
    with pytest.raises(PermissionError, match="hold room control"):
        await service.renew_control(room_id, admin_id, delegated["control_epoch"])


@pytest.mark.asyncio
async def test_control_lease_expiry_reclaims_control_but_keeps_source(room_context):
    conn = room_context["conn"]
    service = room_context["service"]
    room_id = room_context["room_id"]
    admin_id = room_context["admin_id"]
    speaker_id = room_context["speaker_one"]
    claimed = await service.claim_source(room_id, speaker_id)
    delegated = await service.delegate(room_id, admin_id, 0, speaker_id)
    await service.command(room_id, speaker_id, delegated["control_epoch"], "start-1", "start")
    await conn.execute(
        "UPDATE room_control SET control_lease_expires_at=? WHERE room_id=?",
        (_past_timestamp(), room_id),
    )
    await conn.commit()

    snapshot = await service.state(room_id, admin_id)
    assert snapshot["control_holder"] == "admin"
    assert snapshot["control_epoch"] == delegated["control_epoch"] + 1
    assert snapshot["source_owner_id"] == speaker_id
    assert snapshot["source_generation"] == claimed["source_generation"]
    assert snapshot["running"] is True


@pytest.mark.asyncio
async def test_stop_and_release_both_fence_old_source_generation(room_context):
    service = room_context["service"]
    room_id = room_context["room_id"]
    admin_id = room_context["admin_id"]
    speaker_id = room_context["speaker_one"]
    claimed = await service.claim_source(room_id, speaker_id)
    await service.command(room_id, admin_id, 0, "start-1", "start")

    stopped = await service.command(room_id, admin_id, 0, "stop-1", "stop")
    assert stopped["running"] is False
    assert stopped["source_owner_id"] == speaker_id
    assert stopped["source_generation"] == claimed["source_generation"] + 1
    with pytest.raises(RoomConflictError, match="generation is stale"):
        await service.authorize_source(room_id, speaker_id, claimed["source_generation"], require_running=False)

    released = await service.release_source(room_id, speaker_id, stopped["source_generation"])
    assert released["source_owner_id"] is None
    assert released["source_generation"] == stopped["source_generation"] + 1
    assert released["source_ready"] is False


@pytest.mark.asyncio
async def test_extra_administrator_session_controls_rooms(room_context, monkeypatch):
    from argon2 import PasswordHasher

    monkeypatch.setenv(
        "PARRO_EXTRA_ADMINS",
        "airflowkrug:" + PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash("krug password"),
    )
    service = room_context["service"]
    room_id = room_context["room_id"]
    issuance = await room_context["sessions"].login("airflowkrug", "krug password")

    snapshot = await service.state(room_id, issuance["id"])
    assert snapshot["control_holder"] == "admin"
    # Authorized: the command reaches the room's own rules instead of a permission error.
    with pytest.raises(RoomConflictError, match="source must be ready"):
        await service.command(room_id, issuance["id"], 0, "start-krug", "start")

    monkeypatch.delenv("PARRO_EXTRA_ADMINS")
    with pytest.raises(PermissionError):
        await service.state(room_id, issuance["id"])
