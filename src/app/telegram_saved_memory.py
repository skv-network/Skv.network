"""Copy new Saved Messages into the owner's memory line.

The first tick records the newest id and copies nothing. Later ticks copy only
newer ids, oldest first. Other chats are never read. The loop starts with the
API process and does not open Telegram at import time.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
import threading
import time

from app import telegram_store as store

log = logging.getLogger("skv.tg.saved_memory")
INTERVAL_S = 180
MEDIA_KINDS = {"photo", "document", "video", "voice", "audio"}
_KIND_MIME = {
    "photo": "image/jpeg",
    "voice": "audio/ogg",
    "audio": "audio/mpeg",
    "video": "video/mp4",
}
_KIND_NAME = {
    "photo": "photo.jpg",
    "voice": "voice.ogg",
    "audio": "audio.mp3",
    "video": "video.mp4",
}
_started = False


def saved_size_unknown_or_ok(size: int, limit: int) -> bool:
    """Missing or zero size is unknown and may still be fetched. A known size over the cap stays in Telegram."""
    try:
        size = int(size or 0)
        limit = int(limit)
    except (TypeError, ValueError):
        return False
    return size <= 0 or size <= limit


def media_name_mime(kind: str, name: str = "", mime: str = "") -> tuple[str, str]:
    """Give Drive the same kind it uses for a normal put: photo.jpg is an image, a PDF stays a PDF."""
    kind = (kind or "").strip().lower()
    name = (name or "").strip()
    mime = (mime or "").strip().lower()
    if kind in _KIND_NAME and (not name or "." not in name):
        name = _KIND_NAME[kind]
    if not name:
        name = "file"
    if not mime or mime == "application/octet-stream":
        if name.lower().endswith(".pdf"):
            mime = "application/pdf"
        else:
            mime = _KIND_MIME.get(kind) or "application/octet-stream"
    return name, mime


def message_link(self_id: int, msg_id: int) -> str:
    return "tg://openmessage?user_id=%s&message_id=%s" % (int(self_id or 0), int(msg_id))


def _event_text(body: str, when: str, link: str, drive_ref: str) -> str:
    lines = [body or "", "date: %s" % (when or ""), "source: telegram_saved", "link: %s" % link]
    if drive_ref:
        lines.append("drive: %s" % drive_ref)
    return "\n".join(lines).strip()


def remember_saved(user_id: str, chain_id: str, conn_id: str, msg_id: int, body: str, when: str, link: str, drive_ref: str = "") -> str:
    """Verbatim Saved Message on the owner's memory line. Not a turn and not Q/A."""
    from app.account_memory import account_db_name, ensure_user_db
    from app.drive_files import META_BASE, _index_memory_event

    ensure_user_db(user_id, META_BASE)
    event_id = "%s::tg_saved:%s:%s" % (user_id, conn_id, int(msg_id))
    text = _event_text(body, when, link, drive_ref)
    path = os.path.join(META_BASE, account_db_name(user_id) + ".db")
    with sqlite3.connect(path, timeout=30) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO event_metadata
               (event_id, time_str, essence, raw_dialogue, messages_count, links_json, topics_json, status, kind, source, gist)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (event_id, when or "", (body or "")[:200], text, 1, json.dumps([link] if link else []),
             json.dumps(["telegram_saved"]), "active", "telegram_saved", "telegram_saved", (body or "")[:200]),
        )
        _index_memory_event(conn, event_id)
        conn.commit()
    try:
        from app import memory_lines as lines
        if chain_id:
            lines.tag(user_id, chain_id, [event_id])
    except Exception as exc:
        log.info("telegram saved tag skipped: %s", type(exc).__name__)
    return event_id


def _shown_text(message: dict) -> str:
    kind = str(message.get("media_kind") or "")
    text = str(message.get("text") or "")
    if kind in MEDIA_KINDS:
        return text or kind
    return text


