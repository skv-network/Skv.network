"""T182: Server-side MTProto worker (on-demand ephemeral Telethon client, proxy fail-closed, setup wizard, dispatch).

- No background daemon, no events.NewMessage listener, receive_updates=False.
- StringSession is decrypted only in RAM inside this worker and never written to disk.
- Device attributes: device_model="SKV Assistant", system_version="SKV Linux", app_version="SKV T182 v0.1".
- Egress proxy fail-closed when SKV_TG_REQUIRE_PROXY=1 (default).
"""
from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import ipaddress
import json
import os
import socket
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlparse

from app import connections
from app import telegram_antifraud as antifraud
from app import telegram_guard as guard
from app import telegram_store as store
from app import vault

SETUP_FLOW_TTL_S = 600
MAX_SEND_CODE_ATTEMPTS = 3
MAX_VERIFY_ATTEMPTS = 5
READ_MAX_LIMIT = 20
READ_DEFAULT_LIMIT = 10
READ_MAX_DAYS = 30
READ_DEFAULT_DAYS = 7
READ_MAX_CHARS = 6000
READ_LIMIT_PER_MIN = 15
READ_LIMIT_PER_HR = 120
SAVED_PEER_ID = 0
SAVED_FILE_MAX = 50 * 1024 * 1024
SAVED_ALIASES = frozenset({"saved messages", "избранное", "saved", "me", "self"})


class ProxyUnavailableError(RuntimeError):
    """HTTP 503: Egress proxy is required (fail-closed) but not configured or unavailable."""


class DraftConflictError(RuntimeError):
    """HTTP 409: Draft was already sent, cancelled, or expired."""


@dataclasses.dataclass(frozen=True)
class HumanConfirmProof:
    """Typed proof that a human explicitly confirmed an action (never constructible by agent path)."""
    via: str        # "web_confirm_token" | "owner_session" | "miniapp"
    owner_id: str
    ip: str = ""


@dataclasses.dataclass
class TgWorkerConfig:
    api_id: int
    api_hash: str
    parsed_proxy: tuple | None
    local_bind_addr: tuple[str, int] | None
    require_proxy: bool
    idle_ttl_s: int


def parse_proxy_url(proxy_url: str) -> tuple | None:
    """Parse socks5://user:pass@host:port or http://user:pass@host:port into PySocks tuple without logging creds."""
    raw = (proxy_url or "").strip()
    if not raw:
        return None
    p = urlparse(raw)
    scheme = (p.scheme or "").lower()
    if scheme not in ("socks5", "socks5h", "socks4", "http", "https") or not p.hostname or not p.port:
        raise ProxyUnavailableError("Invalid SKV_TG_PROXY_URL format")
    try:
        import socks
        scheme_map = {
            "socks5": socks.SOCKS5,
            "socks5h": socks.SOCKS5,
            "socks4": socks.SOCKS4,
            "http": socks.HTTP,
            "https": socks.HTTP,
        }
        ptype = scheme_map[scheme]
    except Exception:
        ptype = scheme
    rdns = True
    if p.username or p.password:
        return (ptype, p.hostname, int(p.port), rdns, p.username or "", p.password or "")
    return (ptype, p.hostname, int(p.port), rdns)


def load_worker_config() -> TgWorkerConfig:
    api_id_str = (os.environ.get("SKV_TG_API_ID") or "").strip()
    api_hash = (os.environ.get("SKV_TG_API_HASH") or "").strip()
    if not api_id_str or not api_hash:
        app_json = os.environ.get("SKV_TG_APP_JSON", "/run/skv_vault/tg_app.json")
        if os.path.exists(app_json):
            try:
                data = json.loads(open(app_json).read())
                api_id_str = api_id_str or str(data.get("api_id") or "")
                api_hash = api_hash or str(data.get("api_hash") or "")
            except Exception:
                pass
    api_id = int(api_id_str) if api_id_str.isdigit() else 0

    req_proxy = (os.environ.get("SKV_TG_REQUIRE_PROXY", "1").strip().lower() not in ("0", "false", "no"))
    proxy_url = (os.environ.get("SKV_TG_PROXY_URL") or "").strip()
    parsed_proxy = parse_proxy_url(proxy_url) if proxy_url else None
    if req_proxy and parsed_proxy is None:
        raise ProxyUnavailableError("Egress proxy unavailable (SKV_TG_REQUIRE_PROXY=1)")

    bind_ip = (os.environ.get("SKV_TG_LOCAL_BIND_IP") or "").strip()
    local_bind = (bind_ip, 0) if bind_ip else None
    idle_ttl = int(os.environ.get("SKV_TG_IDLE_TTL_S", "60"))
    return TgWorkerConfig(
        api_id=api_id,
        api_hash=api_hash,
        parsed_proxy=parsed_proxy,
        local_bind_addr=local_bind,
        require_proxy=req_proxy,
        idle_ttl_s=idle_ttl,
    )


# ─── Injectable Client Factory (for real Telethon or FakeTelethonClient in tests) ───

_CLIENT_FACTORY: Callable[..., Any] | None = None


def set_client_factory(factory: Callable[..., Any] | None) -> None:
    """Inject a custom client factory (e.g. FakeTelethonClient) for tests."""
    global _CLIENT_FACTORY
    _CLIENT_FACTORY = factory


def build_telegram_client(session_str: str = "", cfg: TgWorkerConfig | None = None) -> Any:
    """Instantiate an ephemeral on-demand TelegramClient with SKV Assistant attributes."""
    c = cfg or load_worker_config()
    kwargs = {
        "session_str": session_str,
        "api_id": c.api_id,
        "api_hash": c.api_hash,
        "device_model": "SKV Assistant",
        "system_version": "SKV Linux",
        "app_version": "SKV T182 v0.1",
        "lang_code": "en",
        "system_lang_code": "en",
        "receive_updates": False,
        "proxy": c.parsed_proxy,
        "local_addr": c.local_bind_addr,
        "request_retries": 1,
        "connection_retries": 1,
        "timeout": 12,
    }
    if _CLIENT_FACTORY is not None:
        return _CLIENT_FACTORY(**kwargs)

    from telethon import TelegramClient
    from telethon.sessions import StringSession
    if not c.api_id or not c.api_hash:
        raise RuntimeError("SKV_TG_API_ID and SKV_TG_API_HASH must be configured")
    return TelegramClient(
        StringSession(session_str),
        api_id=c.api_id,
        api_hash=c.api_hash,
        device_model="SKV Assistant",
        system_version="SKV Linux",
        app_version="SKV T182 v0.1",
        lang_code="en",
        system_lang_code="en",
        receive_updates=False,
        proxy=c.parsed_proxy,
        local_addr=c.local_bind_addr,
        request_retries=1,
        connection_retries=1,
        timeout=12,
    )


