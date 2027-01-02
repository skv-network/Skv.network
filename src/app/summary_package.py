"""T139: Complete mandatory L1 and L2 summary packages delivered via turn.

- Every 10-15 turns: L1 package with raw text + event IDs of those 10-15 turns,
  the previous L1 summary (for continuity), and a clear mandatory instruction
  for writing and saving the L1 summary (and critical lines if any).
- Every 10-15 L1 summaries: L2 package with those 10-15 L1 summaries + their IDs,
  and a clear mandatory instruction for writing and saving the L2 summary.
"""
from __future__ import annotations

from collections import Counter
import time

L1_MIN_TURNS = 10
L1_MAX_TURNS = 15
L1_TURN_TEXT_CLIP = 600
L1_PREV_TEXT_CLIP = 1000
# Whole turn texts are not clipped. Extra turns above the minimum drop when the
# batch text is past this budget, so the package is shorter at the source.
L1_PACKAGE_TEXT_BUDGET = 12000

L2_MIN_L1 = 10
L2_MAX_L1 = 15
L2_L1_TEXT_CLIP = 600

SUMMARY_LEASE_TTL_SEC = 180
L1_OWNER_PRIORITY_GRACE = 5


def _qa_whole(raw):
    """User and answer sides, uncut."""
    text = str(raw or "").strip()
    if not text:
        return "", ""
    import re
    m = re.search(
        r"(?is)^\s*(?:user|u|q)\s*:\s*(.*?)(?:\n+\s*(?:assistant|ai|agent|bot|a)\s*:\s*(.*))?$",
        text,
    )
    if m:
        return " ".join((m.group(1) or "").split()), " ".join((m.group(2) or "").split())
    parts = [p.strip() for p in text.split("\n") if p.strip()]
    if len(parts) >= 2:
        return " ".join(parts[0].split()), " ".join(" ".join(parts[1:]).split())
    return " ".join(text.split()), ""


def _short_eid(eid: str) -> str:
    s = str(eid or "").strip()
    return s.split("::")[-1] if "::" in s else s


def _trim(text: str, cap: int) -> str:
    s = " ".join(str(text or "").split())
    if len(s) <= cap:
        return s
    return s[: max(1, cap - 1)].rstrip() + "…"


def _fit_l1_batch(turns, source_ids):
    """Keep every turn under the minimum. Drop the newest extras once the text is over budget."""
    turns = list(turns)
    source_ids = list(source_ids)
    if len(turns) <= L1_MIN_TURNS:
        return turns, source_ids
    total = sum(len(str(t.get("text") or "")) for t in turns)
    while len(turns) > L1_MIN_TURNS and total > L1_PACKAGE_TEXT_BUDGET:
        total -= len(str(turns[-1].get("text") or ""))
        turns.pop()
        if source_ids:
            source_ids.pop()
    return turns, source_ids


def _event_time(uid, raw):
    try:
        from app.server_time import format_event_time
        return format_event_time(uid, raw)
    except Exception:
        return str(raw or "")


def format_l1_turn_text(raw_body: str, ev_agent: str = "") -> str:
    """One L1 turn, whole. Whitespace is collapsed. The body is not clipped."""
    raw_body = str(raw_body or "")
    agent = str(ev_agent or "").strip()
    if agent:
        tag = f"[{agent}]"
        stripped = raw_body.lstrip()
        if not stripped.startswith(tag) and not stripped.startswith(f"[{agent} "):
            raw_body = f"{tag} {stripped}" if stripped else tag
    return " ".join(raw_body.split())


OPEN_TAILS_HOW = (
    "First close each point of the previous letter: done / carried / dropped, then write a new letter "
    "(turn(..., l1_summary=..., letter=[\"p1\",...]): up to 5 short points — "
    "logic errors, unfinished work, forgotten items, next steps). "
    "This L1 and letter replace the per-answer VERIFY/CORRECT pass. "
    "Nothing forgotten vs board/tails: OPEN_TAILS: <item or T-id> | ... inside l1_summary; omit if nothing."
)


