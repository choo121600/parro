"""Server-side authentication and access-session persistence for Stage 1."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import aiosqlite
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from .events import repo

SESSION_TTL = timedelta(hours=12)
INVITE_TTL = timedelta(hours=24)
_COOKIE_NAMES = {
    "admin": "parro_admin_session",
    "speaker": "parro_speaker_session",
    "audience": "parro_audience_session",
}


class AuthError(Exception):
    """Base for safe, caller-mappable authentication errors."""


class SetupRequiredError(AuthError):
    """The server administrator credentials are absent or invalidly configured."""


class InvalidCredentialsError(AuthError):
    """The supplied administrator credentials did not authenticate."""


class ResourceNotFoundError(AuthError):
    """A requested event or room does not exist."""


class InvalidAudienceLanguageError(AuthError):
    """An audience session was requested without a language."""


class InvalidInviteError(AuthError):
    """A speaker invitation is unknown, expired, or revoked."""


class InviteNotFoundError(InvalidInviteError):
    """The requested invitation identifier does not exist."""


class InviteExpiredError(InvalidInviteError):
    """The speaker invitation has expired."""


class InviteRevokedError(InvalidInviteError):
    """The speaker invitation has been revoked."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _is_expired(value: str, now: datetime) -> bool:
    try:
        expires_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return True
    if expires_at.tzinfo is None:
        return True
    return expires_at.astimezone(UTC) <= now


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _admin_fingerprint(username: str, password_hash: str) -> str:
    material = f"{username}\0{password_hash}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def parse_extra_admins(value: str | None) -> list[tuple[str, str]]:
    """``PARRO_EXTRA_ADMINS``: ``username:argon2-hash`` entries separated by ``;``.

    Argon2 encoded hashes never contain ``:`` or ``;``, so the first ``:`` of an
    entry ends its username. Raises ``ValueError`` on a malformed entry.
    """
    accounts: list[tuple[str, str]] = []
    for entry in (value or "").split(";"):
        entry = entry.strip()
        if not entry:
            continue
        username, separator, password_hash = entry.partition(":")
        if not separator or not username.strip() or not password_hash.strip():
            raise ValueError("Malformed PARRO_EXTRA_ADMINS entry.")
        accounts.append((username, password_hash))
    return accounts


def _configured_admins() -> list[tuple[str, str]]:
    """Every administrator account; the primary one is required."""
    username = os.environ.get("PARRO_ADMIN_USERNAME")
    password_hash = os.environ.get("PARRO_ADMIN_PASSWORD_HASH")
    if not username or not username.strip() or not password_hash or not password_hash.strip():
        raise SetupRequiredError("Administrator authentication is not configured.")
    try:
        extra = parse_extra_admins(os.environ.get("PARRO_EXTRA_ADMINS"))
    except ValueError as exc:
        raise SetupRequiredError("Administrator authentication is not configured.") from exc
    return [(username, password_hash), *extra]


def admin_fingerprint_is_current(fingerprint: str | None) -> bool:
    """An admin session lives only while its own account is still configured unchanged."""
    try:
        accounts = _configured_admins()
    except SetupRequiredError:
        return False
    return any(hmac.compare_digest(fingerprint or "", _admin_fingerprint(*account)) for account in accounts)


