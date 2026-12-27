"""Phase 1 MVP of open_tails ("Second Look" against Railroad Amnesia).

Zero-LLM, fail-soft ephemeral buffer for discussed-but-unactioned items across
10-50 turns and context compressions. Never mandatory, never a duty, never a
second board: quiet expiration (faded), strict caps, cooldown/fatigue, and
surfacing ONLY at natural context boundaries.
"""
from __future__ import annotations

import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

MAX_ACTIVE_TAILS = 5
MAX_SHOWN_TAILS = 3
MAX_TAIL_CHARS = 95
TAIL_TTL_DAYS = 7
TAIL_TTL_L1_SINGLE = 1
TAIL_TTL_L1_PERSISTENT = 2
TAIL_TTL_L1_CYCLES = 2
TAIL_MAX_SHOWS = 2
MAX_L2_CANDIDATES = 5
MAX_L2_PROMOTES = 2
L2_CANDIDATE_TTL_DAYS = TAIL_TTL_DAYS * 2
L2_PROMOTE_TODO_BRAKE = 15
TAIL_COOLDOWN_NORMAL = 10
TAIL_COOLDOWN_FATIGUE = 25
TAIL_FATIGUE_THRESHOLD = 2
DEDUP_JACCARD = 0.55

TAIL_CHECK_INTENT_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:what(?:'s|\s+is)?\s+next|anything\s+else|did\s+we\s+(?:miss|forget)|"
    r"what(?:'s|\s+is)?\s+left|loose\s+ends|open\s+tails?|wrap\s+up|next\s+steps?)\b"
    r"|(?:что\s+(?:дальше|осталось|ещ[её]\s+(?:было|нужно|хотели))|"
    r"чем\s+(?:займ[её]мся|дальше)|ничего\s+не\s+забыли|какие\s+(?:хвосты|дела\s+остались)|"
    r"подвед[её]м\s+итог)"
    r")"
)

_OPEN_TAILS_LINE_RE = re.compile(r"(?im)^\s*OPEN_TAILS\s*:\s*(.+?)\s*$")
_CLOSED_TAILS_LINE_RE = re.compile(r"(?im)^\s*CLOSED_TAILS\s*:\s*(.+?)\s*$")
_PROMOTE_TAILS_LINE_RE = re.compile(r"(?im)^\s*PROMOTE_TAILS\s*:\s*(.+?)\s*$")
_TAIL_ID_RE = re.compile(r"\btl_[a-f0-9]{6}\b", re.I)
_TASK_ID_RE = re.compile(r"\bT(?:\d+[A-Za-z0-9_]{0,39}|_[A-Z0-9_]{2,39})\b")

_CLOSE_TASK_VERB_RE = re.compile(
    r"(?i)(?:\b(?:close|done|finish|complete|mark\s+done|cancel)\b|"
    r"(?:закрыть|закроем|завершить|дозакрыть|отметить\s+done|отменить))"
)

_NOTE_DONE_RE = re.compile(r"^tail\s+done\s+(tl_[a-f0-9]{6})\s*$", re.I)
_NOTE_DROP_RE = re.compile(r"^tail\s+(?:drop|dismiss)\s+(tl_[a-f0-9]{6})\s*$", re.I)
_NOTE_PROMOTE_RE = re.compile(r"^tail\s+promote(?:\s+(note|task))?\s+(tl_[a-f0-9]{6})\s*$", re.I)
_NOTE_ADD_RE = re.compile(r"^tail\s*:\s*(.+)$", re.I | re.S)

_EMPTY_PLACEHOLDERS = frozenset({"-", "none", "нет", "n/a", "na", "nothing", "empty", "null", "—"})
_CLOSED_BOARD_STATUSES = frozenset({"done", "cancelled", "canceled", "parked"})
_OPEN_BOARD_STATUSES = frozenset({"todo", "doing", "blocked", "open", "in_progress", ""})
_EXTRA_SECRET_RE = re.compile(
    r"(?i)(?:\b(?:парол[ья]?|password|passwd|secret|client_secret|access_token)\s*[:=]\s*\S+)"
)

_HINT_TEXT = (
    "Optional unclosed items from recent turns. Ignore if irrelevant, "
    "or note='tail done <id>' / 'tail drop <id>' / 'tail promote <id>'."
)


def enabled() -> bool:
    """Kill-switch: enabled by default unless SKV_OPEN_TAILS=0 or config open_tails=false."""
    env = (os.environ.get("SKV_OPEN_TAILS") or "").strip().lower()
    if env in ("0", "false", "off", "no"):
        return False
    if env in ("1", "true", "on", "yes"):
        return True
    try:
        from app import memory_v2
        cfg = memory_v2.config() or {}
        if "open_tails" in cfg:
            return bool(cfg.get("open_tails"))
    except Exception:
        pass
    return True


def _norm_chain(chain_id: Any) -> str:
    s = str(chain_id or "").strip()
    return "" if s == "session" else s


def _norm_project(project: Any) -> str:
    s = str(project or "").strip().lower()
    return s or "inbox"