def l1_instruction(count: int, source_ids_csv: str, backlog_remaining: int = 0) -> str:
    prefix = (
        "MANDATORY L1 SUMMARY (%d oldest uncovered turns; FIFO backlog, %d more remaining after this batch): "
        % (int(count), int(backlog_remaining))
        if int(backlog_remaining or 0) > 0
        else "MANDATORY L1 SUMMARY (%d turns): " % int(count)
    )
    return (
        prefix
        + "Read the raw turns below and prev_l1 (for continuity). "
        "Write a concise, factual L1 summary covering decisions, outcomes, topics, and key facts, "
        "at most 5%% of the raw text (code fences excluded). "
        "With the letter, this L1 replaces the per-answer VERIFY/CORRECT pass: "
        "name logic errors, unfinished work, forgotten items, and next steps. "
        "Do not copy code into L1: write what changed + file/function + commit hash; code lives in git. "
        "Separate distinct projects or [<agent_id>]-tagged agents into separate STAGE blocks. "
        "If any lasting critical facts, constraints, or decisions appeared, also include them in "
        'critical="<fact 1> | <fact 2>". '
        'Append "CLOSED_TAILS: <id>" ONLY when an active tail from active_open_tails was resolved. '
        "Save in your Step 2 draft call (turn(user_message=..., draft=..., l1_summary=\"<your L1 summary>\", "
        'source_event_ids="%s", critical="<optional critical lines>")) or on the next user message\'s turn call '
        "— never call turn without user_message. "
        "Do NOT skip this mandatory duty."
    ) % (source_ids_csv,)


def l2_instruction(count: int, source_l1_csv: str) -> str:
    return (
        "MANDATORY L2 SUMMARY (%d L1 summaries): Synthesize the L1 summaries below into a higher-level "
        "L2 period summary covering major milestones, architectural/business decisions, open threads, "
        "and lasting user context. "
        "Profile cleanup is part of this L2: in profile_review, keep, supersede, retract, or dismiss "
        "the rows in profile_rows (and open profile duties), or send no_changes with a reason. "
        "Experience cube for this L2 period: first read the attached author_cube rules_markdown and skill_md "
        "(call cube_get for any next page if paged), then gather reusable material from this L2 period "
        "and your memory if any, then publish one cube via cube_create(...) or close with "
        'duty="cube_nothing" and duty_reason="<why>". '
        'Optional: for lasting items in l2_tail_candidates, add "PROMOTE_TAILS: <id>" (max 2) or '
        '"CLOSED_TAILS: <id>"; omit to drop the rest permanently. '
        "Read the L1 summaries below and prev_l2. l1:<rowid> is a summary row, not an event id. "
        "Save in your Step 2 draft call (turn(user_message=..., draft=..., l2_summary=\"<your L2 summary>\", "
        'source_event_ids="%s", profile_review={"no_changes":true,"reason":"<why >=20 chars>"} or '
        'profile_review={"ops":[...]})) or on the next user message\'s turn call '
        "— never call turn without user_message. "
        "Do NOT skip this mandatory duty."
    ) % (int(count), source_l1_csv)


def compact_open_board_items(user_id: str, chain_id="", project="", limit: int = 12) -> list[dict]:
    """id + short title for open board tasks (current project when given)."""
    if not user_id:
        return []
    try:
        from app import board as _bd
        rows = _bd.items(user_id, include_closed=False, chain_id=chain_id or None)
    except Exception:
        return []
    proj = str(project or "").strip()
    out = []
    for i in rows:
        if str(i.get("kind") or "") != "task":
            continue
        ip = str(i.get("project") or "inbox")
        if proj and ip != proj:
            continue
        title = " ".join(str(i.get("title") or "").split())[:80]
        out.append({"id": str(i.get("item_id") or ""), "title": title, "project": ip})
        if len(out) >= int(limit):
            break
    if out or not proj:
        return out
    return compact_open_board_items(user_id, chain_id=chain_id, project="", limit=limit)


def _table_cols(conn, table: str) -> set[str]:
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except Exception:
        return set()


def _norm_chain_id(chain_id) -> str:
    ch = str(chain_id or "").strip()
    return "" if ch == "session" else ch


