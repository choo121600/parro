"""Server-side minting of subscribe-only LiveKit listener tokens."""

from __future__ import annotations

from datetime import timedelta

from livekit import api


def mint_listener_token(
    api_key: str,
    api_secret: str,
    *,
    room: str,
    identity: str,
    ttl_seconds: int = 60,
) -> str:
    """Create a short-lived room listener token with no publishing privileges."""
    if not api_key or not api_secret:
        raise ValueError("LiveKit api_key and api_secret are required (server-side only)")
    if not room or not identity:
        raise ValueError("LiveKit room and identity are required")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be a positive integer")

    token = api.AccessToken(api_key, api_secret)
    token.with_identity(identity)
    token.with_ttl(timedelta(seconds=ttl_seconds))
    token.with_grants(
        api.VideoGrants(
            room_join=True,
            room=room,
            can_publish=False,
            can_subscribe=True,
            can_publish_data=False,
            can_update_own_metadata=False,
        )
    )
    return token.to_jwt()
