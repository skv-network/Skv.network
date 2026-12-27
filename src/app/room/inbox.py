"""Intra-line agent inbox & handoff (Phase 1 MVP).

Scoped per account Room DB and strictly isolated by chain_id.
Zero overhead on empty inbox; 15-minute visibility lease; server-side loop-breaker.
"""
from datetime import timedelta
import hashlib
import re
import secrets

from app.room.clock import as_dt, iso
from app.room.schema import ensure

MAX_BODY_CHARS = 600
LEASE_MINUTES = 15
DEFAULT_TTL_HOURS = 24
MAX_HOPS = 3
RATE_PAIR_LIMIT = 4
RATE_PAIR_WINDOW_MIN = 10
RATE_CHAIN_LIMIT = 12
RATE_CHAIN_WINDOW_MIN = 60
HOP_LOOKBACK_HOURS = 2
MAX_TURN_ITEMS = 2
MAX_TURN_CHARS = 320

_VAULT_REF = re.compile(r"\[vault:[A-Za-z0-9_.:-]{1,80}\]", re.I)
_RAW_SECRET = re.compile(
    r"(?:"
    r"\bsk_[A-Za-z0-9_-]{6,}"
    r"|\bsk-[A-Za-z0-9_-]{12,}"
    r"|\bskurl_[0-9a-f]{16,}"
    r"|\bskint_[A-Za-z0-9._-]{6,}"
    r"|\bpza_[A-Za-z0-9_-]{6,}"
    r"|\bre_[A-Za-z0-9]{10,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{16,}"
    r"|\bxox[baprs]-[A-Za-z0-9-]{10,}"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|BEGIN\s+(?:RSA\s+|EC\s+|OPENSSH\s+)?PRIVATE\s+KEY"
    r"|agent_token\s*[:=]\s*\S{8,}"
    r"|\bBearer\s+[A-Za-z0-9._-]{20,}"
    r")",
    re.I,
)
_SAFE_LABEL_RE = re.compile(r"[^A-Za-z0-9_.:-]")


def _sanitize_label(val, fallback=""):
    cleaned = _SAFE_LABEL_RE.sub("", str(val or "").strip())[:64]
    return cleaned or fallback

_NOTE_TO = re.compile(r"^to\s+([a-z0-9_-]{1,32})\s*([!~]?)\s*:\s*(.*)$", re.I | re.S)
_NOTE_RE = re.compile(r"^re\s+(m_[a-z0-9_-]{2,32})\s*([!~]?)\s*:\s*(.*)$", re.I | re.S)
_NOTE_ACK = re.compile(r"^ack\s+((?:m_[a-z0-9_-]{2,32}(?:\s*,\s*m_[a-z0-9_-]{2,32})*)|inbox)\s*$", re.I)
_MSG_ID_RE = re.compile(r"^m_[a-z0-9_-]{2,32}$", re.I)


def contains_secret(text):
    """True when text contains raw secret patterns outside [vault:...] references."""
    cleaned = _VAULT_REF.sub("", str(text or ""))
    return bool(_RAW_SECRET.search(cleaned))


def _prio_from_flag(flag):
    if flag == "!":
        return 1
    if flag == "~":
        return 3
    return 2


def parse_inbox_note(raw):
    """Parse 'to <agent|all|human>[!|~]: ...', 're <m_id>[!|~]: ...', or 'ack <m_id|inbox>'."""
    s = str(raw or "").strip()
    if not s:
        return None
    m = _NOTE_TO.match(s)
    if m:
        return {
            "op": "inbox_to",
            "target": m.group(1).strip().lower(),
            "prio": _prio_from_flag(m.group(2)),
            "text": (m.group(3) or "").strip(),
        }
    m = _NOTE_RE.match(s)
    if m:
        return {
            "op": "inbox_re",
            "reply_to": m.group(1).strip().lower(),
            "prio": _prio_from_flag(m.group(2)),
            "text": (m.group(3) or "").strip(),
        }
    m = _NOTE_ACK.match(s)
    if m:
        return {
            "op": "inbox_ack",
            "ack": m.group(1).strip(),
        }
    return None