def _ensure_lease_table(conn) -> bool:
    if conn is None:
        return False
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS summary_duty_leases ("
            "chain_id TEXT NOT NULL DEFAULT '', "
            "level TEXT NOT NULL, "
            "watermark TEXT NOT NULL, "
            "agent_id TEXT NOT NULL, "
            "acquired_at REAL NOT NULL, "
            "expires_at REAL NOT NULL, "
            "PRIMARY KEY (chain_id, level))"
        )
        return True
    except Exception:
        return False


def get_summary_lease_row(conn, chain_id, level: str) -> dict | None:
    """Return raw lease row for (chain_id, level), or None if absent."""
    if conn is None or not _table_cols(conn, "summary_duty_leases"):
        return None
    ch = _norm_chain_id(chain_id)
    lvl = str(level or "").strip().lower()
    try:
        row = conn.execute(
            "SELECT watermark, agent_id, acquired_at, expires_at "
            "FROM summary_duty_leases WHERE chain_id=? AND level=?",
            (ch, lvl),
        ).fetchone()
        if not row:
            return None
        return {
            "chain_id": ch,
            "level": lvl,
            "watermark": str(row[0] or ""),
            "agent_id": str(row[1] or ""),
            "acquired_at": float(row[2] or 0.0),
            "expires_at": float(row[3] or 0.0),
        }
    except Exception:
        return None


def get_active_lease(conn, chain_id, level: str, now: float | None = None) -> dict | None:
    """Return active unexpired lease dict for (chain_id, level), or None."""
    now_ts = time.time() if now is None else float(now)
    row = get_summary_lease_row(conn, chain_id, level)
    if not row or not row["agent_id"] or row["expires_at"] <= now_ts:
        return None
    return row


def check_or_acquire_lease(
    conn,
    chain_id,
    level: str,
    watermark: str,
    agent_id: str,
    now: float | None = None,
    ttl_sec: int = SUMMARY_LEASE_TTL_SEC,
) -> bool:
    """Check or acquire a 180s soft lease on (chain_id, level, watermark) for agent_id."""
    if conn is None:
        return True
    now_ts = time.time() if now is None else float(now)
    ch = _norm_chain_id(chain_id)
    lvl = str(level or "").strip().lower()
    wm = str(watermark or "").strip()
    aid = str(agent_id or "").strip()
    row = get_summary_lease_row(conn, ch, lvl)
    if row and row["watermark"] == wm and row["agent_id"] and row["expires_at"] > now_ts:
        if row["agent_id"] != aid:
            return False
        # Same agent already holds active lease on this watermark; keep original expiry so stalled agents expire at +180s.
        return True
    if not aid:
        if row and (row["expires_at"] <= now_ts or row["watermark"] != wm):
            try:
                conn.execute("DELETE FROM summary_duty_leases WHERE chain_id=? AND level=?", (ch, lvl))
                conn.commit()
            except Exception:
                pass
        return True
    if not _ensure_lease_table(conn):
        return True
    try:
        conn.execute(
            "INSERT OR REPLACE INTO summary_duty_leases "
            "(chain_id, level, watermark, agent_id, acquired_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (ch, lvl, wm, aid, now_ts, now_ts + float(ttl_sec)),
        )
        conn.commit()
    except Exception:
        pass
    return True


def clear_summary_lease(conn, chain_id, level: str, watermark: str | None = None) -> int:
    """Clear stored L1/L2 lease when summary is saved. Never raises."""
    if conn is None or not _table_cols(conn, "summary_duty_leases"):
        return 0
    ch = _norm_chain_id(chain_id)
    lvl = str(level or "").strip().lower()
    try:
        if watermark is not None:
            cur = conn.execute(
                "DELETE FROM summary_duty_leases WHERE chain_id=? AND level=? AND watermark=?",
                (ch, lvl, str(watermark)),
            )
        else:
            cur = conn.execute(
                "DELETE FROM summary_duty_leases WHERE chain_id=? AND level=?",
                (ch, lvl),
            )
        conn.commit()
        return int(cur.rowcount or 0)
    except Exception:
        return 0