def _drive_ref_for(row: dict, message: dict, place, drive_connected) -> str:
    kind = str(message.get("media_kind") or "")
    if kind not in MEDIA_KINDS:
        return ""
    user_id = row.get("owner_id") or ""
    connected = bool(drive_connected(user_id)) if drive_connected else False
    data = message.get("file_bytes")
    if not connected or place is None or not data:
        return ""
    if len(data) > 50 * 1024 * 1024:
        return ""
    name, mime = media_name_mime(kind, str(message.get("file_name") or ""), str(message.get("mime") or ""))
    caption = _shown_text(message)
    try:
        saved = place(
            user_id,
            row.get("chain_id") or "",
            row.get("chain_id") or "",
            data,
            name,
            caption,
            mime,
            caption,
            "telegram_saved",
        )
    except Exception as exc:
        log.info("telegram saved drive skipped: %s", type(exc).__name__)
        return ""
    if not isinstance(saved, dict) or not saved.get("ok") or not saved.get("web_link"):
        return ""
    ref = str(saved.get("web_link") or "")
    if saved.get("event_id"):
        ref = "%s %s" % (ref, saved.get("event_id"))
    return ref.strip()


def tick(row: dict, fetch, remember, place=None, drive_connected=None) -> dict:
    """One connection. hwm None marks the newest id and copies nothing."""
    hwm = row.get("saved_memory_hwm")
    bundle = fetch(row, hwm) or {}
    messages = []
    for message in bundle.get("messages") or []:
        if str(message.get("chat") or "saved") not in ("saved", "self"):
            continue
        try:
            int(message.get("id"))
        except (TypeError, ValueError):
            continue
        messages.append(message)
    if hwm is None:
        newest = max((int(m["id"]) for m in messages), default=0)
        store.set_saved_memory_hwm(row["owner_id"], row.get("chain_id") or "", row.get("conn_id") or "telegram_personal", newest)
        return {"copied": 0, "hwm": newest}
    fresh = sorted((m for m in messages if int(m["id"]) > int(hwm)), key=lambda m: int(m["id"]))
    self_id = int(bundle.get("self_id") or 0)
    copied = 0
    last = int(hwm)
    conn_id = row.get("conn_id") or "telegram_personal"
    for message in fresh:
        body = _shown_text(message)
        if not body and not message.get("media_kind"):
            last = int(message["id"])
            continue
        link = message_link(self_id, int(message["id"]))
        drive_ref = _drive_ref_for(row, message, place, drive_connected)
        remember(
            row["owner_id"], row.get("chain_id") or "", conn_id, int(message["id"]),
            body, str(message.get("date") or ""), link, drive_ref,
        )
        last = int(message["id"])
        copied += 1
    if fresh:
        store.set_saved_memory_hwm(row["owner_id"], row.get("chain_id") or "", conn_id, last)
    return {"copied": copied, "hwm": last}


def run_once(fetch=None, remember=None, place=None, drive_connected=None) -> list:
    fetch = fetch or _live_fetch
    remember = remember or remember_saved
    if drive_connected is None:
        drive_connected = _live_drive_connected
    if place is None:
        place = _live_place
    done = []
    for row in store.list_saved_memory_connections():
        if not int(row.get("save_saved_to_memory", 1) or 0):
            continue
        try:
            done.append(tick(row, fetch, remember, place, drive_connected))
        except Exception as exc:
            log.info("telegram saved memory skipped: %s", type(exc).__name__)
    return done


def _live_drive_connected(user_id: str) -> bool:
    from app import drive_files as drive
    return bool(drive.connected(user_id))


def _live_place(user_id, chain_id, chain_name, data, name, description, mime, summary="", tags="telegram_saved"):
    from app import drive_files as drive
    from app.routers.drive_http import _client
    client = _client(user_id)
    if client is None or not drive.connected(user_id):
        return {"ok": False, "error": "connect_drive"}
    return drive.place(
        user_id, chain_id, chain_name or chain_id, data, name or "file", description or "",
        mime=mime or "application/octet-stream", client=client, force_drive=True, tag_line=True,
        summary=summary or "", tags=tags or "",
    )