def parse_ack_ids(ack_spec):
    """Split ack parameter into (ack_all, [msg_id, ...]), ignoring 'const'."""
    ack_all = False
    ids = []
    for part in re.split(r"[,\s]+", str(ack_spec or "").strip()):
        tok = part.strip().lower()
        if not tok or tok == "const":
            continue
        if tok == "inbox":
            ack_all = True
        elif _MSG_ID_RE.match(tok):
            if tok not in ids:
                ids.append(tok)
    return ack_all, ids


def resolve_agent_on_line(conn, chain_id, name_or_id):
    """Return canonical agent_id if name_or_id is registered on chain_id, else ''."""
    ensure(conn)
    target = (name_or_id or "").strip().lower()
    ch = (chain_id or "").strip()
    if not target or not ch:
        return ""
    row = conn.execute(
        "SELECT id FROM agents WHERE chain_id=? AND (LOWER(id)=? OR LOWER(name)=?) LIMIT 1",
        (ch, target, target),
    ).fetchone()
    return row[0] if row else ""


def expire_and_release_leases(conn, now=None):
    """Expire past-TTL items and reopen expired 15-minute visibility leases."""
    ensure(conn)
    now_iso = iso(as_dt(now))
    conn.execute(
        "UPDATE room_inbox SET status='expired' "
        "WHERE status IN ('open', 'leased') AND expires_at != '' AND expires_at <= ?",
        (now_iso,),
    )
    conn.execute(
        "UPDATE room_inbox SET status='open', leased_by='', leased_until='' "
        "WHERE status='leased' AND leased_until != '' AND leased_until <= ?",
        (now_iso,),
    )


def compute_hop_count(conn, chain_id, from_actor, reply_to="", author_kind="agent", now=None):
    """Server-side hop counter. Human resets to 0; agent inherits max(parent, recent_in) + 1."""
    if (author_kind or "agent") == "human":
        return 0
    ensure(conn)
    ch = (chain_id or "").strip()
    sender = (from_actor or "").strip()
    now_dt = as_dt(now)
    hop = None

    if reply_to:
        prow = conn.execute(
            "SELECT hop_count FROM room_inbox WHERE chain_id=? AND msg_id=?",
            (ch, reply_to),
        ).fetchone()
        if prow is not None:
            hop = int(prow[0] or 0) + 1

    cutoff = iso(now_dt - timedelta(hours=HOP_LOOKBACK_HOURS))
    rrow = conn.execute(
        "SELECT MAX(hop_count) FROM room_inbox "
        "WHERE chain_id=? AND from_actor != ? AND status IN ('open', 'leased', 'acked') "
        "AND created_at >= ? "
        "AND (to_actor=? OR leased_by=? OR acked_by=?)",
        (ch, sender, cutoff, sender, sender, sender),
    ).fetchone()
    if rrow and rrow[0] is not None:
        recent_hop = int(rrow[0]) + 1
        hop = recent_hop if hop is None else max(hop, recent_hop)

    return 0 if hop is None else hop


def check_rate_limit(conn, chain_id, from_actor, to_actor, author_kind="agent", now=None):
    """Enforce 4/10m per pair and 12/1h per chain for agent messages."""
    if (author_kind or "agent") == "human":
        return None
    ensure(conn)
    ch = (chain_id or "").strip()
    now_dt = as_dt(now)

    pair_cutoff = iso(now_dt - timedelta(minutes=RATE_PAIR_WINDOW_MIN))
    pair_n = conn.execute(
        "SELECT COUNT(*) FROM room_inbox "
        "WHERE chain_id=? AND from_actor=? AND to_actor=? AND created_at >= ?",
        (ch, from_actor, to_actor, pair_cutoff),
    ).fetchone()[0]
    if pair_n >= RATE_PAIR_LIMIT:
        return {
            "ok": False,
            "error": "RATE_LIMITED",
            "message": "inbox rate limit: max %d messages per %dm per pair" % (RATE_PAIR_LIMIT, RATE_PAIR_WINDOW_MIN),
        }

    chain_cutoff = iso(now_dt - timedelta(minutes=RATE_CHAIN_WINDOW_MIN))
    chain_n = conn.execute(
        "SELECT COUNT(*) FROM room_inbox WHERE chain_id=? AND created_at >= ?",
        (ch, chain_cutoff),
    ).fetchone()[0]
    if chain_n >= RATE_CHAIN_LIMIT:
        return {
            "ok": False,
            "error": "RATE_LIMITED",
            "message": "inbox rate limit: max %d messages per %dm per chain" % (RATE_CHAIN_LIMIT, RATE_CHAIN_WINDOW_MIN),
        }
    return None