def _lookup_batch_agents(conn, batch) -> dict[int, str]:
    """Return {rowid: agent_id} for events in an L1 batch from event_metadata / room_events / turn_log."""
    if conn is None or not batch:
        return {}
    rowids = [int(r[0]) for r in batch]
    eid_to_rid = {str(r[1]): int(r[0]) for r in batch if r[1]}
    out: dict[int, str] = {}
    ev_cols = _table_cols(conn, "event_metadata")
    actor_col = next(
        (c for c in ("actor_agent_id", "agent_id", "actor_id", "author_id") if c in ev_cols),
        "",
    )
    if actor_col and rowids:
        try:
            q = f"SELECT rowid, COALESCE({actor_col}, '') FROM event_metadata WHERE rowid IN (%s)" % ",".join(
                "?" * len(rowids)
            )
            for rid, aid in conn.execute(q, rowids).fetchall():
                s = str(aid or "").strip()
                if s:
                    out[int(rid)] = s
        except Exception:
            pass

    for tbl in ("room_events", "turn_log"):
        tcols = _table_cols(conn, tbl)
        if not tcols or "event_id" not in tcols or not eid_to_rid:
            continue
        t_actor = next(
            (c for c in ("actor_agent_id", "agent_id", "actor_id", "author_id") if c in tcols),
            "",
        )
        if not t_actor:
            continue
        try:
            eids = list(eid_to_rid.keys())
            q = f"SELECT event_id, COALESCE({t_actor}, '') FROM {tbl} WHERE event_id IN (%s)" % ",".join(
                "?" * len(eids)
            )
            for eid, aid in conn.execute(q, eids).fetchall():
                s = str(aid or "").strip()
                rid = eid_to_rid.get(str(eid))
                if rid is not None and s and rid not in out:
                    out[rid] = s
        except Exception:
            pass
    return out


def batch_owner_agent(batch_agents: list[str], batch_size: int) -> str:
    """Return owner agent_id if a single agent authored strictly >50% of the batch, else ''."""
    if batch_size <= 0:
        return ""
    counts = Counter(str(a).strip() for a in batch_agents if str(a or "").strip())
    if not counts:
        return ""
    top_agent, top_count = counts.most_common(1)[0]
    return top_agent if (top_count * 2 > batch_size) else ""


def _merge_intervals(intervals):
    clean = []
    for lo, hi in intervals or []:
        try:
            a, b = int(lo or 0), int(hi or 0)
        except (TypeError, ValueError):
            continue
        if b <= 0:
            continue
        if a <= 0 or a > b:
            a = 1
        clean.append((a, b))
    if not clean:
        return []
    clean.sort()
    merged = [clean[0]]
    for a, b in clean[1:]:
        pa, pb = merged[-1]
        if a <= pb + 1:
            merged[-1] = (pa, max(pb, b))
        else:
            merged.append((a, b))
    return merged


def _is_covered(rowid: int, merged_intervals) -> bool:
    for lo, hi in merged_intervals:
        if rowid < lo:
            return False
        if lo <= rowid <= hi:
            return True
    return False


def _scope_for(conn, user_id="", chain_id=None, shared_conn=None):
    ch = str(chain_id or "").strip()
    if not ch or ch == "session":
        return None
    try:
        from app import memory_lines as _ml
        uid = str(user_id or "").strip()
        if not uid:
            uid = _ml.resolve_uid(conn) or ""
        return _ml.chain_scope(conn, shared_conn, uid, ch)
    except Exception:
        return None