def _kind_from_media(media) -> str:
    """Photos use their media class. Voice, video, and audio notes are documents with a mime or attribute."""
    if media is None:
        return ""
    mtype = type(media).__name__.lower()
    doc = getattr(media, "document", None)
    mime = str(getattr(doc, "mime_type", None) or "").lower() if doc is not None else ""
    voice = audio = video = False
    attrs = (getattr(doc, "attributes", None) or []) if doc is not None else []
    for attr in attrs:
        an = type(attr).__name__.lower()
        if getattr(attr, "voice", False):
            voice = True
        if "audio" in an:
            audio = True
        if "video" in an:
            video = True
    if voice:
        return "voice"
    if video or mime.startswith("video/"):
        return "video"
    if audio or mime.startswith("audio/"):
        return "audio"
    if mime.startswith("image/") or "photo" in mtype:
        return "photo"
    return "document"


def _telegram_file_meta(msg) -> tuple[str, str, str]:
    """kind, file name, mime from a Telethon message. Photos have no filename."""
    media = getattr(msg, "media", None)
    if media is None:
        return "", "", ""
    kind = _kind_from_media(media)
    name = str(getattr(getattr(msg, "file", None), "name", None) or "")
    mime = ""
    doc = getattr(media, "document", None)
    if doc is not None:
        mime = str(getattr(doc, "mime_type", None) or "")
        for attr in getattr(doc, "attributes", None) or []:
            fname = getattr(attr, "file_name", None)
            if fname:
                name = str(fname)
                break
    name, mime = media_name_mime(kind, name, mime)
    return kind, name, mime


def _pack_live(msg, file_bytes: bytes | None) -> dict:
    from app import telegram_worker as worker
    kind, name, mime = _telegram_file_meta(msg)
    return {
        "id": int(getattr(msg, "id", 0) or 0),
        "date": worker._iso_date(getattr(msg, "date", None)),
        "text": str(getattr(msg, "message", None) or ""),
        "chat": "saved",
        "media_kind": kind,
        "file_name": name,
        "mime": mime,
        "file_bytes": file_bytes,
    }


def _live_fetch(row: dict, hwm):
    from app import telegram_worker as worker

    async def _run(client):
        me = await client.get_me()
        self_id = int(getattr(me, "id", 0) or 0)
        peer = worker.saved_input_peer()
        if hwm is None:
            batch = await client.get_messages(peer, limit=1)
            return {"self_id": self_id, "messages": [_pack_live(m, None) for m in (batch or [])]}
        batch = await client.get_messages(peer, limit=30, min_id=int(hwm))
        packed = []
        for msg in batch or []:
            data = None
            kind_media = getattr(msg, "media", None)
            raw_size = getattr(getattr(msg, "file", None), "size", None)
            try:
                size = int(raw_size) if raw_size else 0
            except (TypeError, ValueError):
                size = 0
            # Unknown size still downloads. A known size over 50 MB stays in Telegram.
            if kind_media is not None and saved_size_unknown_or_ok(size, worker.SAVED_FILE_MAX):
                fd, dest = tempfile.mkstemp(prefix="skv-tg-saved-")
                os.close(fd)
                try:
                    got = await client.download_media(msg, file=dest)
                    if got and os.path.isfile(dest) and os.path.getsize(dest) <= worker.SAVED_FILE_MAX:
                        with open(dest, "rb") as fh:
                            data = fh.read()
                finally:
                    try:
                        os.remove(dest)
                    except OSError:
                        pass
            packed.append(_pack_live(msg, data))
        return {"self_id": self_id, "messages": packed}

    return worker._run_coro(worker._with_ephemeral_client(row["owner_id"], row["vault_secret_name"], _run))


def start_loop() -> None:
    """Daemon thread. Sleeps before the first tick so import and startup do not open Telegram."""
    global _started
    if _started:
        return
    if os.environ.get("SKV_TG_SAVED_MEMORY_LOOP", "1") == "0":
        return
    _started = True

    def _loop() -> None:
        while True:
            time.sleep(INTERVAL_S)
            try:
                run_once()
            except Exception as exc:
                log.info("telegram saved memory loop: %s", type(exc).__name__)

    threading.Thread(target=_loop, name="tg-saved-memory", daemon=True).start()