class SessionService:
    """Create and validate role-scoped sessions stored only by token hash."""

    def __init__(self, conn: aiosqlite.Connection):
        self.conn = conn
        self.password_hasher = PasswordHasher()

    async def _insert_session(
        self,
        *,
        raw_session: str,
        role: str,
        event_id: str | None = None,
        room_id: str | None = None,
        participant_id: str | None = None,
        invite_id: str | None = None,
        admin_fingerprint: str | None = None,
        now: datetime | None = None,
    ) -> dict:
        issued_at = now or _utc_now()
        expires_at = issued_at + SESSION_TTL
        session_id = uuid.uuid4().hex
        csrf_token = secrets.token_urlsafe(32)
        await self.conn.execute(
            "INSERT INTO access_sessions "
            "(id, token_hash, role, event_id, room_id, participant_id, invite_id, "
            "csrf_token, admin_fingerprint, created_at, expires_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                session_id,
                _token_hash(raw_session),
                role,
                event_id,
                room_id,
                participant_id,
                invite_id,
                csrf_token,
                admin_fingerprint,
                _timestamp(issued_at),
                _timestamp(expires_at),
            ),
        )
        return {
            "id": session_id,
            "role": role,
            "cookie_name": _COOKIE_NAMES[role],
            "raw_session": raw_session,
            "csrf_token": csrf_token,
            "event_id": event_id,
            "room_id": room_id,
            "participant_id": participant_id,
            "invite_id": invite_id,
            "expires_at": _timestamp(expires_at),
        }

    async def login(self, username: str, password: str) -> dict:
        accounts = _configured_admins()
        if not isinstance(username, str) or not isinstance(password, str):
            raise InvalidCredentialsError("Invalid administrator credentials.")
        # An unknown username still pays for one hash verification.
        configured_username, password_hash = next(
            (account for account in accounts if hmac.compare_digest(username.encode(), account[0].encode())),
            accounts[0],
        )
        try:
            verified = await asyncio.to_thread(self.password_hasher.verify, password_hash, password)
        except VerifyMismatchError as exc:
            raise InvalidCredentialsError("Invalid administrator credentials.") from exc
        except (InvalidHashError, VerificationError, ValueError) as exc:
            raise SetupRequiredError("Administrator authentication is not configured.") from exc
        if not verified or not hmac.compare_digest(username.encode(), configured_username.encode()):
            raise InvalidCredentialsError("Invalid administrator credentials.")

        raw_session = secrets.token_urlsafe(32)
        issuance = await self._insert_session(
            raw_session=raw_session,
            role="admin",
            admin_fingerprint=_admin_fingerprint(configured_username, password_hash),
        )
        await self.conn.commit()
        return issuance

    async def current(self, raw_session: str | None) -> dict | None:
        if not isinstance(raw_session, str) or not raw_session:
            return None
        cur = await self.conn.execute(
            "SELECT a.id, a.role, a.event_id, a.room_id, a.participant_id, a.invite_id, "
            "a.csrf_token, a.admin_fingerprint, a.expires_at, a.revoked_at, "
            "i.revoked_at AS invite_revoked_at, i.expires_at AS invite_expires_at, "
            "ir.event_id AS invite_event_id, r.event_id AS room_event_id, "
            "p.event_id AS participant_event_id, p.role AS participant_role, p.chosen_language "
            "FROM access_sessions AS a "
            "LEFT JOIN speaker_invites AS i ON i.id=a.invite_id "
            "LEFT JOIN sessions AS ir ON ir.id=i.room_id "
            "LEFT JOIN sessions AS r ON r.id=a.room_id "
            "LEFT JOIN participants AS p ON p.id=a.participant_id "
            "WHERE a.token_hash=?",
            (_token_hash(raw_session),),
        )
        row = await cur.fetchone()
        if row is None or row["revoked_at"] is not None:
            return None
        now = _utc_now()
        if _is_expired(row["expires_at"], now):
            return None

        role = row["role"]
        if role == "admin":
            if not admin_fingerprint_is_current(row["admin_fingerprint"]):
                await self.conn.execute(
                    "UPDATE access_sessions SET revoked_at=COALESCE(revoked_at, ?) WHERE id=?",
                    (_timestamp(now), row["id"]),
                )
                await self.conn.commit()
                return None
            if row["event_id"] is not None or row["room_id"] is not None or row["participant_id"] is not None:
                return None
        elif role == "speaker":
            if (
                row["invite_id"] is None
                or row["invite_revoked_at"] is not None
                or row["invite_event_id"] != row["event_id"]
                or row["room_event_id"] != row["event_id"]
                or row["room_id"] is None
                or row["event_id"] is None
                or row["participant_id"] is not None
                or _is_expired(row["invite_expires_at"], now)
            ):
                return None
        elif role == "audience":
            if (
                row["event_id"] is None
                or row["participant_id"] is None
                or row["participant_event_id"] != row["event_id"]
                or row["participant_role"] != "audience"
                or row["room_id"] is not None
                or row["invite_id"] is not None
            ):
                return None
        else:
            return None

        return {
            "id": row["id"],
            "role": role,
            "cookie_name": _COOKIE_NAMES[role],
            "csrf_token": row["csrf_token"],
            "event_id": row["event_id"],
            "room_id": row["room_id"],
            "participant_id": row["participant_id"],
            "chosen_language": row["chosen_language"],
            "invite_id": row["invite_id"],
            "expires_at": row["expires_at"],
        }

    async def logout(self, raw_session: str | None) -> dict:
        if isinstance(raw_session, str) and raw_session:
            await self.conn.execute(
                "UPDATE access_sessions SET revoked_at=COALESCE(revoked_at, ?) WHERE token_hash=?",
                (_timestamp(_utc_now()), _token_hash(raw_session)),
            )
            await self.conn.commit()
        return {"logged_out": True}

    async def create_invite(self, room_id: str) -> dict:
        room = await repo.get_room(self.conn, room_id)
        if room is None:
            raise ResourceNotFoundError("The requested room does not exist.")
        secret = secrets.token_urlsafe(32)
        issued_at = _utc_now()
        expires_at = issued_at + INVITE_TTL
        invite_id = uuid.uuid4().hex
        await self.conn.execute("BEGIN IMMEDIATE")
        try:
            await self.conn.execute(
                "UPDATE access_sessions SET revoked_at=COALESCE(revoked_at, ?) "
                "WHERE invite_id IN (SELECT id FROM speaker_invites WHERE room_id=?)",
                (_timestamp(issued_at), room_id),
            )
            await self.conn.execute(
                "UPDATE speaker_invites SET revoked_at=COALESCE(revoked_at, ?) WHERE room_id=?",
                (_timestamp(issued_at), room_id),
            )
            await self.conn.execute(
                "INSERT INTO speaker_invites (id, room_id, secret_hash, created_at, expires_at) "
                "VALUES (?,?,?,?,?)",
                (invite_id, room_id, _token_hash(secret), _timestamp(issued_at), _timestamp(expires_at)),
            )
            await self.conn.commit()
        except BaseException:
            await self.conn.rollback()
            raise
        return {
            "invite_id": invite_id,
            "event_id": room["event_id"],
            "room_id": room_id,
            "secret": secret,
            "expires_at": _timestamp(expires_at),
        }

    async def exchange_invite(self, secret: str) -> dict:
        if not isinstance(secret, str) or not secret:
            raise InvalidInviteError("The speaker invitation is invalid.")
        await self.conn.execute("BEGIN IMMEDIATE")
        try:
            cur = await self.conn.execute(
                "SELECT i.id, i.room_id, i.expires_at, i.revoked_at, s.event_id "
                "FROM speaker_invites AS i JOIN sessions AS s ON s.id=i.room_id "
                "WHERE i.secret_hash=?",
                (_token_hash(secret),),
            )
            invite = await cur.fetchone()
            if invite is None:
                raise InvalidInviteError("The speaker invitation is invalid.")
            if invite["revoked_at"] is not None:
                raise InviteRevokedError("The speaker invitation has been revoked.")
            issued_at = _utc_now()
            if _is_expired(invite["expires_at"], issued_at):
                raise InviteExpiredError("The speaker invitation has expired.")

            raw_session = secrets.token_urlsafe(32)
            issuance = await self._insert_session(
                raw_session=raw_session,
                role="speaker",
                event_id=invite["event_id"],
                room_id=invite["room_id"],
                invite_id=invite["id"],
                now=issued_at,
            )
            await self.conn.commit()
            return issuance
        except BaseException:
            await self.conn.rollback()
            raise

    async def switch_speaker_room(self, session_id: str, room_id: str) -> dict:
        """Move a live speaker session to another room of its invitation's event.

        The invitation covers its whole event; each speaker session stays
        scoped to one room. The old session is revoked and a fresh one minted,
        so a source or control lease held in the previous room is fenced.
        """
        await self.conn.execute("BEGIN IMMEDIATE")
        try:
            cur = await self.conn.execute(
                "SELECT a.id, a.event_id, a.invite_id, a.revoked_at, a.expires_at, "
                "i.revoked_at AS invite_revoked_at, i.expires_at AS invite_expires_at, "
                "ir.event_id AS invite_event_id "
                "FROM access_sessions AS a "
                "JOIN speaker_invites AS i ON i.id=a.invite_id "
                "JOIN sessions AS ir ON ir.id=i.room_id "
                "WHERE a.id=? AND a.role='speaker'",
                (session_id,),
            )
            current = await cur.fetchone()
            now = _utc_now()
            if (
                current is None
                or current["revoked_at"] is not None
                or _is_expired(current["expires_at"], now)
                or current["invite_revoked_at"] is not None
                or _is_expired(current["invite_expires_at"], now)
                or current["invite_event_id"] != current["event_id"]
            ):
                raise InvalidInviteError("The speaker invitation is invalid.")
            room = await repo.get_room(self.conn, room_id)
            if room is None or room["event_id"] != current["event_id"]:
                raise ResourceNotFoundError("The requested room does not exist in this event.")
            await self.conn.execute(
                "UPDATE access_sessions SET revoked_at=COALESCE(revoked_at, ?) WHERE id=?",
                (_timestamp(now), session_id),
            )
            raw_session = secrets.token_urlsafe(32)
            issuance = await self._insert_session(
                raw_session=raw_session,
                role="speaker",
                event_id=current["event_id"],
                room_id=room_id,
                invite_id=current["invite_id"],
                now=now,
            )
            await self.conn.commit()
            return issuance
        except BaseException:
            await self.conn.rollback()
            raise

    async def revoke_invite(self, invite_id: str) -> dict:
        revoked_at = _timestamp(_utc_now())
        await self.conn.execute("BEGIN IMMEDIATE")
        try:
            cur = await self.conn.execute("SELECT id FROM speaker_invites WHERE id=?", (invite_id,))
            if await cur.fetchone() is None:
                raise InviteNotFoundError("The speaker invitation does not exist.")
            await self.conn.execute(
                "UPDATE speaker_invites SET revoked_at=COALESCE(revoked_at, ?) WHERE id=?",
                (revoked_at, invite_id),
            )
            await self.conn.execute(
                "UPDATE access_sessions SET revoked_at=COALESCE(revoked_at, ?) "
                "WHERE invite_id=?",
                (revoked_at, invite_id),
            )
            await self.conn.commit()
        except BaseException:
            await self.conn.rollback()
            raise
        return {"invite_id": invite_id, "revoked": True}

    async def join_audience(self, event_id: str, language: str) -> dict:
        if not isinstance(language, str) or not language.strip():
            raise InvalidAudienceLanguageError("A non-empty language is required.")
        language = language.strip()
        await self.conn.execute("BEGIN IMMEDIATE")
        try:
            cur = await self.conn.execute("SELECT id FROM events WHERE id=?", (event_id,))
            if await cur.fetchone() is None:
                raise ResourceNotFoundError("The requested event does not exist.")
            participant_id = uuid.uuid4().hex
            await self.conn.execute(
                "INSERT INTO participants (id, event_id, chosen_language, role) VALUES (?,?,?,?)",
                (participant_id, event_id, language, "audience"),
            )
            raw_session = secrets.token_urlsafe(32)
            issuance = await self._insert_session(
                raw_session=raw_session,
                role="audience",
                event_id=event_id,
                participant_id=participant_id,
            )
            await self.conn.commit()
        except BaseException:
            await self.conn.rollback()
            raise
        issuance["chosen_language"] = language
        return issuance