def find_uncovered_l1_rows(conn, chain_id=None, user_id="", shared_conn=None):
    """Return all uncovered event_metadata rows in chronological ascending order (FIFO oldest first).

    Respects chain_id strictly via memory_lines.chain_scope when provided.
    Detects both internal uncovered gaps (older than MAX(to_rowid)) and tail turns after MAX(to_rowid).
    Each element is (rowid, event_id, time_str, raw_dialogue, essence).
    """
    if conn is None:
        return []
    ch = str(chain_id or "").strip()
    if ch == "session":
        ch = ""
    ev_cols = _table_cols(conn, "event_metadata")
    l1_cols = _table_cols(conn, "summary_l1")
    if not ev_cols:
        return []

    scope = _scope_for(conn, user_id=user_id, chain_id=ch, shared_conn=shared_conn) if ch else None

    intervals = []
    if l1_cols and "to_rowid" in l1_cols:
        from_expr = "COALESCE(from_rowid, 0)" if "from_rowid" in l1_cols else "0"
        l1_ch_expr = "chain_id" if "chain_id" in l1_cols else "''"
        l1_sid_expr = "session_id" if "session_id" in l1_cols else "''"
        raw_l1 = conn.execute(
            f"SELECT {from_expr}, COALESCE(to_rowid, 0), {l1_sid_expr}, {l1_ch_expr} FROM summary_l1 WHERE COALESCE(to_rowid, 0) > 0"
        ).fetchall()
        l1_rows = []
        for fr, to, sid, rch in raw_l1:
            if scope is not None and not scope["summary_visible"]("l1", sid, fr, to, rch):
                continue
            l1_rows.append((fr, to))
        intervals = _merge_intervals(l1_rows)

    sel_time = "time_str" if "time_str" in ev_cols else "''"
    sel_raw = "raw_dialogue" if "raw_dialogue" in ev_cols else "''"
    sel_ess = "essence" if "essence" in ev_cols else "''"
    if scope is not None:
        allowed_rids = scope["allowed_rowids"]
        all_rows = [
            r for r in conn.execute(
                f"SELECT rowid, event_id, {sel_time}, {sel_raw}, {sel_ess} FROM event_metadata ORDER BY rowid ASC"
            ).fetchall()
            if int(r[0]) in allowed_rids
        ]
    elif ch and "chain_id" in ev_cols:
        all_rows = conn.execute(
            f"SELECT rowid, event_id, {sel_time}, {sel_raw}, {sel_ess} "
            "FROM event_metadata WHERE COALESCE(chain_id, '') = ? ORDER BY rowid ASC",
            (ch,),
        ).fetchall()
    else:
        all_rows = conn.execute(
            f"SELECT rowid, event_id, {sel_time}, {sel_raw}, {sel_ess} "
            "FROM event_metadata ORDER BY rowid ASC"
        ).fetchall()
    if not intervals:
        return list(all_rows)
    return [r for r in all_rows if not _is_covered(int(r[0]), intervals)]


