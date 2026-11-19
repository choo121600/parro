"""Durable room source ownership and delegated control leases."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import AsyncIterator

import aiosqlite

from app.auth import admin_fingerprint_is_current
from anyio import CancelScope

_CONTROL_LEASE = timedelta(seconds=60)
# Outlives the 30s microphone stall timeout so a briefly frozen speaker device
# (sleeping screen, network blip) keeps the source instead of stopping interpretation.
_SOURCE_LEASE = timedelta(seconds=35)
_MAX_COMMAND_ID_LENGTH = 128
_MAX_COMMANDS_PER_EPOCH = 256


class RoomConflictError(ValueError):
    """A room command conflicts with its current epoch or source state."""


class RoomService:
    """Persist control and source fences for rooms in the shared SQLite DB."""

    def __init__(self, conn: aiosqlite.Connection, lock: asyncio.Lock) -> None:
        self._conn = conn
        self._lock = lock

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        async with self._lock:
            try:
                await self._conn.execute("BEGIN IMMEDIATE")
                yield
            except BaseException:
                with CancelScope(shield=True):
                    await self._conn.rollback()
                raise
            else:
                with CancelScope(shield=True):
                    await self._conn.commit()

    @staticmethod
    def _now() -> datetime:
        return datetime.now(UTC)

    @staticmethod
    def _timestamp(value: datetime) -> str:
        return value.astimezone(UTC).isoformat(timespec="microseconds")

    @staticmethod
    def _parse_timestamp(value: str | None) -> datetime | None:
        if not isinstance(value, str) or not value:
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(UTC)

    @classmethod
    def _is_live_until(cls, value: str | None, now: datetime) -> bool:
        expiry = cls._parse_timestamp(value)
        return expiry is not None and expiry > now

    async def _room_event(self, room_id: str) -> str:
        cursor = await self._conn.execute("SELECT event_id FROM sessions WHERE id=?", (room_id,))
        row = await cursor.fetchone()
        if row is None:
            raise LookupError("The requested room does not exist.")
        return row["event_id"]

    async def _ensure_state(self, room_id: str) -> None:
        await self._conn.execute(
            "INSERT OR IGNORE INTO room_control (room_id) VALUES (?)", (room_id,)
        )
        await self._conn.execute(
            "INSERT OR IGNORE INTO room_sources (room_id) VALUES (?)", (room_id,)
        )

    async def _state_rows(self, room_id: str) -> tuple[aiosqlite.Row, aiosqlite.Row]:
        cursor = await self._conn.execute("SELECT * FROM room_control WHERE room_id=?", (room_id,))
        control = await cursor.fetchone()
        cursor = await self._conn.execute("SELECT * FROM room_sources WHERE room_id=?", (room_id,))
        source = await cursor.fetchone()
        if control is None or source is None:
            raise RuntimeError("Room control state is unavailable.")
        return control, source

    async def _advance_control_epoch(
        self, room_id: str, *, holder_id: str | None, lease_expires_at: str | None
    ) -> None:
        await self._conn.execute(
            "UPDATE room_control SET control_epoch=control_epoch+1, holder_id=?, "
            "control_lease_expires_at=? WHERE room_id=?",
            (holder_id, lease_expires_at, room_id),
        )
        cursor = await self._conn.execute(
            "SELECT control_epoch FROM room_control WHERE room_id=?", (room_id,)
        )
        row = await cursor.fetchone()
        await self._conn.execute(
            "DELETE FROM room_command_history WHERE room_id=? AND control_epoch<>?",
            (room_id, row["control_epoch"]),
        )

    async def _session_row(self, actor_id: str | None) -> aiosqlite.Row | None:
        cursor = await self._conn.execute(
            "SELECT a.id, a.role, a.event_id, a.room_id, a.participant_id, a.invite_id, "
            "a.admin_fingerprint, a.expires_at, a.revoked_at, "
            "ir.event_id AS invite_event_id, i.expires_at AS invite_expires_at, "
            "i.revoked_at AS invite_revoked_at, r.event_id AS room_event_id, "
            "p.event_id AS participant_event_id "
            "FROM access_sessions AS a "
            "LEFT JOIN speaker_invites AS i ON i.id=a.invite_id "
            "LEFT JOIN sessions AS ir ON ir.id=i.room_id "
            "LEFT JOIN sessions AS r ON r.id=a.room_id "
            "LEFT JOIN participants AS p ON p.id=a.participant_id WHERE a.id=?",
            (actor_id,),
        )
        return await cursor.fetchone()

    @classmethod
    def _speaker_session_is_live(
        cls, row: aiosqlite.Row | None, room_id: str, event_id: str, now: datetime
    ) -> bool:
        if row is None or row["role"] != "speaker" or row["revoked_at"] is not None:
            return False
        if not cls._is_live_until(row["expires_at"], now):
            return False
        return (
            row["room_id"] == room_id
            and row["event_id"] == event_id
            and row["room_event_id"] == event_id
            and row["invite_id"] is not None
            and row["participant_id"] is None
            # The invitation covers its event; the session picks the room.
            and row["invite_event_id"] == event_id
            and row["invite_revoked_at"] is None
            and cls._is_live_until(row["invite_expires_at"], now)
        )

    @classmethod
    def _admin_session_is_live(cls, row: aiosqlite.Row | None, now: datetime) -> bool:
        if row is None or row["role"] != "admin" or row["revoked_at"] is not None:
            return False
        if not cls._is_live_until(row["expires_at"], now):
            return False
        return (
            row["event_id"] is None
            and row["room_id"] is None
            and row["participant_id"] is None
            and row["invite_id"] is None
            and admin_fingerprint_is_current(row["admin_fingerprint"])
        )

    async def _reconcile(self, room_id: str, event_id: str, now: datetime) -> None:
        control, source = await self._state_rows(room_id)
        source_owner = source["owner_id"]
        source_invalid = False
        if source_owner is not None:
            owner = await self._session_row(source_owner)
            source_invalid = (
                not self._speaker_session_is_live(owner, room_id, event_id, now)
                or not self._is_live_until(source["lease_expires_at"], now)
            )

        running_without_source = source_owner is None and bool(control["running"])
        if source_invalid or running_without_source:
            await self._conn.execute(
                "UPDATE room_sources SET owner_id=NULL, generation=generation+1, "
                "heartbeat_at=NULL, lease_expires_at=NULL WHERE room_id=?",
                (room_id,),
            )
            await self._conn.execute(
                "UPDATE room_control SET running=0 WHERE room_id=?", (room_id,)
            )
        elif source_owner is None and (source["heartbeat_at"] is not None or source["lease_expires_at"] is not None):
            await self._conn.execute(
                "UPDATE room_sources SET heartbeat_at=NULL, lease_expires_at=NULL WHERE room_id=?",
                (room_id,),
            )

        holder_id = control["holder_id"]
        control_invalid = False
        if holder_id is not None:
            holder = await self._session_row(holder_id)
            control_invalid = (
                not self._speaker_session_is_live(holder, room_id, event_id, now)
                or not self._is_live_until(control["control_lease_expires_at"], now)
            )
        elif control["control_lease_expires_at"] is not None:
            await self._conn.execute(
                "UPDATE room_control SET control_lease_expires_at=NULL WHERE room_id=?",
                (room_id,),
            )

        if control_invalid:
            await self._advance_control_epoch(
                room_id, holder_id=None, lease_expires_at=None
            )

    async def _actor_or_commit(
        self,
        actor_id: str,
        room_id: str,
        event_id: str,
        now: datetime,
        *,
        roles: tuple[str, ...] = ("admin", "speaker"),
    ) -> aiosqlite.Row:
        row = await self._session_row(actor_id) if isinstance(actor_id, str) and actor_id else None
        valid = row is not None and row["role"] in roles
        if valid:
            if row["role"] == "admin":
                valid = self._admin_session_is_live(row, now)
            elif row["role"] == "speaker":
                valid = self._speaker_session_is_live(row, room_id, event_id, now)
            elif row["role"] == "audience":
                valid = (
                    row["event_id"] == event_id
                    and row["participant_event_id"] == event_id
                    and row["revoked_at"] is None
                    and self._is_live_until(row["expires_at"], now)
                )
            else:
                valid = False
        if not valid:
            # Preserve lease/revocation cleanup even when the caller's session
            # is the invalid source or delegated controller being removed.
            await self._conn.commit()
            raise PermissionError("The session is not authorized for this room.")
        return row

    @staticmethod
    def _check_expected_epoch(expected_epoch: int, current_epoch: int) -> None:
        if isinstance(expected_epoch, bool) or not isinstance(expected_epoch, int):
            raise RoomConflictError("A valid control epoch is required.")
        if expected_epoch != current_epoch:
            raise RoomConflictError("The room control epoch is stale.")

    @staticmethod
    def _snapshot(
        room_id: str, control: aiosqlite.Row, source: aiosqlite.Row
    ) -> dict:
        holder_id = control["holder_id"]
        source_owner_id = source["owner_id"]
        return {
            "room_id": room_id,
            "control_epoch": control["control_epoch"],
            "control_holder": "admin" if holder_id is None else "speaker",
            "holder_id": holder_id,
            "source_owner_id": source_owner_id,
            "source_generation": source["generation"],
            "running": bool(control["running"]),
            "source_ready": source_owner_id is not None,
            "control_lease_expires_at": control["control_lease_expires_at"],
            "source_lease_expires_at": source["lease_expires_at"],
        }

    async def _prepare(self, room_id: str) -> tuple[str, datetime]:
        event_id = await self._room_event(room_id)
        await self._ensure_state(room_id)
        now = self._now()
        await self._reconcile(room_id, event_id, now)
        # Expiry/revocation cleanup must survive a later authorization or CAS
        # failure in this request. The shared app lock remains held.
        await self._conn.commit()
        return event_id, now

    async def reset_after_restart(self) -> None:
        """Fence all prior audio work and return every room to admin control."""
        async with self._transaction():
            cursor = await self._conn.execute("SELECT id FROM sessions")
            room_ids = [row["id"] for row in await cursor.fetchall()]
            for room_id in room_ids:
                await self._ensure_state(room_id)
            await self._conn.execute(
                "UPDATE room_control SET control_epoch=control_epoch+1, holder_id=NULL, "
                "control_lease_expires_at=NULL, running=0"
            )
            await self._conn.execute(
                "UPDATE room_sources SET generation=generation+1, owner_id=NULL, "
                "heartbeat_at=NULL, lease_expires_at=NULL"
            )
            await self._conn.execute("DELETE FROM room_command_history")

    async def state(self, room_id: str, actor: str) -> dict:
        async with self._transaction():
            event_id, now = await self._prepare(room_id)
            await self._actor_or_commit(actor, room_id, event_id, now, roles=("admin", "speaker", "audience"))
            control, source = await self._state_rows(room_id)
            return self._snapshot(room_id, control, source)

    async def settle(self, room_id: str) -> dict:
        """Fence revoked or expired leases now (a speaker left the room) and report the state."""
        async with self._transaction():
            await self._prepare(room_id)
            control, source = await self._state_rows(room_id)
            return self._snapshot(room_id, control, source)

    async def claim_source(self, room_id: str, actor: str) -> dict:
        async with self._transaction():
            event_id, now = await self._prepare(room_id)
            await self._actor_or_commit(actor, room_id, event_id, now, roles=("speaker",))
            control, source = await self._state_rows(room_id)
            if source["owner_id"] is not None:
                raise RoomConflictError("A speaker source is already claimed for this room.")
            now_text = self._timestamp(now)
            await self._conn.execute(
                "UPDATE room_sources SET owner_id=?, generation=generation+1, heartbeat_at=?, "
                "lease_expires_at=? WHERE room_id=?",
                (actor, now_text, self._timestamp(now + _SOURCE_LEASE), room_id),
            )
            control, source = await self._state_rows(room_id)
            return self._snapshot(room_id, control, source)

    async def release_source(self, room_id: str, actor: str, generation: int) -> dict:
        async with self._transaction():
            event_id, now = await self._prepare(room_id)
            await self._actor_or_commit(actor, room_id, event_id, now, roles=("speaker",))
            control, source = await self._state_rows(room_id)
            if source["owner_id"] != actor:
                raise PermissionError("The session does not own this room's source.")
            if isinstance(generation, bool) or not isinstance(generation, int) or generation != source["generation"]:
                raise RoomConflictError("The source generation is stale.")
            await self._conn.execute(
                "UPDATE room_sources SET owner_id=NULL, generation=generation+1, "
                "heartbeat_at=NULL, lease_expires_at=NULL WHERE room_id=?",
                (room_id,),
            )
            await self._conn.execute(
                "UPDATE room_control SET running=0 WHERE room_id=?", (room_id,)
            )
            control, source = await self._state_rows(room_id)
            return self._snapshot(room_id, control, source)

    async def delegate(
        self, room_id: str, admin: str, expected_epoch: int, speaker_session_id: str
    ) -> dict:
        async with self._transaction():
            event_id, now = await self._prepare(room_id)
            await self._actor_or_commit(admin, room_id, event_id, now, roles=("admin",))
            control, source = await self._state_rows(room_id)
            self._check_expected_epoch(expected_epoch, control["control_epoch"])
            if not isinstance(speaker_session_id, str) or not speaker_session_id:
                raise PermissionError("The speaker session is not active in this room.")
            speaker = await self._session_row(speaker_session_id)
            if not self._speaker_session_is_live(speaker, room_id, event_id, now):
                raise PermissionError("The speaker session is not active in this room.")
            await self._advance_control_epoch(
                room_id,
                holder_id=speaker_session_id,
                lease_expires_at=self._timestamp(now + _CONTROL_LEASE),
            )
            control, source = await self._state_rows(room_id)
            return self._snapshot(room_id, control, source)

    async def reclaim(self, room_id: str, admin: str, expected_epoch: int) -> dict:
        async with self._transaction():
            event_id, now = await self._prepare(room_id)
            await self._actor_or_commit(admin, room_id, event_id, now, roles=("admin",))
            control, source = await self._state_rows(room_id)
            self._check_expected_epoch(expected_epoch, control["control_epoch"])
            await self._advance_control_epoch(
                room_id, holder_id=None, lease_expires_at=None
            )
            control, source = await self._state_rows(room_id)
            return self._snapshot(room_id, control, source)

    async def renew_control(self, room_id: str, actor: str, expected_epoch: int) -> dict:
        async with self._transaction():
            event_id, now = await self._prepare(room_id)
            actor_row = await self._actor_or_commit(actor, room_id, event_id, now)
            control, source = await self._state_rows(room_id)
            self._check_expected_epoch(expected_epoch, control["control_epoch"])
            holder_id = control["holder_id"]
            owns_control = (
                actor_row["role"] == "admin" and holder_id is None
            ) or (actor_row["role"] == "speaker" and holder_id == actor)
            if not owns_control:
                raise PermissionError("The session does not hold room control.")
            if holder_id is not None:
                await self._conn.execute(
                    "UPDATE room_control SET control_lease_expires_at=? WHERE room_id=?",
                    (self._timestamp(now + _CONTROL_LEASE), room_id),
                )
            control, source = await self._state_rows(room_id)
            return self._snapshot(room_id, control, source)

    async def command(
        self,
        room_id: str,
        actor: str,
        expected_epoch: int,
        command_id: str,
        action: str,
    ) -> dict:
        async with self._transaction():
            event_id, now = await self._prepare(room_id)
            actor_row = await self._actor_or_commit(actor, room_id, event_id, now)
            if isinstance(command_id, str):
                command_id = command_id.strip()
            if (
                not isinstance(command_id, str)
                or not command_id
                or len(command_id) > _MAX_COMMAND_ID_LENGTH
                or action not in ("start", "stop")
                or isinstance(expected_epoch, bool)
                or not isinstance(expected_epoch, int)
            ):
                raise RoomConflictError("A valid room command is required.")
            control, source = await self._state_rows(room_id)
            self._check_expected_epoch(expected_epoch, control["control_epoch"])
            holder_id = control["holder_id"]
            owns_control = (
                actor_row["role"] == "admin" and holder_id is None
            ) or (actor_row["role"] == "speaker" and holder_id == actor)
            if not owns_control:
                raise PermissionError("The session does not hold room control.")

            cursor = await self._conn.execute(
                "SELECT actor_id, action FROM room_command_history "
                "WHERE room_id=? AND control_epoch=? AND command_id=?",
                (room_id, expected_epoch, command_id),
            )
            accepted = await cursor.fetchone()
            if accepted is not None:
                if accepted["actor_id"] != actor or accepted["action"] != action:
                    raise RoomConflictError("The command id was already used for a different command.")
                return self._snapshot(room_id, control, source)

            cursor = await self._conn.execute(
                "SELECT COUNT(*) AS accepted_count FROM room_command_history "
                "WHERE room_id=? AND control_epoch=?",
                (room_id, expected_epoch),
            )
            accepted_count = (await cursor.fetchone())["accepted_count"]
            if accepted_count >= _MAX_COMMANDS_PER_EPOCH:
                raise RoomConflictError(
                    "The room command history is full; reclaim control to start a new epoch."
                )

            if action == "start" and source["owner_id"] is None:
                raise RoomConflictError("A speaker source must be ready before starting the room.")
            next_generation = source["generation"] + (1 if action == "stop" else 0)
            await self._conn.execute(
                "INSERT INTO room_command_history "
                "(room_id, control_epoch, command_id, actor_id, action) VALUES (?,?,?,?,?)",
                (room_id, expected_epoch, command_id, actor, action),
            )
            await self._conn.execute(
                "UPDATE room_sources SET generation=? WHERE room_id=?", (next_generation, room_id)
            )
            await self._conn.execute(
                "UPDATE room_control SET running=?, last_command_id=?, last_command_epoch=?, "
                "last_command_action=? WHERE room_id=?",
                (1 if action == "start" else 0, command_id, expected_epoch, action, room_id),
            )
            control, source = await self._state_rows(room_id)
            return self._snapshot(room_id, control, source)

    async def authorize_source(
        self,
        room_id: str,
        actor_id: str,
        generation: int,
        *,
        heartbeat: bool = False,
        require_running: bool = True,
    ) -> dict:
        """Authorize a source operation; only input heartbeats renew its lease."""
        async with self._transaction():
            event_id, now = await self._prepare(room_id)
            await self._actor_or_commit(actor_id, room_id, event_id, now, roles=("speaker",))
            control, source = await self._state_rows(room_id)
            if source["owner_id"] != actor_id:
                raise PermissionError("The session does not own this room's source.")
            if isinstance(generation, bool) or not isinstance(generation, int) or generation != source["generation"]:
                raise RoomConflictError("The source generation is stale.")
            if require_running and not bool(control["running"]):
                raise RoomConflictError("The room is not running.")
            if heartbeat:
                await self._conn.execute(
                    "UPDATE room_sources SET heartbeat_at=?, lease_expires_at=? WHERE room_id=?",
                    (self._timestamp(now), self._timestamp(now + _SOURCE_LEASE), room_id),
                )
                control, source = await self._state_rows(room_id)
            return self._snapshot(room_id, control, source)