def send_message(
    conn,
    chain_id,
    from_actor,
    to_actor,
    body,
    prio=2,
    kind="msg",
    task_id="",
    reply_to="",
    ttl_hours=None,
    author_kind="agent",
    now=None,
    require_known_recipient=False,
):
    """Create a room_inbox message with secret check, rate limit, and hop loop-breaker."""
    ensure(conn)
    ch = (chain_id or "").strip()
    sender = (from_actor or "").strip() or "agent"
    target = (to_actor or "").strip().lower()
    text = re.sub(r"\s+", " ", str(body or "")).strip()[:MAX_BODY_CHARS]
    if not text:
        return {"ok": False, "error": "EMPTY_BODY", "message": "inbox message body cannot be empty"}
    if contains_secret(text):
        return {"ok": False, "error": "SECRET_REJECTED", "message": "inbox rejects raw secrets; use [vault:name]"}
    if not target:
        return {"ok": False, "error": "MISSING_RECIPIENT", "message": "recipient required"}

    if target not in ("all", "any", "human"):
        resolved = resolve_agent_on_line(conn, ch, target)
        if resolved:
            target = resolved
        elif require_known_recipient:
            return {"ok": False, "error": "UNKNOWN_RECIPIENT", "message": "unknown agent on line: %s" % target}

    idem = hashlib.sha256(
        ("%s|%s|%s|%s|%s|%s" % (ch, sender, target, task_id or "", reply_to or "", text)).encode("utf-8", "replace")
    ).hexdigest()[:24]
    prior = conn.execute(
        "SELECT msg_id, to_actor, from_actor, prio, kind, task_id, reply_to, hop_count, status, expires_at "
        "FROM room_inbox WHERE chain_id=? AND idem_hash=? AND status IN ('open','leased','held') "
        "ORDER BY created_at DESC LIMIT 1",
        (ch, idem),
    ).fetchone()
    if prior:
        return {
            "ok": True,
            "msg_id": prior[0],
            "chain_id": ch,
            "from_actor": prior[2] or sender,
            "to_actor": prior[1] or target,
            "prio": prior[3],
            "kind": prior[4] or "msg",
            "task_id": prior[5] or "",
            "reply_to": prior[6] or "",
            "hop_count": prior[7] or 0,
            "status": prior[8] or "open",
            "expires_at": prior[9] or "",
            "duplicate": True,
        }

    rl = check_rate_limit(conn, ch, sender, target, author_kind=author_kind, now=now)
    if rl:
        return rl

    now_dt = as_dt(now)
    now_iso = iso(now_dt)
    ttl_h = DEFAULT_TTL_HOURS if ttl_hours is None else max(1, int(ttl_hours))
    exp_iso = iso(now_dt + timedelta(hours=ttl_h))
    prio_v = max(1, min(3, int(prio or 2)))
    kind_v = (kind or "msg").strip().lower() or "msg"

    hop = compute_hop_count(conn, ch, sender, reply_to=reply_to, author_kind=author_kind, now=now_dt)
    status = "held" if ((author_kind or "agent") != "human" and hop >= MAX_HOPS) else "open"
    msg_id = "m_" + secrets.token_hex(4)

    conn.execute(
        """INSERT INTO room_inbox
           (msg_id, chain_id, to_actor, from_actor, prio, kind, body, task_id, reply_to,
            hop_count, status, leased_by, leased_until, delivery_n, idem_hash,
            expires_at, created_at, acked_at, acked_by)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            msg_id, ch, target, sender, prio_v, kind_v, text, (task_id or "").strip(),
            (reply_to or "").strip(), hop, status, "", "", 0, idem, exp_iso, now_iso, "", "",
        ),
    )
    conn.commit()
    out = {
        "ok": True,
        "msg_id": msg_id,
        "chain_id": ch,
        "from_actor": sender,
        "to_actor": target,
        "prio": prio_v,
        "kind": kind_v,
        "task_id": (task_id or "").strip(),
        "reply_to": (reply_to or "").strip(),
        "hop_count": hop,
        "status": status,
        "expires_at": exp_iso,
    }
    if status == "held":
        out["warning"] = "LOOP_BRAKE: %s held (hop=%d >= %d); human release required" % (msg_id, hop, MAX_HOPS)
    return out


def reply_message(conn, chain_id, from_actor, reply_to, body, prio=2, author_kind="agent", now=None):
    """Reply to an existing inbox message (targets original sender and acks reply_to)."""
    ensure(conn)
    ch = (chain_id or "").strip()
    rid = (reply_to or "").strip().lower()
    row = conn.execute(
        "SELECT from_actor, task_id, to_actor FROM room_inbox WHERE chain_id=? AND msg_id=?",
        (ch, rid),
    ).fetchone()
    if not row:
        return {"ok": False, "error": "MSG_NOT_FOUND", "message": "inbox message not found: %s" % rid}

    orig_from, orig_task = row[0], row[1] or ""
    ack_messages(conn, ch, from_actor, rid, now=now)
    return send_message(
        conn,
        chain_id=ch,
        from_actor=from_actor,
        to_actor=orig_from,
        body=body,
        prio=prio,
        kind="reply",
        task_id=orig_task,
        reply_to=rid,
        author_kind=author_kind,
        now=now,
    )


def ack_messages(conn, chain_id, actor_id, ack_spec, now=None):
    """Ack one or more inbox message IDs (or 'inbox' for all leased items of actor_id)."""
    ensure(conn)
    ack_all, ids = parse_ack_ids(ack_spec)
    if not ack_all and not ids:
        return 0
    ch = (chain_id or "").strip()
    actor = (actor_id or "").strip()
    now_iso = iso(as_dt(now))
    count = 0

    if ack_all and actor:
        cur = conn.execute(
            "UPDATE room_inbox SET status='acked', acked_at=?, acked_by=? "
            "WHERE chain_id=? AND status='leased' AND (leased_by=? OR to_actor=?)",
            (now_iso, actor, ch, actor, actor),
        )
        count += cur.rowcount
        cur2 = conn.execute(
            "UPDATE room_inbox_acks SET status='acked', acked_at=? "
            "WHERE actor_id=? AND status='leased' "
            "AND msg_id IN (SELECT msg_id FROM room_inbox WHERE chain_id=? AND to_actor='all')",
            (now_iso, actor, ch),
        )
        count += cur2.rowcount

    for mid in ids:
        row = conn.execute(
            "SELECT to_actor, leased_by, status FROM room_inbox WHERE chain_id=? AND msg_id=?",
            (ch, mid),
        ).fetchone()
        if not row:
            continue
        to_a, leased_by, st = row[0], row[1] or "", row[2]
        if to_a == "all":
            if actor:
                conn.execute(
                    "INSERT INTO room_inbox_acks (msg_id, actor_id, status, leased_until, delivery_n, acked_at) "
                    "VALUES (?, ?, 'acked', '', 1, ?) "
                    "ON CONFLICT(msg_id, actor_id) DO UPDATE SET status='acked', acked_at=excluded.acked_at",
                    (mid, actor, now_iso),
                )
                count += 1
        elif st in ("open", "leased"):
            if not actor or to_a in (actor, "any", "human") or leased_by == actor:
                cur = conn.execute(
                    "UPDATE room_inbox SET status='acked', acked_at=?, acked_by=? "
                    "WHERE chain_id=? AND msg_id=? AND status IN ('open', 'leased')",
                    (now_iso, actor, ch, mid),
                )
                count += cur.rowcount

    if count:
        conn.commit()
    return count


def ack_by_task(conn, chain_id, task_id, actor_id="", close_all=False, now=None):
    """Auto-ack open/leased inbox items linked to task_id on board claim/start/done."""
    ensure(conn)
    tid = (task_id or "").strip()
    if not tid:
        return 0
    ch = (chain_id or "").strip()
    actor = (actor_id or "").strip()
    now_iso = iso(as_dt(now))
    if close_all or not actor:
        cur = conn.execute(
            "UPDATE room_inbox SET status='acked', acked_at=?, acked_by=? "
            "WHERE chain_id=? AND task_id=? AND status IN ('open', 'leased')",
            (now_iso, actor, ch, tid),
        )
    else:
        cur = conn.execute(
            "UPDATE room_inbox SET status='acked', acked_at=?, acked_by=? "
            "WHERE chain_id=? AND task_id=? AND status IN ('open', 'leased') "
            "AND (to_actor=? OR to_actor='any' OR leased_by=?)",
            (now_iso, actor, ch, tid, actor, actor),
        )
    if cur.rowcount:
        conn.commit()
    return cur.rowcount


def release_held(conn, chain_id, msg_id, author_kind="agent", now=None):
    """Release a loop-breaker held message. Strictly human-only."""
    if (author_kind or "agent") != "human":
        return {"ok": False, "error": "HUMAN_ONLY", "message": "only human can release held messages"}
    ensure(conn)
    ch = (chain_id or "").strip()
    mid = (msg_id or "").strip().lower()
    cur = conn.execute(
        "UPDATE room_inbox SET status='open', hop_count=0 WHERE chain_id=? AND msg_id=? AND status='held'",
        (ch, mid),
    )
    conn.commit()
    if cur.rowcount == 0:
        return {"ok": False, "error": "NOT_HELD", "message": "message not found or not held: %s" % mid}
    return {"ok": True, "msg_id": mid, "status": "open", "hop_count": 0}


def enqueue_board_handoff(
    conn,
    chain_id,
    from_actor,
    waiting_for,
    task_id,
    title="",
    body="",
    prio=2,
    author_kind="agent",
    now=None,
):
    """When board add/update sets waiting_for to an agent on the line, enqueue a handoff item.

    waiting_for='any' stays claimable on board (no inbox row).
    Free-text waiting_for that does not match an agent on the line is ignored.
    """
    wf = (waiting_for or "").strip()
    if not wf or wf == "-" or wf.lower() == "any":
        return None
    ch = (chain_id or "").strip()
    target = wf.lower()
    if target != "human":
        resolved = resolve_agent_on_line(conn, ch, target)
        if not resolved:
            return None
        target = resolved
    snippet = ("%s: %s" % (title or task_id, body or "")).strip(" :")
    if not snippet:
        snippet = "handoff %s" % task_id
    return send_message(
        conn,
        chain_id=ch,
        from_actor=from_actor or author_kind or "board",
        to_actor=target,
        body=snippet[:MAX_BODY_CHARS],
        prio=prio,
        kind="handoff",
        task_id=task_id,
        author_kind=author_kind,
        now=now,
    )


def _format_lines(items, overflow):
    """Format up to 2 items + optional '+N more' within MAX_TURN_CHARS (320)."""
    if not items:
        return []
    tail = ("+%d more" % overflow) if overflow > 0 else ""
    budget = MAX_TURN_CHARS - (len(tail) + 1 if tail else 0)
    per_item = max(48, budget // len(items))
    lines = []
    used = 0
    for it in items:
        pmark = "!" if it["prio"] == 1 else ("~" if it["prio"] == 3 else "")
        from_a = _sanitize_label(it.get("from_actor"), "agent")
        to_a = _sanitize_label(it.get("to_actor"), "agent")
        tid = _sanitize_label(it.get("task_id"), "")
        ttag = (" " + tid) if tid else ""
        head = "[%s%s %s %s->%s%s] " % (
            it["msg_id"], pmark, it["kind"], from_a, to_a, ttag,
        )
        rem = min(per_item, max(0, budget - used)) - len(head)
        if rem < 12:
            rem = 12
        body = it["body"]
        if len(body) > rem:
            body = body[: max(1, rem - 1)].rstrip() + "…"
        line = head + body
        if used + len(line) + (1 if lines else 0) > budget:
            allow = max(0, budget - used - (1 if lines else 0))
            if allow <= len(head) + 3:
                break
            line = line[: allow - 1].rstrip() + "…"
        lines.append(line)
        used += len(line) + (1 if len(lines) > 1 else 0)
    if tail:
        lines.append(tail)
    return lines


def fetch_for_turn(conn, chain_id, actor_id, is_context_turn=True, now=None):
    """Fetch and lease up to 2 inbox items for Step 1 (context) turn ONLY.

    Returns [] when empty or when not a Step 1 context turn.
    """
    if not is_context_turn:
        return []
    actor = (actor_id or "").strip()
    if not actor:
        return []
    ensure(conn)
    now_dt = as_dt(now)
    now_iso = iso(now_dt)
    lease_iso = iso(now_dt + timedelta(minutes=LEASE_MINUTES))
    ch = (chain_id or "").strip()

    expire_and_release_leases(conn, now=now_dt)

    rows = conn.execute(
        """SELECT m.msg_id, m.to_actor, m.from_actor, m.prio, m.kind, m.body, m.task_id, m.created_at
           FROM room_inbox m
           LEFT JOIN room_inbox_acks a
             ON a.msg_id = m.msg_id AND a.actor_id = ?
           WHERE m.chain_id = ?
             AND m.status = 'open'
             AND (
               m.to_actor = ?
               OR (m.to_actor = 'any' AND m.from_actor != ?)
               OR (
                 m.to_actor = 'all'
                 AND m.from_actor != ?
                 AND (a.status IS NULL OR (a.status = 'leased' AND a.leased_until <= ?))
               )
             )
           ORDER BY m.prio ASC, m.created_at ASC""",
        (actor, ch, actor, actor, actor, now_iso),
    ).fetchall()

    if not rows:
        return []

    picked = []
    for r in rows[:MAX_TURN_ITEMS]:
        mid, to_a, from_a, prio, kind, body, tid, _ = r
        if to_a == "all":
            conn.execute(
                "INSERT INTO room_inbox_acks (msg_id, actor_id, status, leased_until, delivery_n, acked_at) "
                "VALUES (?, ?, 'leased', ?, 1, '') "
                "ON CONFLICT(msg_id, actor_id) DO UPDATE SET "
                "status='leased', leased_until=excluded.leased_until, delivery_n=room_inbox_acks.delivery_n+1",
                (mid, actor, lease_iso),
            )
            picked.append({
                "msg_id": mid, "to_actor": to_a, "from_actor": from_a,
                "prio": prio, "kind": kind, "body": body, "task_id": tid or "",
            })
        else:
            cur = conn.execute(
                "UPDATE room_inbox SET status='leased', leased_by=?, leased_until=?, delivery_n=delivery_n+1 "
                "WHERE msg_id=? AND chain_id=? AND status='open'",
                (actor, lease_iso, mid, ch),
            )
            if cur.rowcount == 1:
                picked.append({
                    "msg_id": mid, "to_actor": to_a, "from_actor": from_a,
                    "prio": prio, "kind": kind, "body": body, "task_id": tid or "",
                })

    conn.commit()
    overflow = max(0, len(rows) - len(picked))
    return _format_lines(picked, overflow)
