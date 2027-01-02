"""Server-decided worker turn mode: registry, candidate filtering, and response shaping.

Mode is decided strictly on the server from the owner-controlled `agents.turn_mode`
column (plus optional `SKV_WORKER_AGENTS` bootstrap env) bound to the agent's own
`agent_token` via `find_by_token()`. Client flags (`compact`, `role="coder"`,
self-declared names, or `session_id` fallback) can never enable worker mode.
Default is 'full' for all agents.
"""
from __future__ import annotations

import contextvars
import json
import os
import re
import sqlite3
from typing import Any

from app.room.identity import find_by_token, token_hash
from app.room.schema import ensure as ensure_room_schema

VALID_TURN_MODES = ("full", "worker")

_WORKER_CTX: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "skv_worker_ctx", default=None
)

PERSONAL_TOPICS = frozenset({"personal", "chat", "family"})
EXCLUDED_KINDS = frozenset({"email", "import"})
CODE_KINDS = frozenset({"code", "document", "file"})

# Positive anchor for unstamped dialogue rows (T-tasks, source paths, commit hashes,
# STAGE blocks, cube_ tools).
_CODE_ANCHOR_RE = re.compile(
    r"(?:"
    r"\bT\d{2,}\b"
    r"|[\w./-]+\.(?:py|js|ts|tsx|jsx|md|json|sh|sql|yml|yaml|toml|go|rs|css|html)\b"
    r"|\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b"
    r"|\bSTAGE\s+\d+\b"
    r"|\bcube_\w+\b"
    r")",
    re.IGNORECASE,
)

# Short coder protocol rules sent to workers (from room/copy.py).
WORKER_CODE_RULES = (
    "Before a file edit: skv-edit start, then check, then finish. "
    "Patches only. Do not delete functions unless the task says so.",
    "Claim a board task before work. kind=result when finished. "
    "kind=handoff if you stop midway (state, files, next step).",
)

# Strict whitelist of top-level response keys permitted on worker turns.
WORKER_RESPONSE_KEYS = frozenset({
    "mode",
    "verdict",
    "saved",
    "event_id",
    "updated",
    "seal",
    "seal_withheld",
    "seal_warning",
    "step1_skipped",
    "turn_nonce",
    "next_seal",
    "next",
    "error",
    "ok",
    "status",
    "worker_mode",
    "facts",
    "ctx",
    "memory",
    "cited_ok",
    "unknown_ids",
    "invalid_ids",
    "fixes",
    "verify",
    "saved_parts",
    "recap_saved",
    "recap_event_ids",
    "recap_error",
    "active_project",
    "project_folder",
    "project_map",
    "project_map_text",
    "project_profile",
    "code_rules",
    "board_relevant",
    "board_version",
    "board_unchanged",
    "board_error",
    "board_note_warning",
    "map_updated",
    "inbox",
    "inbox_sent",
    "room_warning",
    "actor",
})


def set_worker(ctx: dict[str, Any] | None):
    return _WORKER_CTX.set(dict(ctx) if isinstance(ctx, dict) else None)


def reset_worker(tok) -> None:
    if tok is not None:
        try:
            _WORKER_CTX.reset(tok)
        except Exception:
            pass


def current_worker() -> dict[str, Any] | None:
    val = _WORKER_CTX.get()
    return val if isinstance(val, dict) else None


def is_worker_active() -> bool:
    return bool((current_worker() or {}).get("is_worker"))


def worker_actor_id() -> str:
    return str((current_worker() or {}).get("actor_id") or "")


def worker_project() -> str:
    return str((current_worker() or {}).get("project") or "")


def set_worker_project(project: str) -> None:
    cur = current_worker()
    if isinstance(cur, dict):
        cur["project"] = str(project or "").strip()


def _env_worker_entries() -> set[str]:
    raw = os.environ.get("SKV_WORKER_AGENTS") or ""
    out: set[str] = set()
    for part in raw.split(","):
        item = part.strip().lower()
        if item and ":" in item:
            out.add(item)
    return out


def _env_matches(uid: str, chain_id: str, actor_id: str, name: str = "") -> bool:
    entries = _env_worker_entries()
    if not entries:
        return False
    scopes = [s.strip().lower() for s in (uid, chain_id) if str(s or "").strip()]
    names = [n.strip().lower() for n in (actor_id, name) if str(n or "").strip()]
    for sc in scopes:
        for nm in names:
            if f"{sc}:{nm}" in entries:
                return True
    return False