def _now_ts(now: Any = None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.timestamp()
    return float(now)


def _utc_str(now: Any = None) -> str:
    return datetime.fromtimestamp(_now_ts(now), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _parse_utc(ts_str: str) -> float:
    s = str(ts_str or "").strip().replace("T", " ").replace("Z", "")
    if "." in s:
        s = s.split(".", 1)[0]
    try:
        dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _conn(uid: str):
    from app import shelves as _sh
    c = _sh.connect(uid)
    c.execute(
        "CREATE TABLE IF NOT EXISTS open_tails ("
        "id TEXT PRIMARY KEY, "
        "project TEXT NOT NULL DEFAULT 'inbox', "
        "chain_id TEXT NOT NULL DEFAULT '', "
        "text TEXT NOT NULL, "
        "norm_tokens TEXT NOT NULL DEFAULT '', "
        "task_refs TEXT NOT NULL DEFAULT '', "
        "source_ref TEXT NOT NULL DEFAULT '', "
        "status TEXT NOT NULL DEFAULT 'open', "
        "promoted_to TEXT NOT NULL DEFAULT '', "
        "created_at TEXT NOT NULL, "
        "updated_at TEXT NOT NULL, "
        "created_turn INTEGER NOT NULL DEFAULT 0, "
        "l1_cycles_age INTEGER NOT NULL DEFAULT 0, "
        "mention_count INTEGER NOT NULL DEFAULT 1, "
        "shown_count INTEGER NOT NULL DEFAULT 0, "
        "last_shown_turn INTEGER NOT NULL DEFAULT 0, "
        "l2_shown INTEGER NOT NULL DEFAULT 0)"
    )
    try:
        cols = {str(r[1]) for r in c.execute("PRAGMA table_info(open_tails)").fetchall()}
        if "mention_count" not in cols:
            c.execute("ALTER TABLE open_tails ADD COLUMN mention_count INTEGER NOT NULL DEFAULT 1")
        if "l2_shown" not in cols:
            c.execute("ALTER TABLE open_tails ADD COLUMN l2_shown INTEGER NOT NULL DEFAULT 0")
    except Exception:
        pass
    c.execute(
        "CREATE INDEX IF NOT EXISTS ix_open_tails_lookup "
        "ON open_tails(status, chain_id, project, updated_at)"
    )
    return c


def _extract_task_ids(text: str) -> list[str]:
    try:
        from app import board_tasks as _bt
        return list(_bt.extract_task_ids(text) or [])
    except Exception:
        if not text:
            return []
        return list(dict.fromkeys(_TASK_ID_RE.findall(str(text))))


def _tokenize(text: str) -> set[str]:
    s = str(text or "").lower()
    toks = {w for w in re.findall(r"[a-zа-яё0-9]{3,}", s)}
    for tid in _TASK_ID_RE.findall(str(text or "")):
        toks.add(tid.lower())
    return toks


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / len(a | b)


def _scrub_tail_text(raw: str, sensitive: Any = None) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    try:
        from app import telegram_guard as _tg
        s = _tg.scrub_ephemeral_telegram_blocks(s)
    except Exception:
        pass
    try:
        from app import board as _bd
        if _bd._SECRET_NOTE.search(s):
            return ""
    except Exception:
        pass
    if _EXTRA_SECRET_RE.search(s):
        return ""
    try:
        from app import secret_scrub as _ss
        scrubbed = _ss.scrub(s, sensitive)
        if scrubbed != s:
            return ""
        s = scrubbed
    except Exception:
        pass
    s = " ".join(s.split()).strip(" \t\r\n-|•*")
    if not s or s.lower() in _EMPTY_PLACEHOLDERS:
        return ""
    try:
        from app import board as _bd
        if _bd._SECRET_NOTE.search(s):
            return ""
    except Exception:
        pass
    if len(s) < 4:
        return ""
    if len(s) > MAX_TAIL_CHARS:
        cut = s[: MAX_TAIL_CHARS - 1]
        if " " in cut and len(cut.rsplit(" ", 1)[0]) >= 20:
            cut = cut.rsplit(" ", 1)[0]
        s = cut.rstrip(" ,;:-") + "…"
    return s


def _table_exists(c, name: str) -> bool:
    try:
        row = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        return bool(row)
    except Exception:
        return False


def _board_suppression_resolution(
    c, text: str, tokens: set[str], task_refs: list[str], chain_id: str
) -> tuple[str, str]:
    """Return ('done', '') or ('promoted', item_id) if board_items covers/closed this tail, else ('', '')."""
    if not _table_exists(c, "board_items"):
        return "", ""
    ch = _norm_chain(chain_id)
    has_close_verb = bool(_CLOSE_TASK_VERB_RE.search(text or ""))
    try:
        cols = {r[1] for r in c.execute("PRAGMA table_info(board_items)").fetchall()}
        ch_expr = "COALESCE(chain_id, '')" if "chain_id" in cols else "''"
        rows = c.execute(
            f"SELECT item_id, kind, COALESCE(title, ''), COALESCE(body, ''), COALESCE(status, '') "
            f"FROM board_items WHERE COALESCE(removed, 0) = 0 AND {ch_expr} = ?",
            (ch,),
        ).fetchall()
    except Exception:
        return "", ""

    by_id = {str(r[0]): r for r in rows if r and r[0]}

    # 1. Check referenced T-ids directly.
    for tid in task_refs:
        brow = by_id.get(tid)
        if not brow:
            continue
        bstatus = str(brow[4] or "").strip().lower()
        if bstatus in _CLOSED_BOARD_STATUSES:
            return "done", ""
        if bstatus in _OPEN_BOARD_STATUSES:
            # Explicit T-id citation is allowed (drifted/dropped board work).
            continue

    # 2. Token-based Jaccard dedup against all open board items in the same chain.
    for item_id, kind, title, body, bstatus in rows:
        if str(kind or "").lower() in ("folder", "map"):
            continue
        st_low = str(bstatus or "").strip().lower()
        if st_low in _CLOSED_BOARD_STATUSES:
            continue
        if str(item_id) in task_refs:
            continue
        btoks = _tokenize(f"{title} {body}")
        if _jaccard(tokens, btoks) >= DEDUP_JACCARD:
            return "promoted", str(item_id)
    return "", ""


def _board_suppresses_tail(c, text: str, tokens: set[str], task_refs: list[str], chain_id: str) -> bool:
    """Return True if board_items already covers or closed this tail.

    Exception: explicit 'close/done T184'-style tail is ALLOWED if T184 is still open.
    """
    res_status, _ = _board_suppression_resolution(c, text, tokens, task_refs, chain_id)
    return bool(res_status)


def _count_open_project_todos(uid: str, project: str, chain_id: str) -> int:
    """Count open todo tasks in project on this chain for the L2 promote soft brake."""
    proj = _norm_project(project)
    ch = _norm_chain(chain_id)
    try:
        from app import board as _bd
        c = _conn(uid)
        try:
            if not _table_exists(c, "board_items"):
                return 0
            is_prim = False
            try:
                is_prim = bool(_bd.is_primary_chain(uid, ch)) if ch else True
            except Exception:
                is_prim = not bool(ch)
            csql, cargs = _bd._chain_filter_sql(ch, is_prim)
            row = c.execute(
                "SELECT COUNT(*) FROM board_items WHERE COALESCE(removed, 0) = 0 AND kind = 'task' "
                "AND COALESCE(project, 'inbox') = ? "
                "AND LOWER(COALESCE(status, '')) IN ('todo', 'open', '')" + csql,
                (proj,) + tuple(cargs),
            ).fetchone()
            return int((row or [0])[0] or 0)
        finally:
            c.close()
    except Exception:
        return 0


def expire_stale(c_or_uid, chain_id: str | None = None, now: Any = None) -> int:
    """Quietly mark expired/over-shown/over-aged open tails as 'faded'. Never raises."""
    if isinstance(c_or_uid, str):
        if not c_or_uid:
            return 0
        try:
            conn = _conn(c_or_uid)
            try:
                n = expire_stale(conn, chain_id=chain_id, now=now)
                conn.commit()
                return n
            finally:
                conn.close()
        except Exception:
            return 0
    c = c_or_uid
    try:
        now_ts = _now_ts(now)
        cutoff_str = datetime.fromtimestamp(
            now_ts - TAIL_TTL_DAYS * 86400, timezone.utc
        ).strftime("%Y-%m-%d %H:%M:%S")
        now_str = _utc_str(now_ts)
        age_clause = (
            "(COALESCE(mention_count, 1) <= 1 AND l1_cycles_age >= ?) "
            "OR (COALESCE(mention_count, 1) >= 2 AND l1_cycles_age >= ?)"
        )
        if chain_id is not None:
            ch = _norm_chain(chain_id)
            cur = c.execute(
                "UPDATE open_tails SET status='faded' "
                f"WHERE status='open' AND COALESCE(shown_count, 0) >= 1 AND chain_id=? AND ("
                f"updated_at <= ? OR {age_clause} OR shown_count >= ?)",
                (ch, cutoff_str, TAIL_TTL_L1_SINGLE, TAIL_TTL_L1_PERSISTENT, TAIL_MAX_SHOWS),
            )
        else:
            cur = c.execute(
                "UPDATE open_tails SET status='faded' "
                f"WHERE status='open' AND COALESCE(shown_count, 0) >= 1 AND ("
                f"updated_at <= ? OR {age_clause} OR shown_count >= ?)",
                (cutoff_str, TAIL_TTL_L1_SINGLE, TAIL_TTL_L1_PERSISTENT, TAIL_MAX_SHOWS),
            )
        return int(cur.rowcount or 0)
    except Exception:
        return 0


def _enforce_active_cap(c, chain_id: str, project: str, now_str: str) -> int:
    """Keep at most MAX_ACTIVE_TAILS open per (chain_id, project); fade oldest overflow."""
    rows = c.execute(
        "SELECT id FROM open_tails WHERE status='open' AND chain_id=? AND project=? "
        "ORDER BY updated_at DESC, rowid DESC",
        (chain_id, project),
    ).fetchall()
    if len(rows) <= MAX_ACTIVE_TAILS:
        return 0
    overflow = [r[0] for r in rows[MAX_ACTIVE_TAILS:]]
    q = "UPDATE open_tails SET status='faded', updated_at=? WHERE id IN (%s)" % ",".join("?" * len(overflow))
    c.execute(q, [now_str] + overflow)
    return len(overflow)


def _add_or_refresh_conn(
    c,
    raw_text: str,
    project: str = "inbox",
    chain_id: str = "",
    source_ref: str = "",
    turn_n: int = 0,
    now: Any = None,
    sensitive: Any = None,
) -> tuple[str, str]:
    """Return ('added'|'refreshed'|'skipped', tail_id)."""
    clean = _scrub_tail_text(raw_text, sensitive=sensitive)
    if not clean:
        return "skipped", ""
    ch = _norm_chain(chain_id)
    proj = _norm_project(project)
    tokens = _tokenize(clean)
    if not tokens:
        return "skipped", ""
    task_refs = _extract_task_ids(clean)
    if _board_suppresses_tail(c, clean, tokens, task_refs, ch):
        return "skipped", ""

    now_str = _utc_str(now)
    # Dedup against existing open/faded tails in the same (chain_id, project); track mention_count.
    existing = c.execute(
        "SELECT id, text, norm_tokens FROM open_tails "
        "WHERE status IN ('open', 'faded') AND chain_id=? AND project=? "
        "ORDER BY CASE WHEN status='open' THEN 0 ELSE 1 END, updated_at DESC, rowid DESC",
        (ch, proj),
    ).fetchall()
    for ex_id, ex_text, ex_tok_str in existing:
        ex_toks = set(str(ex_tok_str or "").split()) if ex_tok_str else _tokenize(ex_text)
        if clean.lower() == str(ex_text or "").lower() or _jaccard(tokens, ex_toks) >= DEDUP_JACCARD:
            c.execute(
                "UPDATE open_tails SET status='open', updated_at=?, l1_cycles_age=0, "
                "mention_count=COALESCE(mention_count, 1) + 1 WHERE id=?",
                (now_str, ex_id),
            )
            _enforce_active_cap(c, ch, proj, now_str)
            return "refreshed", str(ex_id)

    tid = "tl_" + uuid.uuid4().hex[:6]
    while c.execute("SELECT 1 FROM open_tails WHERE id=?", (tid,)).fetchone():
        tid = "tl_" + uuid.uuid4().hex[:6]
    c.execute(
        "INSERT INTO open_tails "
        "(id, project, chain_id, text, norm_tokens, task_refs, source_ref, status, promoted_to, "
        "created_at, updated_at, created_turn, l1_cycles_age, mention_count, shown_count, last_shown_turn) "
        "VALUES (?,?,?,?,?,?,?,'open','',?,?,?,0,1,0,0)",
        (
            tid,
            proj,
            ch,
            clean,
            " ".join(sorted(tokens)),
            ",".join(task_refs),
            str(source_ref or "")[:80],
            now_str,
            now_str,
            int(turn_n or 0),
        ),
    )
    _enforce_active_cap(c, ch, proj, now_str)
    return "added", tid


def add_tail(
    uid: str,
    text: str,
    project: str = "inbox",
    chain_id: str = "",
    source_ref: str = "manual",
    turn_n: int = 0,
    now: Any = None,
    sensitive: Any = None,
) -> tuple[str, str]:
    """Return (tail_id, 'added'|'refreshed'|'skipped')."""
    if not enabled() or not uid:
        return "", "skipped"
    try:
        c = _conn(uid)
        try:
            expire_stale(c, chain_id=_norm_chain(chain_id), now=now)
            status, tid = _add_or_refresh_conn(
                c, text, project=project, chain_id=chain_id,
                source_ref=source_ref, turn_n=turn_n, now=now, sensitive=sensitive,
            )
            c.commit()
            return tid, status
        finally:
            c.close()
    except Exception:
        return "", "skipped"


def parse_summary_tails(summary_text: str) -> tuple[list[str], list[str]]:
    """Extract (open_items, closed_ids) from L1/L2 summary text."""
    text = str(summary_text or "")
    if not text.strip():
        return [], []
    open_items: list[str] = []
    for m in _OPEN_TAILS_LINE_RE.finditer(text):
        raw_line = m.group(1).strip()
        if not raw_line or raw_line.lower() in _EMPTY_PLACEHOLDERS:
            continue
        for part in raw_line.split("|"):
            item = part.strip()
            if item and item.lower() not in _EMPTY_PLACEHOLDERS:
                open_items.append(item)
                if len(open_items) >= 3:
                    break
        if len(open_items) >= 3:
            break

    closed_ids: list[str] = []
    for m in _CLOSED_TAILS_LINE_RE.finditer(text):
        raw_line = m.group(1).strip()
        for tid in _TAIL_ID_RE.findall(raw_line):
            tid_low = tid.lower()
            if tid_low not in closed_ids:
                closed_ids.append(tid_low)
    return open_items[:3], closed_ids


def parse_promote_tails(summary_text: str) -> list[str]:
    """Extract up to MAX_L2_PROMOTES tail IDs from PROMOTE_TAILS: lines in L2 summary text."""
    text = str(summary_text or "")
    if not text.strip():
        return []
    promote_ids: list[str] = []
    for m in _PROMOTE_TAILS_LINE_RE.finditer(text):
        raw_line = m.group(1).strip()
        if not raw_line or raw_line.lower() in _EMPTY_PLACEHOLDERS:
            continue
        for tid in _TAIL_ID_RE.findall(raw_line):
            tid_low = tid.lower()
            if tid_low not in promote_ids:
                promote_ids.append(tid_low)
                if len(promote_ids) >= MAX_L2_PROMOTES:
                    return promote_ids
    return promote_ids[:MAX_L2_PROMOTES]


def ingest_from_summary(
    uid: str,
    summary_text: str,
    source_ref: str = "",
    project: str = "inbox",
    chain_id: str = "",
    is_l1: bool = True,
    turn_n: int = 0,
    now: Any = None,
    sensitive: Any = None,
    shown_ids: Any = None,
) -> dict[str, Any]:
    """Parse OPEN_TAILS / CLOSED_TAILS / PROMOTE_TAILS from L1/L2 summary, advance age, and archive on L2."""
    empty: dict[str, Any] = {"added": [], "refreshed": [], "closed": [], "promoted": [], "archived": []}
    if not enabled() or not uid or not summary_text:
        return empty
    ch = _norm_chain(chain_id)
    proj = _norm_project(project)
    open_items, closed_ids = parse_summary_tails(summary_text)
    promote_ids = parse_promote_tails(summary_text) if not is_l1 else []
    now_str = _utc_str(now)
    added: list[str] = []
    refreshed: list[str] = []
    closed: list[str] = []
    promoted: list[str] = []
    archived: list[str] = []
    warnings: list[str] = []
    brake_protected: set[str] = set()
    try:
        # Handle L2 PROMOTE_TAILS first (closing DB conn around board.act to avoid SQLite lock).
        if not is_l1 and promote_ids:
            from app import board as _bd
            for tid in promote_ids:
                if tid in closed_ids:
                    continue
                c_p = _conn(uid)
                try:
                    row = c_p.execute(
                        "SELECT text, project FROM open_tails "
                        "WHERE id=? AND status IN ('open', 'faded') AND COALESCE(promoted_to, '') = '' AND chain_id=?",
                        (tid, ch),
                    ).fetchone()
                finally:
                    c_p.close()
                if not row:
                    continue
                tail_text, tail_proj = str(row[0]), _norm_project(row[1] or proj)
                n_todo = _count_open_project_todos(uid, tail_proj, ch)
                if n_todo >= L2_PROMOTE_TODO_BRAKE:
                    brake_protected.add(tid)
                    msg = (
                        f"promote brake: project {tail_proj} already has {n_todo} open todo tasks "
                        f"(>= {L2_PROMOTE_TODO_BRAKE}); skipped promoting {tid}"
                    )
                    if msg not in warnings:
                        warnings.append(msg)
                    continue
                try:
                    res = _bd.act(
                        uid,
                        action="add",
                        kind="task",
                        priority=3,
                        title=tail_text,
                        project=tail_proj,
                        chain_id=ch,
                    )
                    bid = str((res or {}).get("id") or "")
                except Exception as exc:
                    brake_protected.add(tid)
                    warnings.append(f"promote skipped for {tid}: {exc}")
                    bid = ""
                if bid:
                    c_u = _conn(uid)
                    try:
                        c_u.execute(
                            "UPDATE open_tails SET status='promoted', promoted_to=?, updated_at=? WHERE id=?",
                            (bid, now_str, tid),
                        )
                        c_u.commit()
                    finally:
                        c_u.close()
                    promoted.append(tid)

        c = _conn(uid)
        try:
            # 1. Close explicitly resolved tails (strict chain isolation; open or faded).
            for tid in closed_ids:
                cur = c.execute(
                    "UPDATE open_tails SET status='done', updated_at=? "
                    "WHERE id=? AND status IN ('open', 'faded') AND chain_id=?",
                    (now_str, tid, ch),
                )
                if cur.rowcount:
                    closed.append(tid)

            # 2. Age untouched open tails on L1 acceptance (before refresh/add).
            if is_l1:
                c.execute(
                    "UPDATE open_tails SET l1_cycles_age = l1_cycles_age + 1 "
                    "WHERE status='open' AND chain_id=?",
                    (ch,),
                )

            # 3. Add or refresh OPEN_TAILS items.
            for item in open_items:
                st, tid = _add_or_refresh_conn(
                    c,
                    item,
                    project=proj,
                    chain_id=ch,
                    source_ref=source_ref,
                    turn_n=turn_n,
                    now=now,
                    sensitive=sensitive,
                )
                if st == "added" and tid:
                    added.append(tid)
                elif st == "refreshed" and tid:
                    refreshed.append(tid)

            # 4. Quiet expiration on L1; silent permanent auto-archive on L2.
            expire_stale(c, chain_id=ch, now=now)
            if not is_l1:
                keep_ids = set(added) | set(refreshed) | set(closed) | set(promoted) | brake_protected
                # Only tails actually shown to the reviewer (l2_candidates) may be archived.
                if shown_ids is None:
                    shown = {
                        str(r[0])
                        for r in c.execute(
                            "SELECT id FROM open_tails WHERE chain_id=? AND l2_shown=1", (ch,)
                        ).fetchall()
                    }
                else:
                    shown = {str(x) for x in shown_ids}
                cand_rows = c.execute(
                    "SELECT id FROM open_tails WHERE chain_id=? AND ("
                    "status='faded' OR (status='open' AND l1_cycles_age >= 1))",
                    (ch,),
                ).fetchall()
                if shown:
                    c.execute(
                        "UPDATE open_tails SET shown_count=CASE WHEN COALESCE(shown_count,0)<1 THEN 1 ELSE shown_count END "
                        "WHERE id IN (%s)" % ",".join("?" * len(shown)),
                        list(shown),
                    )
                shown_n = {
                    str(r[0]): int(r[1] or 0)
                    for r in c.execute(
                        "SELECT id, COALESCE(shown_count, 0) FROM open_tails WHERE chain_id=?", (ch,)
                    ).fetchall()
                }
                to_archive = [
                    str(r[0])
                    for r in cand_rows
                    if str(r[0]) not in keep_ids
                    and str(r[0]) in shown
                    and shown_n.get(str(r[0]), 0) >= 1
                ]
                if to_archive:
                    q = "UPDATE open_tails SET status='archived', updated_at=? WHERE id IN (%s)" % ",".join(
                        "?" * len(to_archive)
                    )
                    c.execute(q, [now_str] + to_archive)
                    archived.extend(to_archive)
                c.execute("UPDATE open_tails SET l2_shown=0 WHERE chain_id=? AND l2_shown<>0", (ch,))
            c.commit()
        finally:
            c.close()
    except Exception:
        return empty
    out: dict[str, Any] = {
        "added": added,
        "refreshed": refreshed,
        "closed": closed,
        "promoted": promoted,
        "archived": archived,
    }
    if warnings:
        out["warning"] = "; ".join(warnings)
    return out


def l2_candidates(uid: str, chain_id: str = "", project: str = "", now: Any = None) -> list[dict[str, Any]]:
    """Compact ranked L2 funnel candidates (max MAX_L2_CANDIDATES=5) from open + faded tails within 14d."""
    if not enabled() or not uid:
        return []
    ch = _norm_chain(chain_id)
    now_ts = _now_ts(now)
    now_str = _utc_str(now_ts)
    cutoff_14d = datetime.fromtimestamp(
        now_ts - L2_CANDIDATE_TTL_DAYS * 86400, timezone.utc
    ).strftime("%Y-%m-%d %H:%M:%S")
    try:
        c = _conn(uid)
        try:
            expire_stale(c, chain_id=ch, now=now)
            if project:
                proj = _norm_project(project)
                rows = c.execute(
                    "SELECT id, text, norm_tokens, task_refs, status, COALESCE(mention_count, 1), "
                    "shown_count, updated_at, rowid "
                    "FROM open_tails WHERE status IN ('open', 'faded') AND chain_id=? AND project=? "
                    "AND updated_at > ?",
                    (ch, proj, cutoff_14d),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT id, text, norm_tokens, task_refs, status, COALESCE(mention_count, 1), "
                    "shown_count, updated_at, rowid "
                    "FROM open_tails WHERE status IN ('open', 'faded') AND chain_id=? "
                    "AND updated_at > ?",
                    (ch, cutoff_14d),
                ).fetchall()

            valid = []
            dirty = False
            for r_id, r_text, r_norm, r_trefs, r_status, r_mentions, r_shown, r_upd, r_rowid in rows:
                st = str(r_status or "open")
                mentions = int(r_mentions or 1)
                shown = int(r_shown or 0)
                # Drop consciously ignored runtime noise: faded + mention_count==1 + shown_count>=2.
                if st == "faded" and mentions == 1 and shown >= 2:
                    continue
                toks = set(str(r_norm or "").split()) if r_norm else _tokenize(r_text)
                trefs = [x.strip() for x in str(r_trefs or "").split(",") if x.strip()]
                res_st, res_bid = _board_suppression_resolution(c, str(r_text or ""), toks, trefs, ch)
                if res_st == "done":
                    c.execute("UPDATE open_tails SET status='done', updated_at=? WHERE id=?", (now_str, r_id))
                    dirty = True
                    continue
                if res_st == "promoted":
                    c.execute(
                        "UPDATE open_tails SET status='promoted', promoted_to=?, updated_at=? WHERE id=?",
                        (res_bid, now_str, r_id),
                    )
                    dirty = True
                    continue
                valid.append((
                    str(r_id),
                    str(r_text or ""),
                    st,
                    mentions,
                    bool(trefs),
                    shown,
                    str(r_upd or ""),
                    int(r_rowid or 0),
                ))
            if dirty:
                c.commit()
            else:
                c.commit()
        finally:
            c.close()

        # Rank: open > mention_count>=2 > task_refs > shown_count==0 > updated_at DESC
        valid.sort(
            key=lambda item: (
                1 if item[2] == "open" else 0,
                1 if item[3] >= 2 else 0,
                1 if item[4] else 0,
                1 if item[5] == 0 else 0,
                item[6],
                item[7],
            ),
            reverse=True,
        )
        top = valid[:MAX_L2_CANDIDATES]
        try:
            c2 = _conn(uid)
            try:
                c2.execute("UPDATE open_tails SET l2_shown=0 WHERE chain_id=? AND l2_shown<>0", (ch,))
                if top:
                    c2.execute(
                        "UPDATE open_tails SET l2_shown=1, "
                        "shown_count=CASE WHEN COALESCE(shown_count,0)<1 THEN 1 ELSE shown_count END "
                        "WHERE id IN (%s)" % ",".join("?" * len(top)),
                        [item[0] for item in top],
                    )
                c2.commit()
            finally:
                c2.close()
        except Exception:
            pass
        return [
            {"id": item[0], "text": item[1], "state": item[2], "seen_l1": item[3]}
            for item in top
        ]
    except Exception:
        return []


def active_for_review(uid: str, chain_id: str = "", project: str = "", now: Any = None) -> list[dict[str, Any]]:
    """Compact list of active open tails for L1/L2 package review (max MAX_ACTIVE_TAILS)."""
    if not enabled() or not uid:
        return []
    ch = _norm_chain(chain_id)
    try:
        c = _conn(uid)
        try:
            expire_stale(c, chain_id=ch, now=now)
            c.commit()
            if project:
                proj = _norm_project(project)
                rows = c.execute(
                    "SELECT id, text, l1_cycles_age FROM open_tails "
                    "WHERE status='open' AND chain_id=? AND project=? "
                    "ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                    (ch, proj, MAX_ACTIVE_TAILS),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT id, text, l1_cycles_age FROM open_tails "
                    "WHERE status='open' AND chain_id=? "
                    "ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                    (ch, MAX_ACTIVE_TAILS),
                ).fetchall()
        finally:
            c.close()
        return [
            {"id": str(r[0]), "text": str(r[1]), "age_l1": int(r[2] or 0)}
            for r in rows
        ]
    except Exception:
        return []


def auto_close_by_task(uid: str, item_id: str, chain_id: str = "", now: Any = None) -> int:
    """Auto-close open tails referencing a board task when that task is done/cancelled."""
    if not enabled() or not uid or not item_id:
        return 0
    tid_target = str(item_id).strip()
    if not tid_target:
        return 0
    ch = _norm_chain(chain_id)
    now_str = _utc_str(now)
    closed = 0
    try:
        c = _conn(uid)
        try:
            rows = c.execute(
                "SELECT id, task_refs FROM open_tails WHERE status IN ('open', 'faded') AND chain_id=? AND task_refs != ''",
                (ch,),
            ).fetchall()
            for tail_id, refs_csv in rows:
                refs = [x.strip() for x in str(refs_csv or "").split(",") if x.strip()]
                if tid_target in refs:
                    c.execute(
                        "UPDATE open_tails SET status='done', updated_at=? WHERE id=?",
                        (now_str, tail_id),
                    )
                    closed += 1
            if closed:
                c.commit()
        finally:
            c.close()
    except Exception:
        return 0
    return closed


def auto_promote_matching(
    uid: str,
    project: str,
    text: str,
    board_item_id: str,
    chain_id: str = "",
    now: Any = None,
) -> int:
    """Auto-promote open tails matching a newly added board item (Jaccard >= 0.55)."""
    if not enabled() or not uid or not text or not board_item_id:
        return 0
    board_tokens = _tokenize(text)
    if not board_tokens:
        return 0
    ch = _norm_chain(chain_id)
    now_str = _utc_str(now)
    promoted = 0
    try:
        c = _conn(uid)
        try:
            rows = c.execute(
                "SELECT id, text, norm_tokens FROM open_tails WHERE status IN ('open', 'faded') AND chain_id=?",
                (ch,),
            ).fetchall()
            for tail_id, tail_text, norm_str in rows:
                ttoks = set(str(norm_str or "").split()) if norm_str else _tokenize(tail_text)
                if _jaccard(board_tokens, ttoks) >= DEDUP_JACCARD:
                    c.execute(
                        "UPDATE open_tails SET status='promoted', promoted_to=?, updated_at=? WHERE id=?",
                        (str(board_item_id), now_str, tail_id),
                    )
                    promoted += 1
            if promoted:
                c.commit()
        finally:
            c.close()
    except Exception:
        return 0
    return promoted


def parse_tail_note(raw: str) -> tuple[str, dict[str, Any] | None]:
    """Parse note='tail done|drop|promote <id>' or 'tail: <text>'."""
    s = str(raw or "").strip()
    if not s or s == "-":
        return "noop", None
    m = _NOTE_DONE_RE.match(s)
    if m:
        return "done", {"id": m.group(1).lower()}
    m = _NOTE_DROP_RE.match(s)
    if m:
        return "drop", {"id": m.group(1).lower()}
    m = _NOTE_PROMOTE_RE.match(s)
    if m:
        kind = (m.group(1) or "task").lower()
        return "promote", {"id": m.group(2).lower(), "kind": kind}
    m = _NOTE_ADD_RE.match(s)
    if m:
        body = m.group(1).strip()
        if body:
            return "add", {"text": body}
    return "noop", None


def _exec_tail_note(
    uid: str,
    op: str,
    payload: dict[str, Any],
    project: str,
    chain_id: str,
    turn_no: int,
    now: Any,
    sensitive: Any = None,
) -> dict[str, Any] | None:
    ch = _norm_chain(chain_id)
    proj = _norm_project(project)
    now_str = _utc_str(now)
    if op == "done":
        tid = payload["id"]
        c = _conn(uid)
        try:
            cur = c.execute(
                "UPDATE open_tails SET status='done', updated_at=? WHERE id=? AND status IN ('open', 'faded') AND chain_id=?",
                (now_str, tid, ch),
            )
            c.commit()
            return {"op": "done", "id": tid, "ok": bool(cur.rowcount)}
        finally:
            c.close()
    if op == "drop":
        tid = payload["id"]
        c = _conn(uid)
        try:
            cur = c.execute(
                "UPDATE open_tails SET status='dismissed', updated_at=? WHERE id=? AND status IN ('open', 'faded') AND chain_id=?",
                (now_str, tid, ch),
            )
            c.commit()
            return {"op": "drop", "id": tid, "ok": bool(cur.rowcount)}
        finally:
            c.close()
    if op == "promote":
        tid = payload["id"]
        kind = payload.get("kind") or "task"
        c = _conn(uid)
        try:
            row = c.execute(
                "SELECT text, project FROM open_tails "
                "WHERE id=? AND status IN ('open', 'faded') AND COALESCE(promoted_to, '') = '' AND chain_id=?",
                (tid, ch),
            ).fetchone()
        finally:
            c.close()
        if not row:
            return {"op": "promote", "id": tid, "ok": False}
        tail_text, tail_proj = str(row[0]), _norm_project(row[1] or proj)
        if kind == "task":
            n_todo = _count_open_project_todos(uid, tail_proj, ch)
            if n_todo >= L2_PROMOTE_TODO_BRAKE:
                return {
                    "op": "promote",
                    "id": tid,
                    "ok": False,
                    "warning": (
                        f"promote brake: project {tail_proj} already has {n_todo} open todo tasks "
                        f"(>= {L2_PROMOTE_TODO_BRAKE})"
                    ),
                }
        from app import board as _bd
        res = _bd.act(
            uid,
            action="add",
            kind=kind,
            priority=3 if kind == "task" else None,
            title=tail_text,
            text=tail_text if kind == "note" else "",
            project=tail_proj,
            chain_id=ch,
        )
        bid = str((res or {}).get("id") or "")
        c = _conn(uid)
        try:
            c.execute(
                "UPDATE open_tails SET status='promoted', promoted_to=?, updated_at=? WHERE id=?",
                (bid, now_str, tid),
            )
            c.commit()
        finally:
            c.close()
        return {"op": "promote", "id": tid, "board_item_id": bid, "ok": bool(bid)}
    if op == "add":
        tid, st = add_tail(
            uid,
            payload["text"],
            project=proj,
            chain_id=ch,
            source_ref="manual",
            turn_n=turn_no,
            now=now,
            sensitive=sensitive,
        )
        return {"op": "add", "id": tid, "status": st, "ok": st in ("added", "refreshed")}
    return None


def _detect_trigger(
    ctx: dict[str, Any],
    resp: dict[str, Any],
    step_one: bool,
    idle_due: bool,
) -> str:
    if step_one:
        return "step_one"
    if idle_due or bool(resp.get("idle_delta")):
        return "idle_delta"
    msg = str(ctx.get("message") or "")
    if msg and TAIL_CHECK_INTENT_RE.search(msg):
        return "next_intent"
    if ctx.get("task_done") is True:
        return "task_close"
    note = str(ctx.get("note") or "")
    if note and note != "-":
        try:
            from app import board as _bd
            if _bd.parse_note(note).get("op") in ("done", "cancel"):
                return "task_close"
        except Exception:
            pass
    return ""


def apply(
    resp: dict[str, Any],
    uid: str,
    ctx: dict[str, Any],
    st: dict[str, Any],
    turn_no: int = 0,
    step_one: bool = False,
    idle_due: bool = False,
    is_second_turn: bool = False,
    slot: dict[str, Any] | None = None,
    is_heavy_slot: bool = False,
    mandatory_count: int | None = None,
    now: Any = None,
) -> dict[str, Any]:
    """Process note='tail ...' shortcuts and surface open_tails ONLY on boundary triggers."""
    if not enabled() or not uid or not isinstance(resp, dict):
        return resp
    ctx = ctx if isinstance(ctx, dict) else {}
    st = st if isinstance(st, dict) else {}
    ch = _norm_chain(ctx.get("chain") or ctx.get("chain_id") or "")
    proj = _norm_project(ctx.get("active_project") or resp.get("active_project") or "inbox")
    note = ctx.get("note") or "-"

    # 1. Handle explicit note='tail ...' shortcuts.
    acted = False
    try:
        op, payload = parse_tail_note(note)
        if op != "noop" and payload is not None:
            if resp.get("saved") is not False and resp.get("verdict") != "revise":
                res = _exec_tail_note(
                    uid, op, payload, project=proj, chain_id=ch,
                    turn_no=int(turn_no or 0), now=now, sensitive=ctx.get("sensitive"),
                )
                if res is not None:
                    resp["tail_result"] = res
                    acted = True
                    st["tail_ignore_streak"] = 0
                    st["tail_pending"] = False
    except Exception:
        pass

    # 2. Update fatigue streak if previous surface was ignored.
    if (
        not acted
        and not is_second_turn
        and st.get("tail_pending")
        and int(turn_no or 0) > int(st.get("tail_last_shown_turn") or 0)
    ):
        st["tail_ignore_streak"] = int(st.get("tail_ignore_streak") or 0) + 1
        st["tail_pending"] = False

    # 3. Hard suppression gates: 0 tokens on Step 2, revise, chat mode, >=2 mandatory, heavy slots.
    if is_second_turn:
        resp.pop("open_tails", None)
        return resp
    if resp.get("verdict") == "revise":
        return resp
    if str(ctx.get("topic_mode") or resp.get("topic_mode") or "").strip().lower() == "chat":
        return resp
    eff_mandatory = (
        int(mandatory_count)
        if mandatory_count is not None
        else len((resp.get("guidance") or {}).get("mandatory") or [])
    )
    if eff_mandatory >= 2:
        return resp
    if not step_one:
        if is_heavy_slot:
            return resp
        if slot:
            try:
                from app.turn_layer import is_heavy_cadence_slot
                if is_heavy_cadence_slot(slot, step_one=False):
                    return resp
            except Exception:
                pass

    # 4. Boundary trigger detection (0 tokens on normal mid-task turns).
    trigger = _detect_trigger(ctx, resp, step_one=bool(step_one), idle_due=bool(idle_due))
    if not trigger:
        return resp

    # 5. Cooldown and fatigue gating.
    if trigger == "step_one":
        st["tail_ignore_streak"] = 0
    elif trigger != "next_intent":
        streak = int(st.get("tail_ignore_streak") or 0)
        cooldown = TAIL_COOLDOWN_FATIGUE if streak >= TAIL_FATIGUE_THRESHOLD else TAIL_COOLDOWN_NORMAL
        last_shown = int(st.get("tail_last_shown_turn") or 0)
        if last_shown > 0 and (int(turn_no or 0) - last_shown) < cooldown:
            return resp

    # 6. Fetch up to MAX_SHOWN_TAILS open tails for this chain.
    try:
        c = _conn(uid)
        try:
            expire_stale(c, chain_id=ch, now=now)
            rows = c.execute(
                "SELECT id, text, l1_cycles_age, project FROM open_tails "
                "WHERE status='open' AND chain_id=? "
                "ORDER BY CASE WHEN project=? THEN 0 ELSE 1 END, updated_at DESC, rowid DESC "
                "LIMIT ?",
                (ch, proj, MAX_SHOWN_TAILS),
            ).fetchall()
            if not rows:
                c.commit()
                return resp

            items = []
            shown_ids = []
            for r_id, r_text, r_age, _r_proj in rows:
                shown_ids.append(str(r_id))
                age_l1 = int(r_age or 0)
                age_tag = f" ({age_l1} L1 ago)" if age_l1 > 0 else ""
                items.append(f"{r_id}: {r_text}{age_tag}")

            payload_out: dict[str, Any] = {"trigger": trigger, "items": items}
            if not st.get("tail_hint_sent"):
                payload_out["hint"] = _HINT_TEXT

            resp["open_tails"] = payload_out

            # Respect token budget: drop open_tails first if it would overflow.
            try:
                from app.turn_layer import TOKEN_NORMAL, TOKEN_STEP_ONE, estimate_tokens
                cap = float(TOKEN_STEP_ONE if step_one else TOKEN_NORMAL)
                if estimate_tokens(resp) > cap + 1.0:
                    resp.pop("open_tails", None)
                    c.commit()
                    return resp
            except Exception:
                pass

            for sid in shown_ids:
                c.execute(
                    "UPDATE open_tails SET shown_count = shown_count + 1, last_shown_turn = ? WHERE id=?",
                    (int(turn_no or 0), sid),
                )
            c.commit()
        finally:
            c.close()

        st["tail_last_shown_turn"] = int(turn_no or 0)
        st["tail_pending"] = True
        st["tail_hint_sent"] = True
    except Exception:
        resp.pop("open_tails", None)
    return resp