def build_l1_package(
    conn,
    min_turns: int = L1_MIN_TURNS,
    max_turns: int = L1_MAX_TURNS,
    chain_id=None,
    user_id="",
    shared_conn=None,
    agent_id: str | None = None,
    now: float | None = None,
    lease_ttl: int = SUMMARY_LEASE_TTL_SEC,
):
    """Build a chronological FIFO L1 package (oldest uncovered 10-15 turns first), or None if < min_turns uncovered."""
    if conn is None:
        return None
    try:
        uncovered = find_uncovered_l1_rows(conn, chain_id=chain_id, user_id=user_id, shared_conn=shared_conn)
    except Exception:
        return None
    pending_total = len(uncovered)
    if pending_total < int(min_turns):
        return None
    batch = uncovered[: int(max_turns)]
    if len(batch) < int(min_turns):
        return None
    first_rowid = int(batch[0][0])
    last_rowid = int(batch[-1][0])
    backlog_remaining = max(0, pending_total - len(batch))
    is_backlog = backlog_remaining > 0

    agent_by_rowid = _lookup_batch_agents(conn, batch)
    batch_agents = [agent_by_rowid.get(int(r[0]), "") for r in batch]
    owner_id = batch_owner_agent(batch_agents, len(batch))

    if agent_id is not None:
        now_ts = time.time() if now is None else float(now)
        req_agent = str(agent_id or "").strip()
        watermark = str(first_rowid)
        lease_row = get_summary_lease_row(conn, chain_id, "l1")
        if (
            lease_row
            and lease_row["watermark"] == watermark
            and lease_row["agent_id"]
            and lease_row["expires_at"] > now_ts
        ):
            if lease_row["agent_id"] != req_agent:
                return None
        else:
            # Batch-owner priority (< threshold + 5), unless owner's previous lease on this watermark already expired.
            owner_lease_expired = bool(
                lease_row
                and lease_row["watermark"] == watermark
                and lease_row["agent_id"] == owner_id
                and lease_row["expires_at"] <= now_ts
            )
            if (
                owner_id
                and req_agent != owner_id
                and pending_total < int(min_turns) + L1_OWNER_PRIORITY_GRACE
                and not owner_lease_expired
            ):
                return None
            if not check_or_acquire_lease(
                conn, chain_id, "l1", watermark, req_agent, now=now_ts, ttl_sec=lease_ttl
            ):
                return None

    turns = []
    source_ids = []
    for rowid, eid, tstr, raw, ess in batch:
        sid = _short_eid(eid)
        ev_agent = agent_by_rowid.get(int(rowid), "")
        raw_body = str(raw or ess or "")
        text = format_l1_turn_text(raw_body, ev_agent)
        user_txt, answer_txt = _qa_whole(raw_body)
        turn_entry = {
            "event_id": sid,
            "time": _event_time(user_id, tstr),
            "text": text,
        }
        if user_txt:
            turn_entry["user"] = user_txt
        if answer_txt:
            turn_entry["answer"] = answer_txt
        if ev_agent:
            turn_entry["agent_id"] = ev_agent
        turns.append(turn_entry)
        if sid:
            source_ids.append(sid)

    if not source_ids:
        return None

    # One batch, sized at the source. Keep every turn through the minimum.
    # Drop only the newest extras once the raw text is over the budget, so the
    # duty stays short enough to summarize (about 5% of this batch, not of the
    # whole debt). A short batch of 15 stays whole.
    turns, source_ids = _fit_l1_batch(turns, source_ids)
    if not source_ids:
        return None
    last_rowid = int(batch[len(turns) - 1][0])
    backlog_remaining = max(0, pending_total - len(turns))
    is_backlog = backlog_remaining > 0

    prev_l1 = None
    try:
        scope = _scope_for(conn, user_id=user_id, chain_id=chain_id, shared_conn=shared_conn)
        l1_cols = _table_cols(conn, "summary_l1")
        l1_ch = "chain_id" if "chain_id" in l1_cols else "''"
        cands = conn.execute(
            f"SELECT rowid, session_id, topic, summary_text, created_at, from_rowid, to_rowid, {l1_ch} "
            "FROM summary_l1 WHERE summary_text IS NOT NULL AND TRIM(summary_text) != '' "
            "ORDER BY COALESCE(to_rowid, 0) DESC, rowid DESC LIMIT 60"
        ).fetchall()
        if scope is not None:
            cands = [r for r in cands if scope["summary_visible"]("l1", r[1], r[5], r[6], r[7])]
        pr = next((r for r in cands if int(r[6] or 0) < first_rowid), None) or (cands[0] if cands else None)
        if pr:
            prev_l1 = {
                "id": "l1:%d" % int(pr[0]),
                "session_id": str(pr[1] or ""),
                "topic": str(pr[2] or ""),
                "text": _trim(pr[3] or "", L1_PREV_TEXT_CLIP),
                "created_at": str(pr[4] or ""),
                "from_rowid": pr[5],
                "to_rowid": pr[6],
            }
    except Exception:
        prev_l1 = None

    ids_csv = ",".join(source_ids)
    pkg = {
        "mandatory": True,
        "count": len(turns),
        "pending_total": pending_total,
        "backlog": is_backlog,
        "backlog_remaining": backlog_remaining,
        "from_rowid": first_rowid,
        "to_rowid": last_rowid,
        "turns": turns,
        "source_event_ids": source_ids,
        "prev_l1": prev_l1,
        "instruction": l1_instruction(len(turns), ids_csv, backlog_remaining=backlog_remaining),
    }
    if user_id:
        try:
            from app import open_tails as _ot
            _active_tails = _ot.active_for_review(user_id, chain_id=chain_id or "")
            if _active_tails:
                pkg["active_open_tails"] = _active_tails
        except Exception:
            pass
        board_items = compact_open_board_items(user_id, chain_id=chain_id or "")
        if board_items:
            pkg["open_board_items"] = board_items
        try:
            from app import l1_letter as _ll
            prev_letter = _ll.prev_for_package(user_id, actor=agent_id or "", chain=chain_id or "")
            if prev_letter:
                pkg["prev_letter"] = prev_letter
        except Exception:
            pass
    return pkg


