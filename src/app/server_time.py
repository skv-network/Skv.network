"""One account clock for server_time. Storage stays UTC. No age suffix."""
from datetime import datetime, timezone


def account_tz(uid=""):
    """Profile zone when the account set one. Unset (get_tz's UTC default) falls back to Europe/Moscow."""
    tz = ""
    if uid:
        try:
            from app.profile import get_tz
            tz = str(get_tz(uid) or "").strip()
        except Exception:
            tz = ""
    if not tz or tz == "UTC":
        return "Europe/Moscow"
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(tz)
        return tz
    except Exception:
        return "Europe/Moscow"


def account_zone(uid=""):
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(account_tz(uid))
    except Exception:
        return timezone.utc


def format_server_time(uid="", now=None):
    """Clock in the account zone. No '(Nh ago)' suffix."""
    if now is None:
        dt = datetime.now(timezone.utc)
    elif isinstance(now, datetime):
        dt = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    else:
        dt = datetime.fromtimestamp(float(now), tz=timezone.utc)
    loc = dt.astimezone(account_zone(uid))
    ab = loc.strftime("%Z") or "UTC"
    if ab.startswith(("+", "-")):
        ab = "UTC" + ab
    return loc.strftime("%Y-%m-%d %H:%M:%S ") + ab


def stamp_body(data, stamp):
    """Return data with server_time set when the body is an object and has none."""
    if isinstance(data, dict) and "server_time" not in data:
        out = dict(data)
        out["server_time"] = stamp
        return out
    return data
