"""Which delivered facts the answer actually used.

used_ev_log is created on the connection that is passed in.
delivered is a JSON list of ids and starts with used NULL.
A failure here never raises into the turn.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone

UTILITY_WINDOW_TURNS = 200
UTILITY_HALF_LIFE_DAYS = 30.0
UTILITY_MIN = 0.75
UTILITY_MAX = 1.20
UTILITY_PENALTY_MIN_DELIVERED = 6

_IMMUNE_KINDS = frozenset({
    "critical", "critical_auto", "profile", "decision", "prohibition",
    "preference", "identity", "rule", "board", "board_item", "board_task",
    "folder", "map",
})
_IMMUNE_ID_PREFIXES = (
    "critical:", "critical_", "crit:", "crit_",
    "prof:", "profile:", "profile_", "p_",
    "board:", "map_", "folder_", "conn_",
    "cube_const_", "cube_skill_const",
)
_IMMUNE_TEXT_PREFIXES = (
    "[critical", "[decision]", "[profile]", "[prohibition]", "[rule]", "[board]",
)
_BOARD_TASK_ID_RE = re.compile(r"^(?:T\d+|n_[0-9a-f]{6})$")
_REMEMBER_NS_RE = re.compile(r"remember_(\d{15,20})")

_TOK = re.compile(r"[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё0-9_]{4,}")
_STOP = {
    "about", "after", "again", "which", "there", "their", "would", "could", "should",
    "these", "those", "other", "where", "while", "because", "before", "through",
    "during", "without", "within", "something", "anything", "everything", "another",
    "очень", "когда", "чтобы", "этого", "этой", "этом", "только", "можно", "нужно",
    "после", "перед", "между", "также", "тоже", "будет", "были", "было", "есть",
}


def _bare(ev):
    s = str(ev or "").strip()
    return s.split("::")[-1] if s else ""


def _tokens(text):
    out = []
    for w in _TOK.findall(text or ""):
        lw = w.lower()
        if len(lw) >= 5 and lw not in _STOP:
            out.append(lw)
    return out


def _fact_ev(fact):
    if isinstance(fact, str):
        return _bare(fact), ""
    if not isinstance(fact, dict):
        return "", ""
    ev = _bare(fact.get("ev") or fact.get("id") or fact.get("event_id") or "")
    text = str(fact.get("text") or fact.get("fact") or fact.get("summary") or "")
    return ev, text


def _id_set(raw):
    if raw is None or raw == "":
        return set()
    if isinstance(raw, (list, tuple, set)):
        return {_bare(x) for x in raw if _bare(x)}
    return {_bare(x) for x in re.split(r"[,|\s]+", str(raw)) if _bare(x)}


def match_used(answer, facts, used_fact_ids=None):
    """Ids whose text shares >=2 rare words (len>=5) with the answer, or an explicit id."""
    try:
        text = str(answer or "")
        low = text.lower()
        aw = set(_tokens(text))
        wanted = _id_set(used_fact_ids)
        used, seen = [], set()
        for fact in facts or []:
            ev, body = _fact_ev(fact)
            if not ev or ev in seen:
                continue
            hit = False
            if ev in wanted or _bare(ev) in wanted:
                hit = True
            if ev.lower() in low or ("[ev:%s]" % ev) in low:
                hit = True
            if len(aw & set(_tokens(body))) >= 2:
                hit = True
            if hit:
                seen.add(ev)
                used.append(ev)
        return used
    except Exception:
        return []


def _ensure(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS used_ev_log ("
        "turn_ref TEXT PRIMARY KEY, delivered TEXT, used TEXT, facts TEXT, ts REAL)"
    )
    try:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(used_ev_log)").fetchall()}
        if "ts" not in cols:
            conn.execute("ALTER TABLE used_ev_log ADD COLUMN ts REAL")
    except Exception:
        pass


def log_delivered(conn, turn_ref, facts, now=None):
    """Store delivered ids (used stays NULL). Empty facts and a null conn are ignored."""
    try:
        if conn is None or not str(turn_ref or "").strip():
            return
        ids, stored, seen = [], [], set()
        for fact in facts or []:
            ev, body = _fact_ev(fact)
            if not ev or ev in seen:
                continue
            seen.add(ev)
            ids.append(ev)
            stored.append({"ev": ev, "text": body})
        _ensure(conn)
        now_ts = time.time() if now is None else float(now)
        payload_ids = json.dumps(ids, separators=(",", ":"))
        payload_facts = json.dumps(stored, separators=(",", ":"), ensure_ascii=False)
        conn.execute(
            "INSERT INTO used_ev_log(turn_ref, delivered, used, facts, ts) VALUES(?, ?, NULL, ?, ?) "
            "ON CONFLICT(turn_ref) DO UPDATE SET delivered=excluded.delivered, facts=excluded.facts, "
            "ts=COALESCE(used_ev_log.ts, excluded.ts)",
            (str(turn_ref), payload_ids, payload_facts, now_ts),
        )
        conn.commit()
    except Exception:
        return


def log_used(conn, turn_ref, answer, used_fact_ids=None):
    """Fill used for a turn that was already delivered. Never raises."""
    try:
        if conn is None or not str(turn_ref or "").strip():
            return
        if not str(answer or "").strip():
            return
        _ensure(conn)
        row = conn.execute(
            "SELECT facts FROM used_ev_log WHERE turn_ref=?", (str(turn_ref),)
        ).fetchone()
        if not row:
            return
        try:
            facts = json.loads(row[0] or "[]")
        except Exception:
            facts = []
        used = match_used(answer, facts, used_fact_ids=used_fact_ids)
        conn.execute(
            "UPDATE used_ev_log SET used=? WHERE turn_ref=?",
            (json.dumps(used, separators=(",", ":")), str(turn_ref)),
        )
        conn.commit()
        try:
            from app.breadcrumbs import link as _link
            _link(conn, used, str(turn_ref), kind="usage")
        except Exception:
            pass
    except Exception:
        return


def _db_path():
    p = (os.environ.get("SKV_USED_EV_DB") or "").strip()
    if p:
        return p
    try:
        d = "/data/skv/metadata_store"
        if os.path.isdir(d):
            return os.path.join(d, "used_ev.db")
    except Exception:
        return ""
    return ""


def _with_db(fn):
    try:
        path = _db_path()
        if not path:
            return
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(path, timeout=5)
        try:
            fn(conn)
        finally:
            conn.close()
    except Exception:
        return


def note_delivered(turn_ref, facts):
    """Delivery hook. No-ops when there is nowhere to write. Never raises."""
    def _run(conn):
        log_delivered(conn, turn_ref, facts)
    _with_db(_run)


def note_used(turn_ref, answer, used_fact_ids=None):
    """Answer/recap hook. Never raises."""
    def _run(conn):
        log_used(conn, turn_ref, answer, used_fact_ids=used_fact_ids)
    _with_db(_run)


_HIT_LINE = re.compile(r"\[(m\d+|f\d+)\s+ev:([^\]\s]+)")


def _ensure_hits(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS hit_map ("
        "session TEXT NOT NULL, short_id TEXT NOT NULL, event_id TEXT NOT NULL, "
        "turn_ref TEXT, PRIMARY KEY(session, short_id))"
    )


def _as_map(hits):
    """short id -> event id from a map, memory.hits lines, or {id, event_id} rows."""
    if isinstance(hits, dict):
        return {str(k): str(v) for k, v in hits.items() if str(k) and str(v)}
    out = {}
    for i, hit in enumerate(hits or [], 1):
        if isinstance(hit, dict):
            sid = str(hit.get("id") or hit.get("sid") or "").strip()
            eid = str(hit.get("event_id") or hit.get("ev") or "").strip()
            if eid and not sid:
                sid = "m%d" % i
            if sid and eid:
                out[sid] = eid
            continue
        found = _HIT_LINE.search(str(hit or ""))
        if found:
            out[found.group(1)] = found.group(2)
    return out


def _tokens(raw):
    if raw is None or raw == "" or raw == []:
        return []
    if isinstance(raw, (list, tuple)):
        items = raw
    else:
        text = str(raw).strip()
        if text.startswith("["):
            try:
                items = json.loads(text)
            except Exception:
                items = re.split(r"[\s,]+", text)
        else:
            items = re.split(r"[\s,]+", text)
    out = []
    for one in items or []:
        tok = str(one or "").strip()
        if tok.startswith("+"):
            tok = tok[1:].strip()
        if tok:
            out.append(tok)
    return out


def note_turn_usage(session, turn_ref, used_ids, hits=None):
    """Remember this turn's m1/m2 map and write used_ids into used_ev_log and event_links.

    Resolves against the previous map first, then this turn's hits. An empty answer
    still writes. Never raises.
    """
    def _run(conn):
        current = _as_map(hits)
        tokens = _tokens(used_ids)
        if not current and not tokens:
            return
        _ensure(conn)
        _ensure_hits(conn)
        sess = str(session or "")
        prev = {}
        try:
            rows = conn.execute(
                "SELECT short_id, event_id FROM hit_map WHERE session=?", (sess,)
            ).fetchall()
            prev = {r[0]: r[1] for r in rows}
        except Exception:
            prev = {}
        resolved, seen = [], set()
        for tok in tokens:
            eid = prev.get(tok) or current.get(tok) or ""
            if not eid and tok not in prev and not re.fullmatch(r"[mf]\d+", tok):
                eid = tok
            eid = str(eid or "").strip()
            if not eid or eid in seen:
                continue
            seen.add(eid)
            resolved.append(eid)
        ref = str(turn_ref or sess or "turn")
        if resolved:
            row = conn.execute(
                "SELECT 1 FROM used_ev_log WHERE turn_ref=?", (ref,)
            ).fetchone()
            payload = json.dumps(resolved, separators=(",", ":"))
            if row:
                conn.execute(
                    "UPDATE used_ev_log SET used=? WHERE turn_ref=?", (payload, ref)
                )
            else:
                conn.execute(
                    "INSERT INTO used_ev_log(turn_ref, delivered, used, facts, ts) VALUES(?,?,?,?,?)",
                    (ref, payload, payload, "[]", time.time()),
                )
            conn.commit()
            try:
                from app.breadcrumbs import link as _link
                _link(conn, resolved, ref, kind="usage")
            except Exception:
                pass
        for sid, eid in current.items():
            conn.execute(
                "INSERT INTO hit_map(session, short_id, event_id, turn_ref) VALUES(?,?,?,?) "
                "ON CONFLICT(session, short_id) DO UPDATE SET event_id=excluded.event_id, turn_ref=excluded.turn_ref",
                (sess, sid, eid, ref),
            )
        if current and not resolved:
            log_delivered(conn, ref, [{"ev": eid, "text": sid} for sid, eid in current.items()])
        conn.commit()
    _with_db(_run)


def _row_timestamp(turn_ref, ts_val) -> float | None:
    if ts_val is not None and ts_val != "":
        if isinstance(ts_val, (int, float)):
            v = float(ts_val)
            return v if v > 0 else None
        s = str(ts_val).strip()
        try:
            v = float(s)
            if v > 0:
                return v
        except ValueError:
            pass
        clean = s.replace("T", " ").replace("Z", "").split(".", 1)[0]
        try:
            return datetime.strptime(clean[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            pass
    m = _REMEMBER_NS_RE.search(str(turn_ref or ""))
    if m:
        try:
            sec = int(m.group(1)) / 1e9
            if 1e9 <= sec <= 5e9:
                return sec
        except Exception:
            pass
    return None


def is_immune_item(item, kind: str = "", layer: str = "", source: str = "") -> bool:
    """Return True if item has FULL IMMUNITY from utility penalty (critical, profile, board)."""
    for tag in (kind, layer, source):
        if str(tag or "").strip().lower() in _IMMUNE_KINDS:
            return True
    raw_id = ""
    if isinstance(item, dict):
        for k in ("kind", "layer", "source", "why", "slot"):
            if str(item.get(k) or "").strip().lower() in _IMMUNE_KINDS:
                return True
        if (
            item.get("is_critical")
            or item.get("critical")
            or item.get("is_constitutional")
            or item.get("auto")
            or (isinstance(item.get("metadata"), dict) and item["metadata"].get("auto"))
        ):
            return True
        text = str(
            item.get("text")
            or item.get("fact")
            or item.get("summary")
            or item.get("essence")
            or ""
        )
        if ">>> " in text or text.lstrip().startswith(">>>"):
            return True
        low_text = text.lstrip().lower()
        if any(low_text.startswith(p) for p in _IMMUNE_TEXT_PREFIXES):
            return True
        raw_id = str(
            item.get("ev")
            or item.get("event_id")
            or item.get("cube_id")
            or item.get("id")
            or ""
        ).strip()
    else:
        raw_id = str(item or "").strip()

    for cand in (raw_id, _bare(raw_id)):
        if not cand:
            continue
        low = cand.lower()
        if any(low.startswith(p) for p in _IMMUNE_ID_PREFIXES):
            return True
        if _BOARD_TASK_ID_RE.match(cand):
            return True
    return False


def bayesian_smoothed_rate(used: float, delivered: float) -> float:
    """Bayesian smoothed rate u = (used + 1) / (delivered + 3), prior mean = 1/3."""
    u = max(0.0, float(used or 0.0))
    d = max(u, float(delivered or 0.0))
    return (u + 1.0) / (d + 3.0)


def utility_factor(used: float, delivered: float, immune: bool = False) -> float:
    """Compute utility multiplier in [0.75, 1.20] from Bayesian rate (used + 1) / (delivered + 3).

    - Full immunity (critical, profile, board) -> 1.0 (never penalized).
    - Penalty (< 1.0, down to 0.75) applies ONLY when delivered >= 6 and used == 0.
    - Proven items (used > 0 above prior) get a mild boost up to 1.20.
    """
    if immune:
        return 1.0
    u = max(0.0, float(used or 0.0))
    d = max(u, float(delivered or 0.0))
    if d <= 0.0 and u <= 0.0:
        return 1.0
    rate = bayesian_smoothed_rate(u, d)
    # Centered at 1.0 around prior 1/3; at (used=0, delivered=6) rate=1/9 -> factor=0.75.
    factor = 1.0 + 1.125 * (rate - (1.0 / 3.0))
    if factor < 1.0:
        if not (d >= float(UTILITY_PENALTY_MIN_DELIVERED) - 1e-9 and u <= 1e-9):
            return 1.0
    return min(UTILITY_MAX, max(UTILITY_MIN, factor))


def load_utility_stats(
    conn=None,
    window: int = UTILITY_WINDOW_TURNS,
    half_life_days: float = UTILITY_HALF_LIFE_DAYS,
    now: float | None = None,
) -> dict[str, dict[str, float]]:
    """Read recent `window` (200) turns from used_ev_log with 30-day half-life decay. Never raises."""
    own_conn = False
    if conn is None:
        path = _db_path()
        if not path or not os.path.isfile(path):
            return {}
        try:
            conn = sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro", uri=True, timeout=3)
            own_conn = True
        except Exception:
            return {}

    try:
        trow = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='used_ev_log'"
        ).fetchone()
        if not trow:
            return {}
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(used_ev_log)").fetchall()}
        ts_sel = "ts" if "ts" in cols else "NULL"
        rows = conn.execute(
            f"SELECT turn_ref, delivered, used, facts, {ts_sel} "
            "FROM used_ev_log ORDER BY rowid DESC LIMIT ?",
            (max(1, int(window or UTILITY_WINDOW_TURNS)),),
        ).fetchall()
    except Exception:
        return {}
    finally:
        if own_conn and conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    if not rows:
        return {}

    now_ts = time.time() if now is None else float(now)
    hl = max(0.001, float(half_life_days or UTILITY_HALF_LIFE_DAYS))
    deliv_w: dict[str, float] = {}
    used_w: dict[str, float] = {}

    for turn_ref, raw_deliv, raw_used, raw_facts, raw_ts in rows:
        row_ts = _row_timestamp(turn_ref, raw_ts)
        if row_ts is not None and now_ts > row_ts:
            age_days = (now_ts - row_ts) / 86400.0
            w = 0.5 ** (age_days / hl)
        else:
            w = 1.0
        try:
            d_list = json.loads(raw_deliv) if raw_deliv else []
        except Exception:
            d_list = []
        try:
            u_list = json.loads(raw_used) if raw_used else []
        except Exception:
            u_list = []
        d_ids = [_bare(x) for x in (d_list if isinstance(d_list, list) else []) if _bare(x)]
        u_ids = [_bare(x) for x in (u_list if isinstance(u_list, list) else []) if _bare(x)]
        # Pure usage-ack rows written by note_turn_usage on the follow-up turn have facts='[]' and delivered==used.
        is_usage_ack_only = bool(u_ids) and str(raw_facts or "").strip() == "[]" and d_ids == u_ids
        if not is_usage_ack_only:
            for bid in dict.fromkeys(d_ids):
                deliv_w[bid] = deliv_w.get(bid, 0.0) + w
        for bid in dict.fromkeys(u_ids):
            used_w[bid] = used_w.get(bid, 0.0) + w

    stats: dict[str, dict[str, float]] = {}
    for bid in set(deliv_w) | set(used_w):
        u_val = used_w.get(bid, 0.0)
        d_val = max(u_val, deliv_w.get(bid, 0.0))
        stats[bid] = {"delivered": d_val, "used": u_val}
    return stats


def item_utility_factor(
    item,
    stats: dict[str, dict[str, float]] | None = None,
    conn=None,
    now: float | None = None,
    immune: bool = False,
    kind: str = "",
    layer: str = "",
    source: str = "",
) -> float:
    """Return utility factor in [0.75, 1.20] for a fact/cube dict or event/cube ID."""
    if immune or is_immune_item(item, kind=kind, layer=layer, source=source):
        return 1.0
    if stats is None:
        stats = load_utility_stats(conn=conn, now=now)
    if not stats:
        return 1.0
    if isinstance(item, dict):
        raw_id = str(
            item.get("ev")
            or item.get("event_id")
            or item.get("cube_id")
            or item.get("id")
            or ""
        )
    else:
        raw_id = str(item or "")
    bid = _bare(raw_id)
    if not bid or bid not in stats:
        return 1.0
    st = stats[bid]
    return utility_factor(st.get("used", 0.0), st.get("delivered", 0.0), immune=False)


def rerank_facts(
    facts: list,
    conn=None,
    now: float | None = None,
    immune_ids: set[str] | None = None,
) -> list:
    """Rerank memory fact dicts using closed-loop used_ev_log utility feedback. Never raises."""
    if not facts or len(facts) <= 1:
        return list(facts or [])
    try:
        stats = load_utility_stats(conn=conn, now=now)
        if not stats:
            return list(facts)
        imm = {_bare(x) for x in (immune_ids or set()) if _bare(x)}
        has_scores = all(isinstance(f, dict) and f.get("score") is not None for f in facts)
        decorated = []
        any_changed = False
        for idx, f in enumerate(facts):
            if not isinstance(f, dict):
                decorated.append((max(0.05, 1.0 - 0.04 * idx), -idx, f))
                continue
            bid = _bare(f.get("ev") or f.get("event_id") or f.get("id") or "")
            is_imm = (bid in imm) or is_immune_item(f)
            fac = item_utility_factor(f, stats=stats, immune=is_imm)
            if abs(fac - 1.0) > 1e-6:
                any_changed = True
            base = float(f.get("score") or 0.0) if has_scores else max(0.05, 1.0 - 0.04 * idx)
            adj = base * fac
            if has_scores and abs(fac - 1.0) > 1e-6:
                f = dict(f)
                f["score"] = round(adj, 6)
            decorated.append((adj, -idx, f))
        if not any_changed:
            return list(facts)
        decorated.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [t[2] for t in decorated]
    except Exception:
        return list(facts)