def build_l2_package(
    conn,
    min_l1: int = L2_MIN_L1,
    max_l1: int = L2_MAX_L1,
    chain_id=None,
    user_id="",
    shared_conn=None,
    agent_id: str | None = None,
    now: float | None = None,
    lease_ttl: int = SUMMARY_LEASE_TTL_SEC,
):
    """Build a complete L2 package from a user SQLite connection, or None if < min_l1 uncovered L1s."""
    if conn is None:
        return None
    try:
        scope = _scope_for(conn, user_id=user_id, chain_id=chain_id, shared_conn=shared_conn)
        l2_cols = _table_cols(conn, "summary_l2_blocks")
        l2_pk = "period_key" if "period_key" in l2_cols else "''"
        l2_ch = "chain_id" if "chain_id" in l2_cols else "''"
        l2_fr = "from_rowid" if "from_rowid" in l2_cols else "NULL"
        l2_to = 0
        for fr, to, src, pkey, rch in conn.execute(
            f"SELECT {l2_fr}, to_rowid, source, {l2_pk}, {l2_ch} FROM summary_l2_blocks WHERE source IN ('agent')"
        ).fetchall():
            if scope is not None and not scope["summary_visible"]("l2", f"{src or ''}:{pkey or ''}", fr, to, rch):
                continue
            if to and int(to) > l2_to:
                l2_to = int(to)
        l1_cols = _table_cols(conn, "summary_l1")
        l1_ch = "chain_id" if "chain_id" in l1_cols else "''"
        all_l1 = conn.execute(
            f"SELECT rowid, session_id, topic, summary_text, created_at, from_rowid, to_rowid, {l1_ch} "
            "FROM summary_l1 WHERE COALESCE(to_rowid, 0) > ? ORDER BY rowid ASC",
            (int(l2_to),),
        ).fetchall()
        if scope is not None:
            all_l1 = [r for r in all_l1 if scope["summary_visible"]("l1", r[1], r[5], r[6], r[7])]
        pending_total = len(all_l1)
    except Exception:
        return None
    if int(pending_total) < int(min_l1):
        return None
    rows = all_l1[: int(max_l1)]
    if len(rows) < int(min_l1):
        return None
    if agent_id is not None:
        watermark = f"{int(l2_to)}:{int(rows[0][0])}"
        if not check_or_acquire_lease(
            conn, chain_id, "l2", watermark, str(agent_id or "").strip(), now=now, ttl_sec=lease_ttl
        ):
            return None
    l1_list = []
    l1_ids = []
    for rid, sid, topic, text, ts, fr, tr, _rch in rows:
        lid = "l1:%d" % int(rid)
        l1_ids.append(lid)
        l1_list.append({
            "id": lid,
            "session_id": str(sid or ""),
            "topic": str(topic or ""),
            "created_at": str(ts or ""),
            "from_rowid": fr,
            "to_rowid": tr,
            "text": " ".join(str(text or "").split()),
        })
    ids_csv = ",".join(l1_ids)
    prev_l2 = None
    try:
        if "text" in l2_cols and int(l2_to) > 0:
            pcands = conn.execute(
                f"SELECT rowid, {l2_pk}, text, {l2_fr}, to_rowid, {l2_ch} "
                "FROM summary_l2_blocks WHERE source='agent' AND text IS NOT NULL AND TRIM(text)!='' "
                "AND COALESCE(to_rowid, 0) <= ? "
                "ORDER BY COALESCE(to_rowid, 0) DESC, rowid DESC LIMIT 20",
                (int(l2_to),),
            ).fetchall()
            if scope is not None:
                pcands = [
                    r for r in pcands
                    if scope["summary_visible"]("l2", "agent:%s" % (r[1] or ""), r[3], r[4], r[5])
                ]
            if pcands:
                pr = pcands[0]
                prev_l2 = {
                    "id": "l2:%d" % int(pr[0]),
                    "text": _trim(pr[2] or "", L1_PREV_TEXT_CLIP),
                    "from_rowid": pr[3],
                    "to_rowid": pr[4],
                }
    except Exception:
        prev_l2 = None
    pkg = {
        "mandatory": True,
        "count": len(l1_list),
        "pending_total": int(pending_total),
        "l1_summaries": l1_list,
        "source_l1_ids": l1_ids,
        "instruction": l2_instruction(len(l1_list), ids_csv),
    }
    if prev_l2:
        pkg["prev_l2"] = prev_l2
    if user_id:
        try:
            from app import open_tails as _ot
            _l2_cands = _ot.l2_candidates(user_id, chain_id=chain_id or "")
            if _l2_cands:
                pkg["l2_tail_candidates"] = _l2_cands
        except Exception:
            pass
        board_items = compact_open_board_items(user_id, chain_id=chain_id or "")
        if board_items:
            pkg["open_board_items"] = board_items
        try:
            from app.profile import review_snapshot
            snap = review_snapshot(user_id, chain_id=chain_id or "")
            if snap.get("rows"):
                pkg["profile_rows"] = snap["rows"]
            if snap.get("open_duties"):
                pkg["profile_duties"] = snap["open_duties"]
        except Exception:
            pass
        try:
            from app import l1_letter as _ll
            prev_letter = _ll.prev_for_package(user_id, actor=agent_id or "", chain=chain_id or "")
            if prev_letter:
                pkg["prev_letter"] = prev_letter
        except Exception:
            pass
    return pkg


