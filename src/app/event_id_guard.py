"""Owner-check and tail validation for event_id lookups (cross-tenant IDOR & LIKE wildcard guard)."""
import re

_TAIL_RE = re.compile(r"[A-Za-z0-9_.:\-]{1,120}")


def validate_event_id(raw_event_id: str, owner_user_id: str = "") -> str:
    """Validate an event_id against owner_user_id and safe tail characters.

    Raises:
        PermissionError: when event_id carries a foreign 'owner::' prefix (HTTP 403).
        ValueError: when the tail fails the safe character allowlist (HTTP 422).

    Returns:
        Canonical 'owner_user_id::tail' when owner_user_id is provided, else 'tail'.
    """
    uid = (owner_user_id or "").strip()
    ev = str(raw_event_id or "").strip()
    if ev.lower().startswith("ev:"):
        ev = ev[3:].strip()
    if "::" in ev:
        ev_owner, tail = ev.split("::", 1)
        tail = tail.strip()
        if not uid or ev_owner.strip() != uid:
            raise PermissionError("foreign event_id")
    else:
        tail = ev
    if not _TAIL_RE.fullmatch(tail):
        raise ValueError("bad event_id")
    return f"{uid}::{tail}" if uid else tail