def resolve_worker(
    api_key: str = "",
    agent_token: str = "",
    *,
    info: dict[str, Any] | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Decide worker mode strictly from agent_token + server registry.

    Never falls back to session_id, client role, or client flags.
    Missing or invalid agent_token always returns is_worker=False ('full').
    """
    tok = str(agent_token or "").strip()
    base = {
        "is_worker": False,
        "actor_id": "",
        "name": "",
        "uid": str((info or {}).get("user_id") or ""),
        "chain_id": str((info or {}).get("chain_id") or ""),
        "key_id": str((info or {}).get("key_id") or ""),
        "turn_mode": "full",
        "project": "",
    }
    if not tok:
        return base

    own_conn = False
    try:
        if info is None and api_key:
            from app.room.bridge import lookup_key
            info = lookup_key(api_key)
        if isinstance(info, dict):
            base["uid"] = str(info.get("user_id") or base["uid"])
            base["chain_id"] = str(info.get("chain_id") or base["chain_id"])
            base["key_id"] = str(info.get("key_id") or base["key_id"])
        if conn is None:
            if not isinstance(info, dict) or not info.get("user_id"):
                return base
            from app.room.bridge import open_account
            conn = open_account(info)
            own_conn = True

        try:
            ensure_room_schema(conn)
        except sqlite3.OperationalError:
            pass
        th = token_hash(tok)
        row = find_by_token(conn, base["key_id"], base["chain_id"], th)
        if not row:
            return base

        actor_id = str(row[0] or "")
        name = str(row[2] or actor_id)
        stored_key = str(row[5] if len(row) > 5 and row[5] is not None else base["key_id"])

        mode_row = conn.execute(
            "SELECT turn_mode FROM agents WHERE key_id=? AND id=?",
            (stored_key, actor_id),
        ).fetchone()
        raw_mode = str((mode_row[0] if mode_row else "") or "full").strip().lower()
        is_w = (raw_mode == "worker") or _env_matches(
            base["uid"], base["chain_id"], actor_id, name
        )
        return {
            "is_worker": bool(is_w),
            "actor_id": actor_id,
            "name": name,
            "uid": base["uid"],
            "chain_id": base["chain_id"],
            "key_id": base["key_id"],
            "turn_mode": "worker" if is_w else "full",
            "project": "",
        }
    except Exception:
        return base
    finally:
        if own_conn and conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def set_agent_turn_mode(
    conn: sqlite3.Connection,
    agent_id: str,
    mode: str,
    *,
    key_id: str = "",
    chain_id: str = "",
) -> dict[str, Any]:
    """Owner-only mutation of `agents.turn_mode` ('full' | 'worker')."""
    clean_mode = str(mode or "").strip().lower()
    if clean_mode not in VALID_TURN_MODES:
        raise ValueError("turn_mode must be 'full' or 'worker'")
    target = str(agent_id or "").strip()
    if not target:
        raise ValueError("agent_id is required")

    ensure_room_schema(conn)
    row = None
    ch = str(chain_id or "").strip()
    if ch:
        row = conn.execute(
            "SELECT key_id, id, name FROM agents WHERE chain_id=? AND (id=? OR name=?) LIMIT 1",
            (ch, target, target),
        ).fetchone()
    if not row and key_id:
        row = conn.execute(
            "SELECT key_id, id, name FROM agents WHERE key_id=? AND (id=? OR name=?) LIMIT 1",
            (key_id, target, target),
        ).fetchone()
    if not row:
        row = conn.execute(
            "SELECT key_id, id, name FROM agents WHERE id=? OR name=? ORDER BY last_seen_at DESC LIMIT 1",
            (target, target),
        ).fetchone()
    if not row:
        raise KeyError(f"Agent '{target}' not found")

    conn.execute(
        "UPDATE agents SET turn_mode=? WHERE key_id=? AND id=?",
        (clean_mode, row[0], row[1]),
    )
    conn.commit()
    return {
        "ok": True,
        "agent_id": row[1],
        "name": row[2],
        "turn_mode": clean_mode,
    }


def list_worker_agent_ids(
    conn: sqlite3.Connection, uid: str = "", chain_id: str = ""
) -> set[str]:
    """All registered worker agent IDs/names for this account DB (+ SKV_WORKER_AGENTS env)."""
    out: set[str] = set()
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(agents)")}
        if "turn_mode" in cols:
            for r in conn.execute("SELECT id, name FROM agents WHERE turn_mode='worker'"):
                if r[0]:
                    out.add(str(r[0]))
                if r[1]:
                    out.add(str(r[1]))
    except Exception:
        pass
    entries = _env_worker_entries()
    if entries:
        scopes = {s.strip().lower() for s in (uid, chain_id) if str(s or "").strip()}
        for item in entries:
            sc, _, nm = item.partition(":")
            if sc in scopes and nm:
                out.add(nm)
    return out


def is_registered_worker(
    conn: sqlite3.Connection, actor_id: str, *, uid: str = "", chain_id: str = ""
) -> bool:
    aid = str(actor_id or "").strip()
    if not aid:
        return False
    workers = {w.lower() for w in list_worker_agent_ids(conn, uid=uid, chain_id=chain_id)}
    return aid.lower() in workers


def _parse_topics(raw: Any) -> set[str]:
    if not raw:
        return set()
    if isinstance(raw, (list, tuple, set)):
        items = raw
    else:
        try:
            parsed = json.loads(str(raw))
            items = parsed if isinstance(parsed, list) else []
        except Exception:
            items = []
    return {str(x).strip().lower() for x in items if str(x or "").strip()}


def _is_lightweight(raw_dialogue: str, essence: str) -> bool:
    for txt in (raw_dialogue or "", essence or ""):
        s = txt.lstrip()
        if s.startswith("[lightweight]") or s.startswith("User: [lightweight]") or "\nUser: [lightweight]" in txt:
            return True
    return False


def _norm_project(project: str) -> str:
    p = str(project or "").strip().lower()
    if p in ("", "inbox", "general"):
        return ""
    return p


def _row_allowed(
    *,
    uid: str,
    conn: sqlite3.Connection | None,
    active_project: str,
    worker_ids_lower: set[str],
    turn_mode: str,
    topics_raw: Any,
    project: str,
    kind: str,
    actor_agent_id: str,
    raw_dialogue: str,
    essence: str,
) -> bool:
    """3-part candidate filter for worker turns (hard exclusions + positive gate)."""
    tm = str(turn_mode or "").strip().lower()
    if tm == "chat":
        return False
    topics = _parse_topics(topics_raw)
    if topics & PERSONAL_TOPICS:
        return False
    k = str(kind or "").strip().lower()
    if k in EXCLUDED_KINDS:
        return False
    if _is_lightweight(raw_dialogue, essence):
        return False

    ap = _norm_project(active_project)
    row_proj = _norm_project(project)
    if ap and row_proj and row_proj != ap:
        return False

    # Positive gate:
    # (a) project == active_project or active_project in topics_json
    if ap and (row_proj == ap or ap in topics):
        return True
    # (b) kind IN ('code', 'document', 'file')
    if k in CODE_KINDS:
        return True
    # (c) actor_agent_id is a registered worker
    aid = str(actor_agent_id or "").strip().lower()
    if aid and aid in worker_ids_lower:
        return True
    # (d) topics.infer_topics() resolves to active_project or text matches a code/task anchor
    text = f"{essence or ''}\n{(raw_dialogue or '')[:1600]}"
    if _CODE_ANCHOR_RE.search(text):
        return True
    if uid:
        try:
            from app import topics as _tp
            inferred = [str(t).strip().lower() for t in (_tp.infer_topics(uid, text, conn=conn) or [])]
            inferred_real = [t for t in inferred if t and t != "general" and t not in PERSONAL_TOPICS]
            if ap and ap in inferred_real:
                return True
            if not ap and inferred_real:
                return True
        except Exception:
            pass
    return False


def worker_visible_ids(
    conn: sqlite3.Connection,
    uid: str = "",
    active_project: str = "",
    chain_id: str = "",
) -> set[str]:
    """Compute the allowed event_id set for pre-top-k filtering on a worker turn."""
    allowed: set[str] = set()
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(event_metadata)")}
        if "event_id" not in cols:
            return allowed
        worker_ids_lower = {
            w.lower() for w in list_worker_agent_ids(conn, uid=uid, chain_id=chain_id)
        }
        sel_tm = "turn_mode" if "turn_mode" in cols else "''"
        sel_tp = "topics_json" if "topics_json" in cols else "''"
        sel_pr = "project" if "project" in cols else "''"
        sel_kd = "kind" if "kind" in cols else "'dialogue'"
        sel_ac = "actor_agent_id" if "actor_agent_id" in cols else "''"
        sel_rd = "raw_dialogue" if "raw_dialogue" in cols else "''"
        sel_es = "essence" if "essence" in cols else "''"
        sql = (
            f"SELECT event_id, {sel_tm}, {sel_tp}, {sel_pr}, {sel_kd}, {sel_ac}, {sel_rd}, {sel_es} "
            f"FROM event_metadata"
        )
        for eid, tm, tp, pr, kd, ac, rd, es in conn.execute(sql):
            if not eid:
                continue
            if _row_allowed(
                uid=uid,
                conn=conn,
                active_project=active_project,
                worker_ids_lower=worker_ids_lower,
                turn_mode=tm or "",
                topics_raw=tp,
                project=pr or "",
                kind=kd or "",
                actor_agent_id=ac or "",
                raw_dialogue=rd or "",
                essence=es or "",
            ):
                allowed.add(str(eid))
    except Exception:
        return allowed
    return allowed


def _open_user_db(uid: str) -> sqlite3.Connection | None:
    if not uid:
        return None
    try:
        from app.search_v2 import _db as _db_path
        path = _db_path(uid)
        if path and os.path.exists(path):
            return sqlite3.connect(path, timeout=10)
    except Exception:
        pass
    return None


def filter_hits_for_worker(
    hits: list[dict[str, Any]],
    uid: str = "",
    active_project: str = "",
    chain_id: str = "",
    *,
    conn: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """Filter a list of search hit dicts using the 3-part worker candidate gate."""
    if not hits:
        return []
    own_conn = False
    try:
        if conn is None and uid:
            conn = _open_user_db(uid)
            own_conn = conn is not None
        allowed = (
            worker_visible_ids(conn, uid=uid, active_project=active_project, chain_id=chain_id)
            if conn is not None
            else None
        )
        worker_ids_lower = (
            {w.lower() for w in list_worker_agent_ids(conn, uid=uid, chain_id=chain_id)}
            if conn is not None
            else set()
        )
        out: list[dict[str, Any]] = []
        for h in hits:
            if not isinstance(h, dict):
                continue
            eid = str(h.get("event_id") or h.get("id") or "")
            if allowed is not None and eid:
                if eid in allowed:
                    out.append(h)
                    continue
                if "::" in eid and eid.split("::", 1)[1] in allowed:
                    out.append(h)
                    continue
                if uid and f"{uid}::{eid}" in allowed:
                    out.append(h)
                    continue
                # If the DB had this event_id and rejected it, drop it.
                if conn is not None:
                    exists = conn.execute(
                        "SELECT 1 FROM event_metadata WHERE event_id=? OR event_id=? LIMIT 1",
                        (eid, f"{uid}::{eid}" if uid and "::" not in eid else eid),
                    ).fetchone()
                    if exists:
                        continue
            # Fallback for synthetic/unpersisted hits: evaluate inline fields.
            if _row_allowed(
                uid=uid,
                conn=conn,
                active_project=active_project,
                worker_ids_lower=worker_ids_lower,
                turn_mode=str(h.get("turn_mode") or ""),
                topics_raw=h.get("topics") or h.get("topics_json"),
                project=str(h.get("project") or ""),
                kind=str(h.get("kind") or "dialogue"),
                actor_agent_id=str(h.get("actor_agent_id") or h.get("actor") or ""),
                raw_dialogue=str(h.get("raw_dialogue") or h.get("text") or h.get("snippet") or ""),
                essence=str(h.get("essence") or ""),
            ):
                out.append(h)
        return out
    finally:
        if own_conn and conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def claimed_board_items(
    uid: str, actor_id: str, chain_id: str = ""
) -> list[dict[str, Any]]:
    """Open board tasks claimed by this worker actor_id."""
    if not uid or not actor_id:
        return []
    try:
        from app import board as _bd
        c = _bd._conn(uid)
        try:
            cols = {r[1] for r in c.execute("PRAGMA table_info(board_items)")}
            if "claimed_by" not in cols:
                return []
            sql = (
                "SELECT item_id, title, status, project, body FROM board_items "
                "WHERE lower(COALESCE(claimed_by,''))=lower(?) "
                "AND COALESCE(removed, 0)=0 "
                "AND lower(COALESCE(status,'')) NOT IN ('done','closed','cancelled','canceled','archived')"
            )
            params: list[Any] = [actor_id]
            ch = str(chain_id or "").strip()
            if ch and ch != "session" and "chain_id" in cols:
                sql += " AND COALESCE(chain_id,'')=?"
                params.append(ch)
            sql += " ORDER BY updated_at DESC LIMIT 5"
            out = []
            for r in c.execute(sql, tuple(params)):
                out.append({
                    "id": r[0],
                    "title": r[1] or "",
                    "status": r[2] or "",
                    "project": r[3] or "",
                    "body": (r[4] or "")[:240],
                    "claimed_by": actor_id,
                })
            return out
        finally:
            c.close()
    except Exception:
        return []


def worker_board_relevant(
    uid: str, msg: str, answer: str = "", chain_id: str | None = None
) -> dict[str, Any]:
    """Relevant open board tasks plus tasks claimed by this worker (no full folder dump)."""
    if not uid:
        return {}
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    try:
        from app import board as _b
        d = _b.relevant(uid, (msg or "")[:1500], (answer or "")[:3000], 3, chain_id=chain_id)
        for row in (d.get("board") or []):
            if isinstance(row, dict):
                rid = str(row.get("id") or "")
                if rid and rid not in seen_ids:
                    seen_ids.add(rid)
                    items.append(row)
    except Exception:
        pass
    actor = worker_actor_id()
    if actor:
        for row in claimed_board_items(uid, actor, chain_id=chain_id or ""):
            rid = str(row.get("id") or "")
            if rid and rid not in seen_ids:
                seen_ids.add(rid)
                items.append(row)
    return {"board_relevant": items} if items else {}


def auto_stamp_worker_turn(
    conn: sqlite3.Connection,
    uid: str,
    event_id: str,
    actor_id: str,
    query: str = "",
    chain_id: str = "",
) -> bool:
    """Stamp turn_mode='work' and active project on turns written by registered workers."""
    if not event_id:
        return False
    is_w = is_worker_active() or is_registered_worker(
        conn, actor_id, uid=uid, chain_id=chain_id
    )
    if not is_w:
        return False
    try:
        from app import topics as _tp
        _tp.ensure_schema(conn)
        proj = _norm_project(worker_project())
        if not proj:
            row = conn.execute(
                "SELECT project, topics_json FROM event_metadata WHERE event_id=?",
                (event_id,),
            ).fetchone()
            if row:
                proj = _norm_project(row[0] or "")
        if not proj and uid:
            inferred = _tp.infer_topics(uid, (query or "")[:400], conn=conn) or []
            for t in inferred:
                cand = _norm_project(t)
                if cand and cand not in PERSONAL_TOPICS:
                    proj = cand
                    break
        if proj:
            cur_row = conn.execute(
                "SELECT topics_json FROM event_metadata WHERE event_id=?",
                (event_id,),
            ).fetchone()
            topics = sorted(_parse_topics(cur_row[0] if cur_row else None) | {proj})
            conn.execute(
                "UPDATE event_metadata SET turn_mode='work', project=?, topics_json=? WHERE event_id=?",
                (proj, json.dumps(topics, ensure_ascii=False), event_id),
            )
        else:
            conn.execute(
                "UPDATE event_metadata SET turn_mode='work' WHERE event_id=?",
                (event_id,),
            )
        return True
    except Exception:
        return False


def shape_worker_response(res: Any) -> Any:
    """Final whitelist shaper applied at both REST and MCP exits for worker turns."""
    if not is_worker_active():
        return res
    is_str = isinstance(res, str)
    if is_str:
        try:
            data = json.loads(res)
        except Exception:
            return res
    elif isinstance(res, dict):
        data = res
    else:
        return res
    if not isinstance(data, dict):
        return res

    shaped = {
        k: v for k, v in data.items()
        if k in WORKER_RESPONSE_KEYS and v is not None
    }
    # Always preserve explicit seal=None when seal_withheld is True.
    if data.get("seal_withheld"):
        shaped["seal"] = None
    # Strip any personal/owner keys that might have slipped inside nested ctx/memory dicts.
    for nested_key in ("ctx", "memory"):
        nested = shaped.get(nested_key)
        if isinstance(nested, dict):
            for bad in ("l1_summaries", "l2_summaries", "birthdays", "profile", "letter_from_past"):
                nested.pop(bad, None)
    if is_str:
        return json.dumps(shaped, ensure_ascii=False)
    return shaped