def compute_summary_due(
    conn,
    user_id: str,
    chain_id: str = "",
    actor_id: str = "",
    l1_just_ok: bool = False,
) -> tuple[dict, int]:
    """Shared L1/L2 due computation used by both /remember and Step 1 context_duties."""
    from app.duty_close import l1_due_line, l2_due_line

    req_chain = str(chain_id or "").strip()
    due: dict = {}
    uncov_rows = find_uncovered_l1_rows(conn, chain_id=req_chain or None, user_id=user_id)
    l1_pending = len(uncov_rows)
    if l1_pending >= L1_MIN_TURNS:
        l1_pkg = build_l1_package(
            conn, chain_id=req_chain or None, user_id=user_id, agent_id=actor_id,
        )
        pkg_ids = list((l1_pkg or {}).get("source_event_ids") or [])
        if l1_pkg and pkg_ids and (not l1_just_ok or l1_pending >= L1_MIN_TURNS):
            due["l1"] = l1_due_line(l1_pending, overdue=(l1_pending >= 20))
            due["l1_package"] = l1_pkg
            due["l1_source_event_ids"] = ",".join(pkg_ids)
            due["l1_pending"] = l1_pending
    due_scope = None
    if req_chain and req_chain != "session":
        try:
            from app import memory_lines as _ml_d
            due_scope = _ml_d.chain_scope(conn, None, user_id, req_chain)
        except Exception:
            due_scope = None
    l2c = _table_cols(conn, "summary_l2_blocks")
    l2pk = "period_key" if "period_key" in l2c else "''"
    l2ch = "chain_id" if "chain_id" in l2c else "''"
    l2fr = "from_rowid" if "from_rowid" in l2c else "NULL"
    l2to = 0
    if l2c:
        for fr2, to2, src2, pk2, ch2 in conn.execute(
            f"SELECT {l2fr}, to_rowid, source, {l2pk}, {l2ch} FROM summary_l2_blocks WHERE source IN ('agent')"
        ).fetchall():
            if due_scope is not None and not due_scope["summary_visible"]("l2", f"{src2 or ''}:{pk2 or ''}", fr2, to2, ch2):
                continue
            if to2 and int(to2) > l2to:
                l2to = int(to2)
    l1c = _table_cols(conn, "summary_l1")
    l1ch = "chain_id" if "chain_id" in l1c else "''"
    nl1 = 0
    if l1c:
        for sid1, fr1, to1, ch1 in conn.execute(
            f"SELECT session_id, from_rowid, to_rowid, {l1ch} FROM summary_l1 WHERE COALESCE(to_rowid, 0) > ?",
            (l2to,),
        ).fetchall():
            if due_scope is not None and not due_scope["summary_visible"]("l1", sid1, fr1, to1, ch1):
                continue
            nl1 += 1
    eff_nl1 = 0
    if nl1 >= L2_MIN_L1 and not l1_just_ok:
        l2_pkg = build_l2_package(
            conn, chain_id=req_chain or None, user_id=user_id, agent_id=actor_id,
        )
        if l2_pkg:
            due["l2"] = l2_due_line(nl1)
            due["l2_pending"] = nl1
            due["l2_package"] = l2_pkg
            due["l2_source_l1_ids"] = ",".join(l2_pkg.get("source_l1_ids") or [])
            eff_nl1 = nl1
    return due, eff_nl1