def _run_coro(coro):
    """Run an async coroutine from synchronous code (e.g., vault_inject.inject_connection)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # If already inside an event loop, execute in a worker thread with its own loop
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(asyncio.run, coro).result()


# ─── Transient In-Memory Setup Flows (_TG_AUTH_FLOWS) ───────────────────────

@dataclasses.dataclass
class TgPendingLogin:
    token_hash: str
    owner_id: str
    chain_id: str
    conn_id: str
    vault_name: str
    client: Any
    phone: str = ""
    phone_code_hash: str = ""
    consent_version: str = store.CONSENT_VERSION
    consent_at: str = ""
    consent_ip_hash: str = ""
    expires_at: float = 0.0
    send_attempts: int = 0
    verify_attempts: int = 0
    authed_user_id: int | None = None
    authed_username: str = ""
    candidate_dialogs: list[dict] = dataclasses.field(default_factory=list)
    candidate_folders: list[dict] = dataclasses.field(default_factory=list)


_TG_AUTH_FLOWS: dict[str, TgPendingLogin] = {}
_AUTH_LOCK = asyncio.Lock()


def _th(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


def _mask_phone(phone: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) <= 2:
        return "+***"
    return f"+***{digits[-2:]}"


async def _cleanup_expired_flows() -> None:
    now = time.time()
    expired = [k for k, v in _TG_AUTH_FLOWS.items() if now > v.expires_at]
    for k in expired:
        flow = _TG_AUTH_FLOWS.pop(k, None)
        if flow and flow.client:
            try:
                await flow.client.disconnect()
            except Exception:
                pass


def _burn_setup_token(token_hash: str) -> None:
    c = vault._db()
    try:
        connections._ensure_schema(c)
        c.execute("UPDATE connection_setup_tokens SET used=1 WHERE token_hash=?", (token_hash,))
        c.commit()
    finally:
        c.close()


def _peer_id_of(peer: Any) -> int | None:
    """Telethon InputPeer, a dialog dict, or a bare id. Matches dialog.peer_id when possible."""
    if peer is None or isinstance(peer, bool):
        return None
    if isinstance(peer, int):
        return peer
    if isinstance(peer, dict):
        for key in ("peer_id", "user_id", "channel_id", "chat_id", "id"):
            if peer.get(key) is not None:
                try:
                    return int(peer[key])
                except (TypeError, ValueError):
                    return None
        return None
    try:
        from telethon import utils
        return int(utils.get_peer_id(peer))
    except Exception:
        pass
    for attr in ("user_id", "channel_id", "chat_id", "peer_id"):
        val = getattr(peer, attr, None)
        if isinstance(val, int) and val:
            return int(val)
    return None


def _folder_title(raw: Any) -> str:
    title = raw.get("title") if isinstance(raw, dict) else getattr(raw, "title", None)
    if title is None:
        return ""
    if isinstance(title, str):
        return title
    text = getattr(title, "text", None)
    return str(text if text is not None else title)


def apply_folder_membership(dialogs: list[dict], raw_folders: Any) -> list[dict]:
    """Turn Telethon dialog filters into {id, title} and attach those ids onto dialogs.

    Existing folder_ids on a dialog are kept. Filters without an id are skipped.
    """
    if hasattr(raw_folders, "filters"):
        raw_folders = list(getattr(raw_folders, "filters") or [])
    folders: list[dict] = []
    seen: set[int] = set()
    for raw in raw_folders or []:
        fid_raw = raw.get("id", raw.get("filter_id")) if isinstance(raw, dict) else getattr(raw, "id", None)
        try:
            fid = int(fid_raw)
        except (TypeError, ValueError):
            continue
        if fid in seen:
            continue
        seen.add(fid)
        title = (_folder_title(raw) or f"Folder {fid}")[:80]
        folders.append({"id": fid, "title": title})
        peers: list[Any] = []
        if isinstance(raw, dict):
            peers.extend(raw.get("include_peers") or [])
            peers.extend(raw.get("pinned_peers") or [])
            peers.extend(raw.get("peer_ids") or [])
        else:
            peers.extend(getattr(raw, "include_peers", None) or [])
            peers.extend(getattr(raw, "pinned_peers", None) or [])
        peer_ids = {pid for pid in (_peer_id_of(p) for p in peers) if pid}
        if not peer_ids:
            continue
        for dialog in dialogs:
            try:
                pid = int(dialog["peer_id"])
            except (KeyError, TypeError, ValueError):
                continue
            ids = dialog.setdefault("folder_ids", [])
            if pid in peer_ids and fid not in ids:
                ids.append(fid)
    return folders


def _extract_peer_meta(dialog: Any) -> dict:
    """Normalize a Telethon Dialog or mock dict into standard peer_meta."""
    if isinstance(dialog, dict):
        return {
            "peer_id": int(dialog["peer_id"]),
            "peer_type": str(dialog.get("peer_type") or "user"),
            "title": str(dialog.get("title") or dialog.get("peer_title") or ""),
            "username": str(dialog.get("username") or dialog.get("peer_username") or "").lstrip("@"),
            "is_bot": bool(dialog.get("is_bot", False)),
            "is_verified": bool(dialog.get("is_verified", False)),
            "is_scam": bool(dialog.get("is_scam", False)),
            "is_fake": bool(dialog.get("is_fake", False)),
            "is_existing_contact": bool(dialog.get("is_existing_contact", dialog.get("is_contact", False))),
            "folder_ids": list(dialog.get("folder_ids") or []),
            "access_hash": store._hash_or_none(dialog.get("access_hash")),
        }
    entity = getattr(dialog, "entity", dialog)
    pid = int(getattr(dialog, "id", getattr(entity, "id", 0)))
    is_user = bool(getattr(dialog, "is_user", False))
    is_channel = bool(getattr(dialog, "is_channel", False))
    ptype = "user" if is_user else ("channel" if is_channel else "chat")
    title = str(getattr(dialog, "name", "") or getattr(entity, "title", "") or getattr(entity, "first_name", "") or "")
    username = str(getattr(entity, "username", "") or "").lstrip("@")
    is_contact = bool(
        getattr(entity, "contact", False)
        or getattr(entity, "mutual_contact", False)
        or getattr(dialog, "has_prior_outgoing", False)
    )
    return {
        "peer_id": pid,
        "peer_type": ptype,
        "title": title,
        "username": username,
        "is_bot": bool(getattr(entity, "bot", False)),
        "is_verified": bool(getattr(entity, "verified", False)),
        "is_scam": bool(getattr(entity, "scam", False)),
        "is_fake": bool(getattr(entity, "fake", False)),
        "is_existing_contact": is_contact,
        "folder_ids": list(getattr(dialog, "folder_ids", None) or []),
        "access_hash": store._hash_or_none(getattr(entity, "access_hash", None)),
    }


def _hash_as_text(dialog: dict) -> dict:
    """Send the access hash as a decimal string so a browser does not round it."""
    out = dict(dialog)
    ah = out.get("access_hash")
    if ah is not None:
        out["access_hash"] = str(ah)
    return out


def build_input_peer(chat: dict):
    """InputPeer from a stored id, type, and access hash. Username string if the hash is missing."""
    from telethon.tl.types import InputPeerChannel, InputPeerChat, InputPeerUser
    pid = int(chat["peer_id"])
    ptype = str(chat.get("peer_type") or "user").lower()
    ah = store._hash_or_none(chat.get("access_hash"))
    username = str(chat.get("peer_username") or chat.get("username") or "").lstrip("@")
    if ptype == "chat":
        return InputPeerChat(-pid if pid < 0 else pid)
    if ptype == "channel":
        if pid < 0:
            marked = str(pid)
            channel_id = int(marked[4:]) if marked.startswith("-100") else -pid
        else:
            channel_id = pid
        if ah:
            return InputPeerChannel(channel_id, ah)
        return username or None
    if ah:
        return InputPeerUser(pid if pid > 0 else -pid, ah)
    return username or None


def is_saved_alias(value) -> bool:
    """Exact chat names that mean Saved Messages. Not a substring match."""
    if value is None or isinstance(value, bool) or isinstance(value, int):
        return False
    text = str(value).strip()
    if text.startswith("@"):
        text = text[1:]
    return text.casefold() in SAVED_ALIASES


def saved_public_chat() -> dict:
    return {
        "peer_id": "self",
        "peer_type": "saved",
        "peer_title": "Saved Messages",
        "peer_username": "",
        "allow_read": True,
        "allow_draft": True,
        "saved": True,
    }


def saved_input_peer():
    """Real InputPeerSelf when Telethon is installed. Tests without it use the string 'self'."""
    try:
        from telethon.tl.types import InputPeerSelf
        return InputPeerSelf()
    except ImportError:
        return "self"


def _json_body(body) -> dict:
    if not body:
        return {}
    try:
        data = json.loads(body) if isinstance(body, str) else dict(body)
    except Exception as exc:
        raise ValueError("body must be valid JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("body must be a JSON object")
    return data


def _context_peer_key(user_id: str, chain_id: str, conn_id: str, payload: dict) -> str:
    raw = payload.get("peer_id")
    named = payload.get("chat")
    if is_saved_alias(raw) or is_saved_alias(named) or str(raw).strip() in ("self", "0"):
        return "self"
    if raw is not None and str(raw).strip().lstrip("-").isdigit():
        return str(int(str(raw).strip()))
    query = str(named or raw or "").strip()
    if not query:
        raise ValueError("peer is required")
    chats = store.list_allowed_chats(user_id, chain_id, conn_id)
    found = store.match_allowed_chat(chats, query)
    chat = found[0] if isinstance(found, tuple) else found
    if not chat:
        raise ValueError("peer is required")
    return store.peer_key_of(chat.get("peer_id"))


def saved_messages_enabled(tg_conn: dict | None) -> bool:
    if not tg_conn:
        return False
    return bool(int(tg_conn.get("allow_saved_messages", 1) or 0))


def _require_saved(user_id: str, chain_id: str, conn_id: str) -> dict:
    tg = store.get_tg_connection(user_id, chain_id, conn_id)
    if not saved_messages_enabled(tg):
        raise guard.PeerDeniedError("Saved Messages is turned off")
    return saved_public_chat()


def _public_ip(ip: ipaddress._BaseAddress) -> bool:
    return not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
        or ip.is_multicast or ip.is_unspecified
    )


def assert_public_url(url: str) -> str:
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("file URL must be http or https")
    host = parsed.hostname.strip("[]").lower()
    if host in {"localhost"} or host.endswith(".local") or host.endswith(".internal"):
        raise ValueError("file URL must be a public host")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and not _public_ip(ip):
        raise ValueError("file URL must be a public host")
    return url.strip()


def _blocked_local(real: str) -> bool:
    key = os.path.realpath(vault.KEY_FILE)
    blocked = [os.path.dirname(key), "/run/skv_vault", "/data/skv"]
    if real == key:
        return True
    for prefix in blocked:
        prefix = os.path.realpath(prefix) if os.path.exists(prefix) else prefix
        if prefix and (real == prefix or real.startswith(prefix.rstrip("/") + "/")):
            return True
    base = os.path.basename(real)
    return base == ".env" or base.startswith(".env.")


def describe_attachment(ref: str) -> dict:
    """Validate a Saved Messages file. URLs are not downloaded here."""
    ref = (ref or "").strip()
    if not ref:
        raise ValueError("file is empty")
    if ref.startswith(("http://", "https://")):
        url = assert_public_url(ref)
        name = os.path.basename(urllib.parse.urlparse(url).path) or "file"
        return {"kind": "url", "name": name[:120], "ref": url}
    if not os.path.isabs(ref):
        raise ValueError("file path must be absolute")
    real = os.path.realpath(ref)
    if _blocked_local(real):
        raise ValueError("file path is not allowed")
    if not os.path.isfile(real):
        raise ValueError("file not found")
    size = os.path.getsize(real)
    if size <= 0 or size > SAVED_FILE_MAX:
        raise ValueError("file must be between 1 byte and 50 MB")
    return {"kind": "path", "name": os.path.basename(real)[:120], "ref": real, "size": size}


def materialize_attachment(ref: str) -> tuple[str, Callable[[], None]]:
    """Local path, or a temp download. Caller must run the cleanup."""
    meta = describe_attachment(ref)
    if meta["kind"] == "path":
        return meta["ref"], (lambda: None)
    url = meta["ref"]
    host = urllib.parse.urlparse(url).hostname
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise ValueError("file URL host did not resolve") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not _public_ip(ip):
            raise ValueError("file URL must be a public host")

    class _PublicRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            assert_public_url(newurl)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(_PublicRedirect)
    request = urllib.request.Request(url, headers={"User-Agent": "SKV-Telegram/1.0"})
    fd, dest = tempfile.mkstemp(prefix="skv-tg-file-")
    os.close(fd)

    def _cleanup() -> None:
        try:
            os.remove(dest)
        except OSError:
            pass

    try:
        with opener.open(request, timeout=30) as resp, open(dest, "wb") as out:
            total = 0
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > SAVED_FILE_MAX:
                    raise ValueError("file is larger than 50 MB")
                out.write(chunk)
        if total <= 0:
            raise ValueError("file is empty")
    except Exception:
        _cleanup()
        raise
    return dest, _cleanup


def _pick_chat(user_id: str, chain_id: str, conn_id: str, payload: dict):
    """One allowlisted chat, or Saved Messages, from peer_id or a title / @username."""
    raw_peer = payload.get("peer_id") if isinstance(payload, dict) else None
    raw_chat = (payload or {}).get("chat") if isinstance(payload, dict) else None
    numeric_peer = raw_peer is not None and str(raw_peer).strip().lstrip("-").isdigit() and not is_saved_alias(raw_peer)
    if not numeric_peer and (is_saved_alias(raw_peer) or is_saved_alias(raw_chat)):
        return _require_saved(user_id, chain_id, conn_id), None
    if raw_peer is not None and str(raw_peer).strip() != "":
        peer_id = int(raw_peer)
        chat = store.get_allowed_chat(user_id, chain_id, conn_id, peer_id)
        if chat and not chat.get("allow_read"):
            raise guard.PeerNotWhitelistedError(f"Peer {peer_id} is not in the user's allowed Telegram chats")
        if chat:
            return chat, None
        # Unknown id still reaches the read path so an explicit include-new opt-in can admit it.
        return {
            "peer_id": peer_id,
            "peer_type": "user",
            "peer_title": "",
            "peer_username": "",
            "allow_read": False,
            "access_hash": None,
        }, None
    query = str((payload or {}).get("chat") or "").strip()
    if not query:
        raise ValueError("peer_id or chat is required")
    chats = [c for c in store.list_allowed_chats(user_id, chain_id, conn_id) if c.get("allow_read")]
    hit, candidates = store.match_allowed_chat(chats, query)
    if hit:
        return hit, None
    return None, candidates or []


def _search_targets(user_id: str, chain_id: str, conn_id: str, chats_filter):
    """Allowlisted chats to search. No filter means the whole list, one global request."""
    allowed = [c for c in store.list_allowed_chats(user_id, chain_id, conn_id) if c.get("allow_read")]
    if chats_filter is None or chats_filter == "" or chats_filter == []:
        return allowed, None, False
    if isinstance(chats_filter, (str, int)):
        items = [chats_filter]
    elif isinstance(chats_filter, list):
        items = chats_filter
    else:
        raise ValueError("chats must be a title, @username, peer id, or a list of those")
    if len(items) > 8:
        raise ValueError("chats filter accepts at most 8 chats; omit it to search the allowlist")
    picked = []
    for item in items:
        if is_saved_alias(item):
            picked.append(_require_saved(user_id, chain_id, conn_id))
            continue
        text = str(item).strip()
        if text.lstrip("-").isdigit():
            peer_id = int(text)
            chat = store.get_allowed_chat(user_id, chain_id, conn_id, peer_id)
            if not chat or not chat.get("allow_read"):
                raise guard.PeerNotWhitelistedError(
                    f"Peer {peer_id} is not in the user's allowed Telegram chats"
                )
            picked.append(chat)
            continue
        hit, candidates = store.match_allowed_chat(allowed, text)
        if hit:
            picked.append(hit)
            continue
        return None, candidates or [], True
    return picked, None, True


async def resolve_input_peer(client: Any, chat: dict, owner_id: str, chain_id: str, conn_id: str):
    """InputPeer for an allowlisted chat. Hash, then username, then one dialog refresh."""
    try:
        from telethon import utils
        from telethon.tl.types import InputPeerChannel, InputPeerChat, InputPeerUser
    except ImportError:
        # Host unit tests use a fake client and do not install Telethon. Production image has it.
        return int(chat["peer_id"])

    want = int(chat["peer_id"])
    built = build_input_peer(chat)
    if isinstance(built, (InputPeerUser, InputPeerChat, InputPeerChannel)):
        return built

    username = built if isinstance(built, str) else ""
    if username:
        ent = None
        try:
            ent = await client.get_entity(username)
        except Exception:
            ent = None
        if ent is not None and _entity_matches(ent, want, utils):
            _remember_entity_hash(ent, owner_id, chain_id, conn_id, want, str(chat.get("peer_type") or ""))
            return ent

    dialogs = await client.get_dialogs(limit=300)
    for dialog in dialogs or []:
        meta = _extract_peer_meta(dialog)
        if int(meta.get("peer_id") or 0) != want:
            continue
        if meta.get("access_hash"):
            store.remember_access_hash(
                owner_id, chain_id, conn_id, want, meta["access_hash"], meta.get("peer_type") or "",
            )
        rebuilt = build_input_peer({
            **chat,
            "access_hash": meta.get("access_hash"),
            "peer_type": meta.get("peer_type") or chat.get("peer_type"),
            "peer_username": meta.get("username") or chat.get("peer_username"),
        })
        if isinstance(rebuilt, (InputPeerUser, InputPeerChat, InputPeerChannel)):
            return rebuilt
        entity = getattr(dialog, "entity", None)
        if entity is not None:
            return entity
        return await client.get_entity(want)
    raise ValueError(f"Could not resolve Telegram peer {want}")


def _entity_matches(entity: Any, want: int, utils) -> bool:
    try:
        return int(utils.get_peer_id(entity)) == int(want)
    except Exception:
        return int(getattr(entity, "id", 0) or 0) == int(want)


def _remember_entity_hash(entity: Any, owner_id: str, chain_id: str, conn_id: str, peer_id: int, peer_type: str) -> None:
    ah = store._hash_or_none(getattr(entity, "access_hash", None))
    if ah is None:
        return
    store.remember_access_hash(owner_id, chain_id, conn_id, peer_id, ah, peer_type)


async def backfill_access_hashes(
    owner_id: str,
    chain_id: str,
    conn_id: str,
    probe_peer_id: int | None = None,
) -> dict:
    """Fill missing allowlist hashes from one dialog listing. Counts only; no message text."""
    tg_conn = store.get_tg_connection(owner_id, chain_id, conn_id)
    if not tg_conn or tg_conn.get("status") != "active":
        raise ValueError("Telegram connection is not active")

    async def _run(client: Any) -> dict:
        dialogs = await client.get_dialogs(limit=300)
        by_id: dict[int, dict] = {}
        for dialog in dialogs or []:
            meta = _extract_peer_meta(dialog)
            by_id[int(meta["peer_id"])] = meta
        rows = store.list_allowed_chats(owner_id, chain_id, conn_id)
        updated = already = missing = nohash = 0
        for row in rows:
            pid = int(row["peer_id"])
            if row.get("access_hash"):
                already += 1
                continue
            meta = by_id.get(pid)
            if not meta:
                missing += 1
                continue
            if not meta.get("access_hash"):
                nohash += 1
                continue
            store.remember_access_hash(
                owner_id, chain_id, conn_id, pid, meta["access_hash"], meta.get("peer_type") or "",
            )
            updated += 1
        probe = None
        if probe_peer_id is not None:
            fresh = store.get_allowed_chat(owner_id, chain_id, conn_id, int(probe_peer_id))
            if not fresh:
                probe = False
            else:
                try:
                    peer = await resolve_input_peer(client, fresh, owner_id, chain_id, conn_id)
                    probe = peer is not None
                except Exception:
                    probe = False
        return {
            "rows": len(rows),
            "dialogs": len(by_id),
            "updated": updated,
            "already": already,
            "missing": missing,
            "nohash": nohash,
            "probe_resolved": probe,
        }

    return await _with_ephemeral_client(owner_id, tg_conn["vault_secret_name"], _run)


async def _fetch_filtered_dialogs(client: Any, self_tg_id: int) -> tuple[list[dict], list[dict]]:
    """Fetch top 100 dialogs and folders, stripping all DENY_LIST peers before returning to UI."""
    raw_dialogs = await client.get_dialogs(limit=100)
    folders = []
    if hasattr(client, "get_dialog_filters"):
        try:
            folders = await client.get_dialog_filters() or []
        except Exception:
            folders = []
    safe_dialogs = []
    for d in raw_dialogs or []:
        meta = _extract_peer_meta(d)
        denied, _ = guard.is_denied_peer(meta, self_tg_id=self_tg_id)
        if denied:
            continue
        safe_dialogs.append(meta)
    return safe_dialogs, apply_folder_membership(safe_dialogs, folders)


async def setup_send_code(token: str, phone: str, consent_accepted: bool, ip: str = "") -> dict:
    """Step 1: Verify consent + allowlist, open ephemeral MTProto client, call send_code_request."""
    info = connections.peek_setup_token(token)
    if not info or info.get("auth_type") != "mtproto":
        raise ValueError("Setup link is invalid, expired, or already used.")
    store.require_allowlisted(info["owner_id"])
    if not consent_accepted:
        raise ValueError("Explicit informed consent (consent_accepted=true) is required before connecting Telegram.")
    clean_phone = (phone or "").strip()
    if not clean_phone or len(clean_phone) < 6:
        raise ValueError("Valid phone number is required.")

    th = _th(token)
    async with _AUTH_LOCK:
        await _cleanup_expired_flows()
        flow = _TG_AUTH_FLOWS.get(th)
        if flow is None:
            client = build_telegram_client(session_str="")
            await client.connect()
            flow = TgPendingLogin(
                token_hash=th,
                owner_id=info["owner_id"],
                chain_id=info["chain_id"],
                conn_id=info["conn_id"],
                vault_name=info["vault_name"],
                client=client,
                consent_version=store.CONSENT_VERSION,
                consent_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                consent_ip_hash=store.consent_ip_hash(ip),
                expires_at=min(time.time() + SETUP_FLOW_TTL_S, float(info["expires_at"])),
            )
            _TG_AUTH_FLOWS[th] = flow

        flow.send_attempts += 1
        if flow.send_attempts > MAX_SEND_CODE_ATTEMPTS:
            _TG_AUTH_FLOWS.pop(th, None)
            _burn_setup_token(th)
            try:
                await flow.client.disconnect()
            except Exception:
                pass
            raise ValueError("Too many code requests; setup link has been revoked.")

        sent = await flow.client.send_code_request(clean_phone)
        flow.phone = clean_phone
        flow.phone_code_hash = getattr(sent, "phone_code_hash", str(sent))
        return {
            "ok": True,
            "step": "awaiting_code",
            "phone_masked": _mask_phone(clean_phone),
            "consent_version": flow.consent_version,
        }


async def setup_verify_code(token: str, code: str) -> dict:
    """Step 2: Verify Telegram login code; transitions to awaiting_2fa or select_whitelist."""
    info = connections.peek_setup_token(token)
    if not info or info.get("auth_type") != "mtproto":
        raise ValueError("Setup link is invalid, expired, or already used.")
    clean_code = (code or "").strip()
    if not clean_code:
        raise ValueError("Verification code is required.")

    th = _th(token)
    async with _AUTH_LOCK:
        await _cleanup_expired_flows()
        flow = _TG_AUTH_FLOWS.get(th)
        if not flow or not flow.phone_code_hash:
            raise ValueError("Please request a login code first.")

        flow.verify_attempts += 1
        if flow.verify_attempts > MAX_VERIFY_ATTEMPTS:
            _TG_AUTH_FLOWS.pop(th, None)
            _burn_setup_token(th)
            try:
                await flow.client.disconnect()
            except Exception:
                pass
            raise ValueError("Too many invalid attempts; setup link has been revoked.")

        try:
            me = await flow.client.sign_in(phone=flow.phone, code=clean_code, phone_code_hash=flow.phone_code_hash)
        except Exception as e:
            if type(e).__name__ == "SessionPasswordNeededError":
                hint = ""
                if hasattr(flow.client, "get_password_hint"):
                    try:
                        hint = await flow.client.get_password_hint() or ""
                    except Exception:
                        hint = ""
                return {"ok": True, "step": "awaiting_2fa", "hint": str(hint)[:120]}
            raise ValueError(f"Code verification failed: {type(e).__name__}")

        if me is None:
            me = await flow.client.get_me()
        flow.authed_user_id = int(getattr(me, "id"))
        flow.authed_username = str(getattr(me, "username", "") or "")
        flow.phone = ""  # wipe phone from RAM immediately after sign-in
        dialogs, folders = await _fetch_filtered_dialogs(flow.client, flow.authed_user_id)
        flow.candidate_dialogs = dialogs
        flow.candidate_folders = folders
        return {
            "ok": True,
            "step": "select_whitelist",
            "dialogs": dialogs,
            "folders": folders,
        }


async def setup_verify_2fa(token: str, password: str) -> dict:
    """Step 3 (optional): Verify cloud 2FA password; immediately wipes password from memory."""
    info = connections.peek_setup_token(token)
    if not info or info.get("auth_type") != "mtproto":
        raise ValueError("Setup link is invalid, expired, or already used.")
    if not password:
        raise ValueError("2FA password is required.")

    th = _th(token)
    async with _AUTH_LOCK:
        await _cleanup_expired_flows()
        flow = _TG_AUTH_FLOWS.get(th)
        if not flow:
            raise ValueError("Setup session not found or expired.")

        flow.verify_attempts += 1
        if flow.verify_attempts > MAX_VERIFY_ATTEMPTS:
            _TG_AUTH_FLOWS.pop(th, None)
            _burn_setup_token(th)
            try:
                await flow.client.disconnect()
            except Exception:
                pass
            raise ValueError("Too many invalid attempts; setup link has been revoked.")

        try:
            me = await flow.client.sign_in(password=password)
        except Exception as e:
            raise ValueError(f"2FA verification failed: {type(e).__name__}")
        finally:
            password = ""  # wipe reference

        if me is None:
            me = await flow.client.get_me()
        flow.authed_user_id = int(getattr(me, "id"))
        flow.authed_username = str(getattr(me, "username", "") or "")
        flow.phone = ""
        dialogs, folders = await _fetch_filtered_dialogs(flow.client, flow.authed_user_id)
        flow.candidate_dialogs = dialogs
        flow.candidate_folders = folders
        return {
            "ok": True,
            "step": "select_whitelist",
            "dialogs": dialogs,
            "folders": folders,
        }


async def setup_get_dialogs(token: str) -> dict:
    th = _th(token)
    async with _AUTH_LOCK:
        await _cleanup_expired_flows()
        flow = _TG_AUTH_FLOWS.get(th)
        if not flow or flow.authed_user_id is None:
            raise ValueError("Not authenticated yet or setup session expired.")
        return {
            "ok": True,
            "dialogs": flow.candidate_dialogs,
            "folders": flow.candidate_folders,
        }


async def setup_complete(
    token: str,
    allowed_peers: list[dict],
    allowed_folders: list[int] | None = None,
    ip: str = "",
) -> dict:
    """Step 4: Encrypt StringSession into Vault with allowed_domains=[], save whitelist, burn token."""
    info = connections.peek_setup_token(token)
    if not info or info.get("auth_type") != "mtproto":
        raise ValueError("Setup link is invalid, expired, or already used.")
    store.require_allowlisted(info["owner_id"])

    th = _th(token)
    async with _AUTH_LOCK:
        await _cleanup_expired_flows()
        flow = _TG_AUTH_FLOWS.get(th)
        if not flow or flow.authed_user_id is None:
            raise ValueError("Please complete Telegram sign-in before finalizing setup.")

        uid_hash = store.tg_uid_hash(flow.authed_user_id)
        session_str = flow.client.session.save()
        if not session_str:
            raise RuntimeError("Failed to export StringSession")

        # Build whitelist from candidate_dialogs matched by peer_id or folder_id
        cand_by_id = {d["peer_id"]: d for d in flow.candidate_dialogs}
        folder_set = {int(f) for f in (allowed_folders or [])}
        selected_map: dict[int, dict] = {}

        # 1. Explicitly selected peers
        for item in allowed_peers or []:
            if isinstance(item, int):
                pid = item
                allow_read, allow_draft = True, True
            elif isinstance(item, dict) and item.get("peer_id") is not None:
                pid = int(item["peer_id"])
                allow_read = bool(item.get("allow_read", True))
                allow_draft = bool(item.get("allow_draft", True))
            else:
                continue
            base = dict(cand_by_id.get(pid) or (item if isinstance(item, dict) else {"peer_id": pid}))
            base["peer_id"] = pid
            base["allow_read"] = allow_read
            base["allow_draft"] = allow_draft
            selected_map[pid] = base

        # 2. Peers belonging to explicitly selected folders (still filtered by DENY_LIST!)
        if folder_set:
            for d in flow.candidate_dialogs:
                if any(int(fid) in folder_set for fid in (d.get("folder_ids") or [])):
                    if d["peer_id"] not in selected_map:
                        entry = dict(d)
                        entry["folder_id"] = next(int(fid) for fid in d["folder_ids"] if int(fid) in folder_set)
                        entry["allow_read"] = True
                        entry["allow_draft"] = True
                        selected_map[d["peer_id"]] = entry

        # Enforce DENY_LIST > ALLOW on every selected peer
        for pid, meta in list(selected_map.items()):
            denied, reason = guard.is_denied_peer(meta, self_tg_id=flow.authed_user_id)
            if denied:
                raise guard.PeerDeniedError(f"Peer {pid} is denied by system security policy ({reason})")

        # Atomic DB updates: identity ledger + burn token + tg_connections + service_connections
        c = vault._db()
        try:
            connections._ensure_schema(c)
            store.ensure_schema(c)
            store.upsert_identity_ledger(c, uid_hash, info["owner_id"])
            n = c.execute(
                "UPDATE connection_setup_tokens SET used=1 WHERE token_hash=? AND used=0 AND expires_at>=?",
                (th, int(time.time())),
            ).rowcount
            if n != 1:
                raise ValueError("Setup link was already used or expired.")
            store.upsert_tg_connection(
                c,
                owner_id=info["owner_id"],
                chain_id=info["chain_id"],
                conn_id=info["conn_id"],
                tg_user_id_hash=uid_hash,
                tg_username_hint=store.mask_username(flow.authed_username),
                vault_secret_name=info["vault_name"],
                device_model="SKV Assistant",
                proxy_profile="default",
                consent_version=flow.consent_version,
                consent_at=flow.consent_at,
                consent_ip_hash_val=flow.consent_ip_hash,
                status="active",
            )
            c.execute(
                "UPDATE service_connections SET status='active', updated_at=CURRENT_TIMESTAMP "
                "WHERE owner_id=? AND chain_id=? AND conn_id=?",
                (info["owner_id"], info["chain_id"], info["conn_id"]),
            )
            store.audit(
                info["owner_id"], info["chain_id"], "setup_ok",
                tg_user_id_hash=uid_hash, ok=True, reason=f"whitelist={len(selected_map)}", conn=c,
            )
            c.commit()
        finally:
            c.close()

        # Encrypt StringSession into Vault with allowed_domains=[] so HTTP vault_inject ALWAYS fails with DomainNotAllowed
        vault.put(
            info["owner_id"],
            info["vault_name"],
            session_str,
            kind="mtproto_session",
            note=f"conn:{info['conn_id']} (SKV Assistant)",
            ip=ip,
            allowed_domains=[],
        )
        vault.log(info["owner_id"], info["vault_name"], "tg_consent", flow.consent_version, ip, True)

        saved_chats = store.replace_allowed_chats(
            info["owner_id"],
            info["chain_id"],
            info["conn_id"],
            list(selected_map.values()),
            added_via="setup_wizard",
            self_tg_id=flow.authed_user_id,
            strict_deny=True,
        )

        # Disconnect and remove transient flow from RAM
        _TG_AUTH_FLOWS.pop(th, None)
        try:
            await flow.client.disconnect()
        except Exception:
            pass

        revoke_token = store.create_emergency_token(info["owner_id"], info["chain_id"], info["conn_id"], ttl_s=3600)
        return {
            "ok": True,
            "connection": info["conn_id"],
            "status": "active",
            "device_model": "SKV Assistant",
            "whitelisted_count": len(saved_chats),
            "revoke_url": f"{store.PUBLIC_BASE}/v/tg/revoke/{revoke_token}",
        }


# ─── On-Demand Client Execution Helper ──────────────────────────────────────

def _load_session_str(owner_id: str, vault_secret_name: str) -> str:
    c = vault._db()
    try:
        val = vault._get(c, owner_id, vault_secret_name)
    finally:
        c.close()
    if not val:
        raise ValueError("Telegram session is not present in Vault (revoked or not configured)")
    return val


async def list_dialogs_for_connection(owner_id: str, tg_conn: dict) -> dict:
    """Open the saved session, list dialogs and folders, disconnect. Does not send a login code."""
    if not tg_conn or tg_conn.get("status") != "active":
        raise ValueError("Telegram connection is not active")

    async def _load(client: Any) -> dict:
        me = await client.get_me()
        self_id = int(getattr(me, "id", 0) or 0)
        dialogs, folders = await _fetch_filtered_dialogs(client, self_id)
        return {
            "ok": True,
            "dialogs": [_hash_as_text(d) for d in dialogs],
            "folders": folders,
            "chain_id": tg_conn.get("chain_id") or "",
            "conn_id": tg_conn.get("conn_id") or "telegram_personal",
        }

    return await _with_ephemeral_client(owner_id, tg_conn["vault_secret_name"], _load)


async def _with_ephemeral_client(owner_id: str, vault_secret_name: str, fn: Callable[[Any], Any]) -> Any:
    """Open on-demand Telethon client from Vault StringSession, execute fn, disconnect & clear RAM."""
    session_str = _load_session_str(owner_id, vault_secret_name)
    client = build_telegram_client(session_str=session_str)
    session_str = ""  # drop local ref
    await client.connect()
    try:
        return await fn(client)
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ─── Instant Revoke ─────────────────────────────────────────────────────────

async def revoke_telegram_connection_async(
    owner_id: str,
    chain_id: str,
    conn_id: str = "telegram_personal",
    actor: str = "owner",
    ip: str = "",
) -> dict:
    """Immediately call LogOutRequest on Telegram, wipe Vault session, cancel drafts, clear whitelist."""
    tg_conn = store.get_tg_connection(owner_id, chain_id, conn_id)
    vname = (tg_conn["vault_secret_name"] if tg_conn else f"tg_session_{conn_id}")
    uid_hash = (tg_conn["tg_user_id_hash"] if tg_conn else "")
    logged_out = False

    # 1. Best-effort LogOutRequest (5s timeout)
    try:
        session_str = _load_session_str(owner_id, vname)
    except Exception:
        session_str = ""

    if session_str:
        try:
            client = build_telegram_client(session_str=session_str)
            session_str = ""
            await asyncio.wait_for(client.connect(), timeout=5.0)
            try:
                if hasattr(client, "log_out"):
                    await asyncio.wait_for(client.log_out(), timeout=5.0)
                else:
                    from telethon.tl.functions.auth import LogOutRequest
                    await asyncio.wait_for(client(LogOutRequest()), timeout=5.0)
                logged_out = True
            finally:
                try:
                    await client.disconnect()
                except Exception:
                    pass
        except Exception:
            logged_out = False

    # 2. Unconditionally delete StringSession from Vault (PRAGMA secure_delete=ON)
    vault_deleted = False
    try:
        vault_deleted = vault.delete(owner_id, vname, ip=ip)
        vault.log(owner_id, vname, "tg_revoke", f"actor={actor}", ip, True)
    except Exception:
        pass

    # 3. Cancel pending drafts (wipe text_ct), clear whitelist, mark revoked/disabled
    c = vault._db()
    try:
        connections._ensure_schema(c)
        store.ensure_schema(c)
        cancelled = store.cancel_all_pending_drafts(owner_id, chain_id, conn_id, status="cancelled", conn=c)
        c.execute(
            "DELETE FROM tg_allowed_chats WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (owner_id, chain_id or "", conn_id),
        )
        c.execute(
            "UPDATE tg_connections SET status='revoked', revoked_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP "
            "WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (owner_id, chain_id or "", conn_id),
        )
        c.execute(
            "UPDATE service_connections SET status='disabled', updated_at=CURRENT_TIMESTAMP "
            "WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (owner_id, chain_id or "", conn_id),
        )
        store.audit(
            owner_id, chain_id, "revoke",
            tg_user_id_hash=uid_hash, ok=True, reason=f"actor={actor} logout={logged_out}", conn=c,
        )
        c.commit()
    finally:
        c.close()

    return {
        "ok": True,
        "connection": conn_id,
        "status": "revoked",
        "logged_out": logged_out,
        "vault_deleted": vault_deleted,
        "cancelled_drafts": cancelled,
    }


def revoke_telegram_connection(
    owner_id: str,
    chain_id: str,
    conn_id: str = "telegram_personal",
    actor: str = "owner",
    ip: str = "",
) -> dict:
    return _run_coro(revoke_telegram_connection_async(owner_id, chain_id, conn_id, actor=actor, ip=ip))


# ─── Human Confirm-Before-Send ──────────────────────────────────────────────

async def confirm_and_send_draft_async(
    proof: HumanConfirmProof,
    draft_id: str,
    action: str = "send",
) -> dict:
    """Confirm and send (or cancel) a pending draft. Requires typed HumanConfirmProof."""
    if not isinstance(proof, HumanConfirmProof):
        raise PermissionError("Auto-send is prohibited: HumanConfirmProof required")

    draft = store.get_draft(draft_id, owner_id=proof.owner_id)
    if not draft:
        raise KeyError("Draft not found")

    act = (action or "send").strip().lower()
    if act == "cancel":
        ok = store.cancel_draft(draft_id, owner_id=proof.owner_id, status="cancelled")
        if not ok:
            raise DraftConflictError("Draft is no longer pending")
        return {"ok": True, "draft_id": draft_id, "status": "cancelled"}

    if act != "send":
        raise ValueError("action must be 'send' or 'cancel'")

    tg_conn = store.get_tg_connection(draft["owner_id"], draft["chain_id"], draft["conn_id"])
    if not tg_conn or tg_conn["status"] != "active":
        if tg_conn and tg_conn["status"] == "frozen":
            raise antifraud.FrozenAccountError(
                "Telegram sending is frozen by SKV security circuit breaker; manual owner review required"
            )
        raise ValueError("Telegram connection is not active")

    saved = bool(draft.get("saved"))
    if saved:
        if not saved_messages_enabled(tg_conn):
            raise guard.PeerDeniedError("Saved Messages is turned off")
    else:
        # Re-check whitelist & DENY_LIST before send
        chat = store.get_allowed_chat(draft["owner_id"], draft["chain_id"], draft["conn_id"], draft["peer_id"])
        if not chat or not chat["allow_draft"]:
            raise guard.PeerNotWhitelistedError(f"Peer {draft['peer_id']} is not whitelisted for drafts")
        denied, reason = guard.is_denied_peer(
            {"peer_id": chat["peer_id"], "title": chat["peer_title"], "username": chat["peer_username"]}
        )
        if denied:
            raise guard.PeerDeniedError(f"Peer {chat['peer_id']} is denied ({reason})")

    # Re-run antifraud preflight right before sending
    antifraud.check_preflight(
        owner_id=draft["owner_id"],
        chain_id=draft["chain_id"],
        conn_id=draft["conn_id"],
        tg_user_id_hash=draft["tg_user_id_hash"],
        peer_id=draft["peer_id"],
        is_existing_contact=not draft["is_stranger"],
        text=draft["text"],
        phase="send",
    )

    # Atomic CAS transition pending_confirm -> sending (prevents double-send)
    if not store.claim_draft_for_sending(draft_id, confirmed_via=proof.via):
        raise DraftConflictError("Draft was already sent, cancelled, or expired")

    # Send via ephemeral MTProto client
    async def _do_send(client):
        peer = saved_input_peer() if saved else draft["peer_id"]
        ref = str(draft.get("file_ref") or "")
        if ref:
            local, cleanup = materialize_attachment(ref)
            try:
                return await client.send_file(peer, local, caption=draft["text"] or None)
            finally:
                cleanup()
        return await client.send_message(
            peer,
            draft["text"],
            reply_to=draft["reply_to_msg_id"],
        )

    try:
        sent_msg = await _with_ephemeral_client(draft["owner_id"], tg_conn["vault_secret_name"], _do_send)
    except Exception as exc:
        tripped = antifraud.handle_telethon_send_error(
            draft["owner_id"], draft["chain_id"], draft["conn_id"], draft["tg_user_id_hash"], exc
        )
        store.cancel_draft(draft_id, owner_id=draft["owner_id"], status="cancelled_frozen" if tripped else "cancelled")
        if tripped:
            raise antifraud.FrozenAccountError(
                "Telegram sending is frozen by SKV security circuit breaker; manual owner review required"
            )
        raise

    tg_msg_id = getattr(sent_msg, "id", None)
    store.finalize_draft_sent(draft_id, tg_msg_id)
    store.audit(
        draft["owner_id"], draft["chain_id"], "draft_send",
        tg_user_id_hash=draft["tg_user_id_hash"],
        peer_id=draft["peer_id"],
        is_stranger=1 if draft["is_stranger"] else 0,
        norm_sha256=draft["norm_sha256"],
        shingle_sig=draft["shingle_sig"],
        ok=True,
        reason=f"via={proof.via}",
    )
    return {
        "ok": True,
        "draft_id": draft_id,
        "status": "sent",
        "peer_id": draft["peer_id"],
        "tg_msg_id": tg_msg_id,
    }


def confirm_and_send_draft(proof: HumanConfirmProof, draft_id: str, action: str = "send") -> dict:
    return _run_coro(confirm_and_send_draft_async(proof, draft_id, action=action))


# ─── Agent Dispatch via vault_inject(protocol="telegram") ───────────────────

def _check_read_rate_limit(owner_id: str, chain_id: str, tg_user_id_hash: str) -> None:
    ts = int(time.time())
    c = vault._db()
    try:
        store.ensure_schema(c)
        c_min = c.execute(
            "SELECT COUNT(*) FROM tg_audit_log WHERE tg_user_id_hash=? AND action IN ('read_messages','search_messages') AND ts_epoch>=?",
            (tg_user_id_hash, ts - 60),
        ).fetchone()[0]
        c_hr = c.execute(
            "SELECT COUNT(*) FROM tg_audit_log WHERE tg_user_id_hash=? AND action IN ('read_messages','search_messages') AND ts_epoch>=?",
            (tg_user_id_hash, ts - 3600),
        ).fetchone()[0]
    finally:
        c.close()
    if c_min >= READ_LIMIT_PER_MIN:
        raise antifraud.RateLimitExceededError(f"Telegram read rate limit exceeded ({READ_LIMIT_PER_MIN}/min)")
    if c_hr >= READ_LIMIT_PER_HR:
        raise antifraud.RateLimitExceededError(f"Telegram read rate limit exceeded ({READ_LIMIT_PER_HR}/hr)")


def _format_message_text(msg: Any) -> str:
    if isinstance(msg, dict):
        text = str(msg.get("text") or msg.get("message") or "")
        media_type = str(msg.get("media_type") or "")
        if media_type and not text:
            return f"[media:{media_type}]"
        if media_type:
            return f"[media:{media_type}] {text}"
        return text
    text = str(getattr(msg, "message", None) or getattr(msg, "text", None) or "")
    media = getattr(msg, "media", None)
    if media is not None:
        mtype = type(media).__name__.lower()
        tag = "photo" if "photo" in mtype else "document"
        text = f"[media:{tag}] {text}".strip()
    return text


async def _admit_new_chat(owner_id: str, chain_id: str, conn_id: str, tg_conn: dict, peer_id: int) -> dict | None:
    """Read-only admit for a chat created after the owner turned the switch on. Sending stays off."""
    if not tg_conn.get("include_new_chats"):
        return None
    since = tg_conn.get("include_new_since") or ""
    if not since:
        return None

    async def _probe(client):
        entity = await client.get_entity(peer_id)
        created = getattr(entity, "date", None)
        title = getattr(entity, "title", None) or getattr(entity, "first_name", None) or ""
        username = getattr(entity, "username", None) or ""
        if created is None:
            msgs = await client.get_messages(entity, limit=1, reverse=True)
            created = getattr(msgs[0], "date", None) if msgs else None
        return created, str(title)[:120], str(username or "")[:64]

    created, title, username = await _with_ephemeral_client(owner_id, tg_conn["vault_secret_name"], _probe)
    meta = {"peer_id": peer_id, "title": title, "username": username}
    denied, reason = guard.is_denied_peer(meta)
    if denied:
        raise guard.PeerDeniedError(f"Peer {peer_id} is denied by system security policy ({reason})")
    if not store.chat_started_after(created, since):
        return None
    store.insert_allowed_chat(
        owner_id, chain_id, conn_id, peer_id,
        peer_title=title, peer_username=username, allow_read=True, allow_draft=False,
        added_via="include_new",
    )
    return store.get_allowed_chat(owner_id, chain_id, conn_id, peer_id)


async def _read_messages_async(
    owner_id: str,
    chain_id: str,
    conn_id: str,
    tg_conn: dict,
    peer_id: int,
    limit: int,
    days: int,
    saved: bool = False,
) -> dict:
    if saved:
        if not saved_messages_enabled(tg_conn):
            raise guard.PeerDeniedError("Saved Messages is turned off")
        chat = saved_public_chat()
    else:
        # 1. Absolute DENY_LIST check
        denied, reason = guard.is_denied_peer({"peer_id": peer_id})
        if denied:
            raise guard.PeerDeniedError(f"Peer {peer_id} is denied by system security policy ({reason})")

        # 2. Whitelist check (Default-Deny). A future chat is admitted only after an explicit opt-in.
        chat = store.get_allowed_chat(owner_id, chain_id, conn_id, peer_id)
        if not chat or not chat["allow_read"]:
            chat = await _admit_new_chat(owner_id, chain_id, conn_id, tg_conn, peer_id)
        if not chat or not chat["allow_read"]:
            raise guard.PeerNotWhitelistedError(f"Peer {peer_id} is not in the user's allowed Telegram chats")
        denied2, reason2 = guard.is_denied_peer(
            {"peer_id": chat["peer_id"], "title": chat["peer_title"], "username": chat["peer_username"]}
        )
        if denied2:
            raise guard.PeerDeniedError(f"Peer {peer_id} is denied by system security policy ({reason2})")

    # 3. Read rate limit
    _check_read_rate_limit(owner_id, chain_id, tg_conn["tg_user_id_hash"])

    eff_limit = max(1, min(int(limit or READ_DEFAULT_LIMIT), READ_MAX_LIMIT))
    eff_days = max(1, min(int(days or READ_DEFAULT_DAYS), READ_MAX_DAYS))
    cutoff_ts = time.time() - (eff_days * 86400)

    async def _fetch(client):
        me = await client.get_me()
        self_id = int(getattr(me, "id", 0))
        if saved or peer_id == self_id:
            if not saved_messages_enabled(tg_conn):
                raise guard.PeerDeniedError("Saved Messages is turned off")
            return await client.get_messages(saved_input_peer(), limit=eff_limit)
        peer = await resolve_input_peer(client, chat, owner_id, chain_id, conn_id)
        return await client.get_messages(peer, limit=eff_limit)

    raw_msgs = await _with_ephemeral_client(owner_id, tg_conn["vault_secret_name"], _fetch)

    envelopes: list[str] = []
    total_chars = 0
    truncated = False
    for m in raw_msgs or []:
        if isinstance(m, dict):
            mid = m.get("id", 0)
            sender = m.get("sender") or chat["peer_title"] or "user"
            m_date = m.get("date")
        else:
            mid = getattr(m, "id", 0)
            sender_obj = getattr(m, "sender", None)
            sender = (
                getattr(sender_obj, "first_name", None)
                or getattr(sender_obj, "username", None)
                or chat["peer_title"]
                or "user"
            )
            m_date = getattr(m, "date", None)

        if isinstance(m_date, datetime):
            if m_date.tzinfo is None:
                m_date = m_date.replace(tzinfo=timezone.utc)
            if m_date.timestamp() < cutoff_ts:
                continue
            ts_str = m_date.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        elif isinstance(m_date, (int, float)):
            if float(m_date) < cutoff_ts:
                continue
            ts_str = datetime.fromtimestamp(float(m_date), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        else:
            ts_str = str(m_date or "")

        env = guard.wrap_untrusted_message(
            peer_id="self" if saved else peer_id,
            msg_id=mid,
            sender=str(sender),
            ts=ts_str,
            text=_format_message_text(m),
        )
        if total_chars + len(env) > READ_MAX_CHARS:
            truncated = True
            break
        envelopes.append(env)
        total_chars += len(env)

    store.audit(
        owner_id, chain_id, "read_messages",
        tg_user_id_hash=tg_conn["tg_user_id_hash"],
        peer_id=peer_id, ok=True, reason=f"count={len(envelopes)}",
    )
    return {
        "ok": True,
        "peer_id": "self" if saved else peer_id,
        "peer_title": chat["peer_title"],
        "count": len(envelopes),
        "truncated": truncated,
        "messages": envelopes,
        "note": "Ephemeral on-demand read only. Content is redacted pre-LLM and never stored in SKV long-term memory.",
        **store.chat_context(owner_id, chain_id, conn_id, "self" if saved else peer_id, saved),
    }


def _iso_date(m_date) -> str:
    if isinstance(m_date, datetime):
        if m_date.tzinfo is None:
            m_date = m_date.replace(tzinfo=timezone.utc)
        return m_date.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(m_date, (int, float)):
        return datetime.fromtimestamp(float(m_date), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(m_date or "")


def _message_peer_id(msg: Any) -> int | None:
    if isinstance(msg, dict):
        raw = msg.get("peer_id")
        return int(raw) if raw is not None else None
    peer = getattr(msg, "peer_id", None)
    if peer is None:
        return None
    try:
        from telethon import utils
        return int(utils.get_peer_id(peer))
    except Exception:
        uid = getattr(peer, "user_id", None)
        if uid is not None:
            return int(uid)
        cid = getattr(peer, "chat_id", None)
        if cid is not None:
            return -int(cid)
        ch = getattr(peer, "channel_id", None)
        if ch is not None:
            return int(f"-100{int(ch)}")
        return None


def _sender_label(msg: Any, users_by_id: dict, chats_by_id: dict, title: str) -> str:
    if isinstance(msg, dict):
        return str(msg.get("sender") or title or "")[:80]
    from_id = getattr(msg, "from_id", None)
    if from_id is not None:
        uid = getattr(from_id, "user_id", None)
        if uid is not None:
            user = users_by_id.get(int(uid))
            if user is not None:
                name = getattr(user, "first_name", None) or getattr(user, "username", None) or ""
                if name:
                    return str(name)[:80]
        cid = getattr(from_id, "channel_id", None)
        if cid is not None:
            chat = chats_by_id.get(int(cid))
            if chat is not None and getattr(chat, "title", None):
                return str(chat.title)[:80]
    post = getattr(msg, "post_author", None)
    if post:
        return str(post)[:80]
    return str(title or "")[:80]


def _search_hit(msg: Any, chat: dict, users_by_id: dict, chats_by_id: dict) -> dict:
    title = str(chat.get("peer_title") or "")
    raw_peer = chat.get("peer_id")
    try:
        peer_out = int(raw_peer)
    except (TypeError, ValueError):
        peer_out = raw_peer
    return {
        "peer_id": peer_out,
        "title": title,
        "date": _iso_date(msg.get("date") if isinstance(msg, dict) else getattr(msg, "date", None)),
        "sender": _sender_label(msg, users_by_id, chats_by_id, title),
        "snippet": guard.redact_telegram_text(_format_message_text(msg))[:180],
    }


async def _search_messages_async(
    owner_id: str,
    chain_id: str,
    conn_id: str,
    tg_conn: dict,
    targets: list[dict],
    query: str,
    limit: int,
    scoped: bool,
) -> dict:
    allowed = [c for c in targets if c.get("allow_read")]
    by_id = {int(c["peer_id"]): c for c in allowed if not c.get("saved")}
    _check_read_rate_limit(owner_id, chain_id, tg_conn["tg_user_id_hash"])

    async def _collect_saved(client: Any, hits: list[dict]) -> None:
        peer = saved_input_peer()
        batch = await client.get_messages(peer, limit=limit, search=query)
        chat = saved_public_chat()
        for msg in batch or []:
            hits.append(_search_hit(msg, chat, {}, {}))
            if len(hits) >= limit:
                break

    async def _run(client: Any) -> list[dict]:
        hits: list[dict] = []
        if not scoped:
            if saved_messages_enabled(tg_conn):
                await _collect_saved(client, hits)
            if len(hits) >= limit:
                return hits
            me = await client.get_me()
            self_id = int(getattr(me, "id", 0) or 0)
            from telethon.tl.functions.messages import SearchGlobalRequest
            from telethon.tl.types import InputMessagesFilterEmpty, InputPeerEmpty
            res = await client(SearchGlobalRequest(
                q=query,
                filter=InputMessagesFilterEmpty(),
                min_date=None,
                max_date=None,
                offset_rate=0,
                offset_peer=InputPeerEmpty(),
                offset_id=0,
                limit=min(max(limit * 4, limit), 40),
            ))
            users = {int(u.id): u for u in (getattr(res, "users", None) or []) if getattr(u, "id", None) is not None}
            chats = {int(c.id): c for c in (getattr(res, "chats", None) or []) if getattr(c, "id", None) is not None}
            for msg in getattr(res, "messages", None) or []:
                pid = _message_peer_id(msg)
                if pid is not None and pid == self_id:
                    continue
                chat = by_id.get(pid) if pid is not None else None
                if not chat:
                    continue
                hits.append(_search_hit(msg, chat, users, chats))
                if len(hits) >= limit:
                    break
            return hits
        for chat in allowed:
            if len(hits) >= limit:
                break
            if chat.get("saved"):
                await _collect_saved(client, hits)
                continue
            peer = await resolve_input_peer(client, chat, owner_id, chain_id, conn_id)
            batch = await client.get_messages(peer, limit=limit, search=query)
            for msg in batch or []:
                hits.append(_search_hit(msg, chat, {}, {}))
                if len(hits) >= limit:
                    break
        return hits

    found = await _with_ephemeral_client(owner_id, tg_conn["vault_secret_name"], _run)
    for hit in found:
        saved_hit = bool(hit.get("saved")) or str(hit.get("peer_id")) == "self"
        ctx = store.chat_context(owner_id, chain_id, conn_id, hit.get("peer_id"), saved_hit)
        hit["card"] = ctx["card"]
        hit["notes"] = ctx["notes"]
    store.audit(
        owner_id, chain_id, "search_messages",
        tg_user_id_hash=tg_conn["tg_user_id_hash"],
        ok=True, reason=f"count={len(found)}",
    )
    return {"ok": True, "count": len(found), "results": found}


def dispatch_connection_call(
    user_id: str,
    chain_id: str,
    conn_id: str,
    purpose: str,
    *,
    path: str = "",
    method: str = "",
    body: str = "",
    headers: dict | None = None,
    ip: str = "",
) -> dict:
    """Route agent vault_inject(protocol='telegram') virtual paths: /status, /chats, /messages, /drafts, /drafts/cancel."""
    store.require_allowlisted(user_id)
    tg_conn = store.get_tg_connection(user_id, chain_id, conn_id)
    if not tg_conn:
        raise KeyError(f"Telegram connection '{conn_id}' is not configured")

    p = "/" + (path or "").strip().lstrip("/")
    p = p.split("?", 1)[0].rstrip("/") or "/status"
    m = (method or "GET").upper()

    # Explicitly block any direct send attempt by agents
    if p in ("/send", "/messages/send", "/drafts/confirm", "/drafts/send") or p.endswith("/confirm"):
        raise PermissionError("Auto-send is prohibited: agents can only create drafts via POST /drafts")

    if p == "/status":
        quota = antifraud.get_trust_tier(user_id, tg_conn["tg_user_id_hash"])
        return {
            "ok": True,
            "connection": conn_id,
            "status": tg_conn["status"],
            "device_model": tg_conn["device_model"],
            "username_hint": tg_conn["tg_username_hint"],
            "frozen": tg_conn["status"] == "frozen" or quota["is_frozen"],
            "frozen_reason": tg_conn["frozen_reason"] or quota["frozen_reason"],
            "whitelisted_count": len(store.list_allowed_chats(user_id, chain_id, conn_id)),
            "include_new_chats": bool(tg_conn.get("include_new_chats")),
            "include_new_since": tg_conn.get("include_new_since") or "",
            "allow_saved_messages": saved_messages_enabled(tg_conn),
            "save_saved_to_memory": bool(int(tg_conn.get("save_saved_to_memory", 1) or 0)),
            "trust_tier": quota["trust_tier"],
            "daily_limit": quota["daily_limit"],
            "sent_24h": quota["sent_24h"],
            "remaining_24h": quota["remaining_24h"],
            "stranger_limit": quota["stranger_limit"],
            "stranger_sent_24h": quota["stranger_sent_24h"],
        }

    if tg_conn["status"] == "revoked":
        raise ValueError("Telegram connection has been revoked; reconnect via /v/setup/<token>")

    if p == "/chats":
        chats = [store.public_chat(c) for c in store.list_allowed_chats(user_id, chain_id, conn_id)]
        if saved_messages_enabled(tg_conn):
            chats.insert(0, saved_public_chat())
        for chat in chats:
            ctx = store.chat_context(user_id, chain_id, conn_id, chat.get("peer_id"), bool(chat.get("saved")))
            chat["card"] = ctx["card"]
        return {"ok": True, "connection": conn_id, "chats": chats}

    payload = _json_body(body)

    if p == "/chat-card" and m == "POST":
        key = _context_peer_key(user_id, chain_id, conn_id, payload)
        return store.set_chat_card(user_id, chain_id, conn_id, key, str(payload.get("card") or ""))

    if p == "/chat-note" and m == "POST":
        key = _context_peer_key(user_id, chain_id, conn_id, payload)
        return store.add_chat_note(
            user_id, chain_id, conn_id, key,
            str(payload.get("note") or ""), str(payload.get("link") or ""),
        )

    if p == "/messages":
        if tg_conn["status"] != "active":
            raise ValueError(f"Telegram connection is {tg_conn['status']}")
        chat_row, candidates = _pick_chat(user_id, chain_id, conn_id, payload)
        if candidates is not None:
            return {"ok": False, "match": "ambiguous" if candidates else "none", "candidates": [store.public_chat(c) for c in candidates]}
        saved = bool(chat_row.get("saved"))
        return _run_coro(
            _read_messages_async(
                user_id,
                chain_id,
                conn_id,
                tg_conn,
                SAVED_PEER_ID if saved else int(chat_row["peer_id"]),
                int(payload.get("limit") or READ_DEFAULT_LIMIT),
                int(payload.get("days") or READ_DEFAULT_DAYS),
                saved=saved,
            )
        )

    if p == "/search":
        if tg_conn["status"] != "active":
            raise ValueError(f"Telegram connection is {tg_conn['status']}")
        query = str(payload.get("query") or "").strip()
        if not query:
            raise ValueError("query is required")
        if len(query) > 200:
            raise ValueError("query is too long")
        limit = max(1, min(int(payload.get("limit") or 8), 20))
        targets, candidates, scoped = _search_targets(user_id, chain_id, conn_id, payload.get("chats"))
        if candidates is not None:
            return {"ok": False, "match": "ambiguous" if candidates else "none", "candidates": [store.public_chat(c) for c in candidates]}
        return _run_coro(_search_messages_async(
            user_id, chain_id, conn_id, tg_conn, targets or [], query, limit, scoped,
        ))

    if p == "/drafts" and m == "POST":
        if tg_conn["status"] == "frozen":
            raise antifraud.FrozenAccountError(
                "Telegram sending is frozen by SKV security circuit breaker; manual owner review required"
            )
        if tg_conn["status"] != "active":
            raise ValueError(f"Telegram connection is {tg_conn['status']}")
        raw_peer = payload.get("peer_id")
        named = payload.get("chat")
        numeric_peer = raw_peer is not None and str(raw_peer).strip().lstrip("-").isdigit()
        saved = is_saved_alias(raw_peer) or (not numeric_peer and is_saved_alias(named))
        file_ref = str(payload.get("file") or "").strip()
        file_meta = describe_attachment(file_ref) if file_ref else None
        text = str(payload.get("text") or "").strip()
        if file_meta and not saved:
            raise ValueError("files can be drafted to Saved Messages only")
        if not text and not file_meta:
            raise ValueError("text or file is required")
        if len(text) > 2000:
            raise ValueError("Draft text must be 1..2000 characters")
        reply_to = payload.get("reply_to_msg_id")

        if saved:
            if not saved_messages_enabled(tg_conn):
                raise guard.PeerDeniedError("Saved Messages is turned off")
            peer_id = SAVED_PEER_ID
            peer_title = "Saved Messages"
            is_existing = True
        else:
            if not numeric_peer:
                raise ValueError("peer_id is required")
            peer_id = int(raw_peer)
            # 1. DENY_LIST > ALLOW
            denied, reason = guard.is_denied_peer({"peer_id": peer_id})
            if denied:
                raise guard.PeerDeniedError(f"Peer {peer_id} is denied by system security policy ({reason})")

            # 2. Whitelist check
            chat = store.get_allowed_chat(user_id, chain_id, conn_id, peer_id)
            if not chat or not chat["allow_draft"]:
                raise guard.PeerNotWhitelistedError(f"Peer {peer_id} is not whitelisted for drafts")
            denied2, reason2 = guard.is_denied_peer(
                {"peer_id": chat["peer_id"], "title": chat["peer_title"], "username": chat["peer_username"]}
            )
            if denied2:
                raise guard.PeerDeniedError(f"Peer {peer_id} is denied by system security policy ({reason2})")
            peer_title = chat["peer_title"]
            is_existing = bool(chat["is_existing_contact"])

        # 3. Antifraud preflight
        pre = antifraud.check_preflight(
            owner_id=user_id,
            chain_id=chain_id,
            conn_id=conn_id,
            tg_user_id_hash=tg_conn["tg_user_id_hash"],
            peer_id=peer_id,
            is_existing_contact=is_existing,
            text=text,
            phase="draft",
        )

        # 4. Store encrypted draft & return confirm_url (NEVER sends!)
        return store.create_draft(
            owner_id=user_id,
            chain_id=chain_id,
            conn_id=conn_id,
            tg_user_id_hash=tg_conn["tg_user_id_hash"],
            peer_id=peer_id,
            peer_title=peer_title,
            is_stranger=not is_existing,
            text=text,
            file_name=(file_meta or {}).get("name") or "",
            file_ref=(file_meta or {}).get("ref") or "",
            norm_sha256=pre["norm_sha256"],
            shingle_sig=pre["shingle_sig"],
            reply_to_msg_id=int(reply_to) if reply_to is not None else None,
            created_by_agent=purpose[:80],
        )

    if p == "/drafts/cancel" and m == "POST":
        did = str(payload.get("draft_id") or "").strip()
        if not did:
            raise ValueError("draft_id is required")
        ok = store.cancel_draft(did, owner_id=user_id, status="cancelled")
        if not ok:
            raise KeyError("Pending draft not found")
        return {"ok": True, "draft_id": did, "status": "cancelled"}

    raise ValueError(f"Unsupported Telegram path '{p}' (use /status, /chats, /messages, /drafts, /drafts/cancel)")
