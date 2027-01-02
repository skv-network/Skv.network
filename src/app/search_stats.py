"""Passive search-statistics observer for turn contextual memory search.

Captures already-computed ranking candidates (top 30) and per-candidate score
components on turn 1, plus the agent's marked `used_ids` (mapped from m1..mN
back to event IDs) on turn 2.

Invariants:
  - Strictly passive: NEVER alters ranking, scores, ordering, or agent output.
  - Zero extra searches or model calls.
  - Every public hook swallows exceptions so an observer failure never impacts a turn.
  - Stored in a separate SQLite database (WAL mode) under /data/skv/search_stats.db
    with bounded size/row rotation.
  - Toggleable via env SKV_SEARCH_STATS (default on: "1"; "0"/"off"/"false"/"no" disables).
"""
from __future__ import annotations

import contextvars
import json
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone

DEFAULT_DB_PATH = "/data/skv/search_stats.db"
DEFAULT_TOP_K = 30
DEFAULT_MAX_TURNS = 20000
DEFAULT_MAX_BYTES = 50 * 1024 * 1024  # 50 MB
PRUNE_EVERY = 100
PRUNE_FRACTION = 0.20
STAGING_TTL_SEC = 3600
TURN2_LOOKBACK_SEC = 1800

_OFF = frozenset({"0", "off", "false", "no"})
_TURN_OBS: contextvars.ContextVar = contextvars.ContextVar("skv_search_stats_turn", default=None)
_SEARCH_OBS: contextvars.ContextVar = contextvars.ContextVar("skv_search_stats_search", default=None)
_write_counter = 0


def enabled() -> bool:
    """Return True unless explicitly disabled via SKV_SEARCH_STATS=0/off/false/no."""
    val = (os.environ.get("SKV_SEARCH_STATS") or "1").strip().lower()
    return val not in _OFF


def db_path() -> str:
    p = (os.environ.get("SKV_SEARCH_STATS_DB") or "").strip()
    return p or DEFAULT_DB_PATH


def top_k_limit() -> int:
    try:
        v = int(os.environ.get("SKV_SEARCH_STATS_TOP_K") or DEFAULT_TOP_K)
        return max(1, min(v, 100))
    except (TypeError, ValueError):
        return DEFAULT_TOP_K


def max_turns() -> int:
    try:
        return max(100, int(os.environ.get("SKV_SEARCH_STATS_MAX_TURNS") or DEFAULT_MAX_TURNS))
    except (TypeError, ValueError):
        return DEFAULT_MAX_TURNS


def max_bytes() -> int:
    try:
        return max(1024 * 1024, int(os.environ.get("SKV_SEARCH_STATS_MAX_BYTES") or DEFAULT_MAX_BYTES))
    except (TypeError, ValueError):
        return DEFAULT_MAX_BYTES


def _sid(ev) -> str:
    s = str(ev or "").strip()
    return s.split("::")[-1] if s else ""


def _r(val, ndigits: int = 6):
    if val is None:
        return None
    try:
        return round(float(val), ndigits)
    except (TypeError, ValueError):
        return None


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_search_as(search_as) -> str:
    if not search_as:
        return ""
    if isinstance(search_as, (list, tuple)):
        return " | ".join(str(x).strip() for x in search_as if str(x or "").strip())[:300]
    return str(search_as).strip()[:300]


def _parse_used_tokens(raw) -> list[str]:
    if raw is None or raw == "" or raw == []:
        return []
    if isinstance(raw, (list, tuple, set)):
        items = list(raw)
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
        if not tok or tok == "-" or tok.lower() == "none":
            continue
        if tok.startswith(("-", "!")) or any(ch in tok for ch in ("~", ">", "<")):
            continue
        if tok.startswith("+"):
            tok = tok[1:].strip()
        elif tok.lower().startswith("found:"):
            tok = tok[6:].strip()
        elif tok.lower().startswith("expand:"):
            tok = tok[7:].strip()
        if not tok:
            continue
        if re.fullmatch(r"[mfMF]\d+", tok):
            tok = tok.lower()
        out.append(tok)
    return out


def _open_db(path: str | None = None) -> sqlite3.Connection | None:
    p = path or db_path()
    parent = os.path.dirname(p)
    if parent and not os.path.isdir(parent):
        try:
            os.makedirs(parent, exist_ok=True)
        except Exception:
            return None
    conn = sqlite3.connect(p, timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    _ensure_schema(conn)
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS search_obs_staging (
            obs_id TEXT PRIMARY KEY,
            ts REAL NOT NULL,
            candidates_json TEXT NOT NULL,
            components_json TEXT NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS search_turns (
            obs_id TEXT PRIMARY KEY,
            ts REAL NOT NULL,
            ts_iso TEXT NOT NULL,
            agent_id TEXT,
            session TEXT,
            msg_ref TEXT,
            query TEXT,
            search_as TEXT,
            user_message TEXT,
            candidates_json TEXT NOT NULL,
            shown_map_json TEXT,
            used_ids_raw TEXT,
            used_event_ids_json TEXT,
            turn2_ts REAL
        )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_search_turns_ts ON search_turns(ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_search_turns_sess_ts ON search_turns(session, ts DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_search_turns_ref ON search_turns(msg_ref, ts DESC)")


def _maybe_prune(conn: sqlite3.Connection, path: str) -> None:
    global _write_counter
    _write_counter += 1
    if _write_counter % PRUNE_EVERY != 0:
        return
    try:
        cutoff = time.time() - STAGING_TTL_SEC
        conn.execute("DELETE FROM search_obs_staging WHERE ts < ?", (cutoff,))
        row = conn.execute("SELECT COUNT(*) FROM search_turns").fetchone()
        cnt = int(row[0] or 0) if row else 0
        cap_rows = max_turns()
        over_rows = cnt > cap_rows
        over_bytes = False
        try:
            if os.path.isfile(path) and os.path.getsize(path) > max_bytes():
                over_bytes = True
        except OSError:
            pass
        if (over_rows or over_bytes) and cnt > 0:
            drop_n = max(cnt - cap_rows, int(cnt * PRUNE_FRACTION), 1)
            conn.execute(
                "DELETE FROM search_turns WHERE obs_id IN ("
                "SELECT obs_id FROM search_turns ORDER BY ts ASC LIMIT ?)",
                (drop_n,),
            )
        conn.commit()
    except Exception:
        return


def _new_bag(obs_id: str, **meta) -> dict:
    return {
        "obs_id": obs_id,
        "ts": time.time(),
        "agent_id": str(meta.get("agent_id") or "")[:120],
        "session": str(meta.get("session") or "")[:120],
        "msg_ref": str(meta.get("msg_ref") or "")[:120],
        "query": str(meta.get("query") or "")[:500],
        "search_as": _norm_search_as(meta.get("search_as")),
        "user_message": str(meta.get("user_message") or "")[:300],
        "components": {},   # bare_eid -> {component_name: value}
        "candidates": [],   # ordered list of {"event_id", "bare_id", "score", "source"}
        "rank_order": [],   # post-tc.rank ordered list of {"event_id", "bare_id", "score", "source"}
    }


def _active_bag() -> dict | None:
    if not enabled():
        return None
    bag = _SEARCH_OBS.get()
    if bag is not None:
        return bag
    return _TURN_OBS.get()


def _comp(bag: dict, eid) -> dict | None:
    bid = _sid(eid)
    if not bid:
        return None
    comps = bag["components"]
    if bid not in comps and len(comps) >= 300:
        return None
    return comps.setdefault(bid, {})


# ---------------- lifecycle ----------------

def begin_turn(agent_id="", session="", msg_ref="", user_message="", search_as=None, query="") -> str:
    """Start observing turn 1 in the current context. Returns obs_id or '' when off."""
    if not enabled():
        return ""
    try:
        obs_id = secrets.token_hex(6)
        bag = _new_bag(
            obs_id,
            agent_id=agent_id,
            session=session,
            msg_ref=msg_ref,
            user_message=user_message,
            search_as=search_as,
            query=query,
        )
        _TURN_OBS.set(bag)
        return obs_id
    except Exception:
        return ""


def reset_turn() -> None:
    try:
        _TURN_OBS.set(None)
    except Exception:
        return


def current_obs_id() -> str:
    if not enabled():
        return ""
    try:
        bag = _TURN_OBS.get()
        return str(bag.get("obs_id") or "") if isinstance(bag, dict) else ""
    except Exception:
        return ""


def set_turn_query(query="", search_as=None) -> None:
    if not enabled():
        return
    try:
        bag = _TURN_OBS.get()
        if not isinstance(bag, dict):
            return
        if query:
            bag["query"] = str(query)[:500]
        if search_as:
            bag["search_as"] = _norm_search_as(search_as)
    except Exception:
        return


def begin_search(obs_id: str):
    """Attach a search-request observer bag inside /api/v7/search. Returns ContextVar token or None."""
    if not enabled() or not obs_id:
        return None
    try:
        return _SEARCH_OBS.set(_new_bag(str(obs_id)[:32]))
    except Exception:
        return None


def flush_search(token=None) -> bool:
    """Persist staged top-30 candidates + components from /api/v7/search into search_obs_staging."""
    if not enabled():
        if token is not None:
            try:
                _SEARCH_OBS.reset(token)
            except Exception:
                pass
        return False
    try:
        bag = _SEARCH_OBS.get()
        if token is not None:
            _SEARCH_OBS.reset(token)
        else:
            _SEARCH_OBS.set(None)
        if not isinstance(bag, dict) or not bag.get("obs_id"):
            return False
        if not bag.get("candidates") and not bag.get("components"):
            return False
        cap = top_k_limit()
        cands = list(bag.get("candidates") or [])[:cap]
        comps = bag.get("components") or {}
        # Keep components for top candidates (plus up to 60 total) to stay compact
        keep_ids = {c.get("bare_id") for c in cands if c.get("bare_id")}
        trimmed_comps = {k: v for k, v in comps.items() if k in keep_ids}
        if len(trimmed_comps) < 60:
            for k, v in comps.items():
                if k not in trimmed_comps:
                    trimmed_comps[k] = v
                    if len(trimmed_comps) >= 60:
                        break
        p = db_path()
        conn = _open_db(p)
        if conn is None:
            return False
        try:
            conn.execute(
                "INSERT OR REPLACE INTO search_obs_staging (obs_id, ts, candidates_json, components_json) "
                "VALUES (?, ?, ?, ?)",
                (
                    bag["obs_id"],
                    time.time(),
                    json.dumps(cands, ensure_ascii=False, separators=(",", ":")),
                    json.dumps(trimmed_comps, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception:
        return False


# ---------------- passive capture hooks ----------------

def note_hybrid(sem, words, rare=0, w_vec=None, w_fts=None, fused=None, pre_impute=None, both_ids=None) -> None:
    """Capture vector/FTS/RRF/impute components already computed by search_v2.hybrid."""
    bag = _active_bag()
    if bag is None:
        return
    try:
        for r, item in enumerate(sem or []):
            eid, sc = item[0], item[1]
            c = _comp(bag, eid)
            if c is None:
                continue
            prev_r = c.get("vec_rank")
            if prev_r is None or (r + 1) < prev_r:
                c["vec_rank"] = r + 1
            prev_s = c.get("sem_cos")
            sv = _r(sc, 5)
            if sv is not None and (prev_s is None or sv > prev_s):
                c["sem_cos"] = sv
            if w_vec is not None:
                c["w_vec"] = _r(w_vec, 4)
        for r, item in enumerate(words or []):
            eid, sc = item[0], item[1]
            c = _comp(bag, eid)
            if c is None:
                continue
            prev_r = c.get("fts_rank")
            if prev_r is None or (r + 1) < prev_r:
                c["fts_rank"] = r + 1
                c["fts_bm25"] = _r(sc, 5)
            if rare:
                c["rare"] = max(int(c.get("rare") or 0), int(rare))
            if w_fts is not None:
                c["w_fts"] = _r(w_fts, 4)
        pre_map = {}
        if pre_impute:
            for item in pre_impute:
                pre_map[_sid(item[0])] = float(item[1])
        both_bare = {_sid(e) for e in (both_ids or ())}
        for item in fused or []:
            eid, sc = item[0], float(item[1])
            bid = _sid(eid)
            c = _comp(bag, eid)
            if c is None:
                continue
            prev_rrf = c.get("rrf_score")
            sv = _r(sc, 6)
            if sv is not None and (prev_rrf is None or sv > prev_rrf):
                c["rrf_score"] = sv
            if bid in pre_map:
                diff = sc - pre_map[bid]
                if diff > 1e-9:
                    c["impute_boost"] = _r(diff, 6)
            if bid in both_bare:
                c["both_pool_bonus"] = 0.005
    except Exception:
        return


def note_name_meaning(sem, words, kw_ids=None) -> None:
    """Capture components from search_v2.name_and_meaning."""
    bag = _active_bag()
    if bag is None:
        return
    try:
        kw_bare = {_sid(e) for e in (kw_ids or ())}
        for r, item in enumerate(words or []):
            c = _comp(bag, item[0])
            if c is not None:
                c.setdefault("fts_rank", r + 1)
                c.setdefault("fts_bm25", _r(item[1], 5))
        for r, item in enumerate(sem or []):
            c = _comp(bag, item[0])
            if c is not None:
                c.setdefault("vec_rank", r + 1)
                c["name_meaning_score"] = _r(item[1], 5)
                if _sid(item[0]) in kw_bare:
                    c["name_kw_boost"] = 1.0
    except Exception:
        return


def note_blend(entries) -> None:
    """Capture per-candidate blend components from search_text._blend_fused.

    entries: iterable of (eid, pre_score, cover, age_hours, recency_factor, final_score).
    """
    bag = _active_bag()
    if bag is None:
        return
    try:
        cands = []
        for eid, pre_sc, cov, age_h, rec_f, fin_sc in entries or []:
            c = _comp(bag, eid)
            if c is not None:
                c["pre_blend"] = _r(pre_sc, 6)
                c["topic_cover"] = _r(cov, 4)
                c["age_hours"] = _r(age_h, 2)
                c["recency_factor"] = _r(rec_f, 4)
                c["blend_score"] = _r(fin_sc, 6)
            cands.append({"event_id": str(eid or ""), "bare_id": _sid(eid), "score": _r(fin_sc, 6) or 0.0, "source": "personal"})
        if cands:
            bag["candidates"] = cands[:top_k_limit()]
    except Exception:
        return


def note_q2s(kind: str, fused_res, context_added=None) -> None:
    """Capture Q2S fusion scores and context boost from q2s.search."""
    bag = _active_bag()
    if bag is None:
        return
    try:
        ctx_map = {_sid(k): v for k, v in (context_added or {}).items()}
        cands = []
        cap = top_k_limit()
        for item in list(fused_res or [])[:cap]:
            eid, sc = item[0], float(item[1])
            bid = _sid(eid)
            c = _comp(bag, eid)
            if c is not None:
                c["q2s_kind"] = str(kind or "")
                c["q2s_rrf"] = _r(sc, 6)
                if bid in ctx_map:
                    c["context_boost"] = _r(ctx_map[bid], 6)
            cands.append({"event_id": str(eid or ""), "bare_id": bid, "score": _r(sc, 6) or 0.0, "source": "personal"})
        if cands:
            bag["candidates"] = cands
    except Exception:
        return


def note_passage_rr(entries) -> None:
    """Capture passage lexical rerank components from passage_rr.rerank.

    entries: iterable of (eid, pre_rank, share, rr_score).
    """
    bag = _active_bag()
    if bag is None:
        return
    try:
        for eid, pre_rank, share, rr_score in entries or []:
            c = _comp(bag, eid)
            if c is not None:
                c["passage_rr_pre_rank"] = int(pre_rank) + 1
                c["passage_rr_share"] = _r(share, 4)
                c["passage_rr_score"] = _r(rr_score, 6)
    except Exception:
        return


def note_quote_derank(deranked_map) -> None:
    """Capture quote/echo deranking from search_pack.derank_quotes."""
    bag = _active_bag()
    if bag is None:
        return
    try:
        for eid, orig in (deranked_map or {}).items():
            c = _comp(bag, eid)
            if c is not None:
                c["quote_derank"] = True
                if orig:
                    c["echo_of"] = _sid(orig)
    except Exception:
        return


def note_candidates(items) -> None:
    """Record top-30 ordered candidate list (dicts with event_id, score, source)."""
    bag = _active_bag()
    if bag is None:
        return
    try:
        cap = top_k_limit()
        out, seen = [], set()
        for h in items or []:
            if not isinstance(h, dict):
                continue
            eid = str(h.get("event_id") or h.get("id") or "").strip()
            bid = _sid(eid)
            if not bid or bid in seen:
                continue
            seen.add(bid)
            out.append({
                "event_id": eid,
                "bare_id": bid,
                "score": _r(h.get("score"), 6) or 0.0,
                "source": str(h.get("source") or "personal"),
            })
            if len(out) >= cap:
                break
        if out:
            bag["candidates"] = out
    except Exception:
        return


def note_assembler(link_ranks=None, utility_factors=None, candidates=None) -> None:
    """Capture context_assembler link boost and utility factor components."""
    bag = _active_bag()
    if bag is None:
        return
    try:
        for eid, rank_i in (link_ranks or {}).items():
            c = _comp(bag, eid)
            if c is not None:
                c["link_rrf_rank"] = int(rank_i)
        for eid, fac in (utility_factors or {}).items():
            c = _comp(bag, eid)
            if c is not None:
                c["utility_factor"] = _r(fac, 4)
        if candidates:
            note_candidates(candidates)
    except Exception:
        return


def note_turn_rank(entries) -> None:
    """Capture turn_context.rank components (layer, layer_bonus, star/pin, utility_factor, rank_key).

    entries: iterable of dicts with keys: event_id, layer, layer_bonus, star_pin, utility_factor,
             rank_key, score, source.
    """
    bag = _active_bag()
    if bag is None:
        return
    try:
        ordered = []
        for e in entries or []:
            eid = str(e.get("event_id") or "").strip()
            bid = _sid(eid)
            if not bid:
                continue
            c = _comp(bag, eid)
            if c is not None:
                if e.get("layer"):
                    c["layer"] = str(e["layer"])
                if e.get("layer_bonus") is not None:
                    c["layer_bonus"] = _r(e["layer_bonus"], 4)
                if e.get("star_pin"):
                    c["star_pin"] = True
                if e.get("utility_factor") is not None:
                    c["utility_factor"] = _r(e["utility_factor"], 4)
                if e.get("rank_key") is not None:
                    c["rank_key"] = _r(e["rank_key"], 6)
            ordered.append({
                "event_id": eid,
                "bare_id": bid,
                "score": _r(e.get("score"), 6) or 0.0,
                "source": str(e.get("source") or "personal"),
            })
        if ordered:
            bag["rank_order"] = ordered[:top_k_limit()]
    except Exception:
        return


def note_recency_rerank(entries) -> None:
    """Capture turn_context.rerank_recency components.

    entries: iterable of (eid, pre_score, cover, age_hours, new_score).
    """
    bag = _active_bag()
    if bag is None:
        return
    try:
        for eid, pre_sc, cov, age_h, new_sc in entries or []:
            c = _comp(bag, eid)
            if c is not None:
                c["recency_rerank_pre"] = _r(pre_sc, 6)
                c["recency_rerank_cover"] = _r(cov, 4)
                c["recency_rerank_age_h"] = _r(age_h, 2)
                c["recency_rerank_score"] = _r(new_sc, 6)
    except Exception:
        return


# ---------------- finalize turn 1 & record turn 2 ----------------

def _extract_shown_map(shown_items=None, shown_map=None) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(shown_map, dict):
        for k, v in shown_map.items():
            sk, sv = str(k or "").strip(), str(v or "").strip()
            if sk and sv:
                out[sk] = sv
        if out:
            return out
    for i, item in enumerate(shown_items or [], 1):
        if isinstance(item, dict):
            eid = str(item.get("event_id") or item.get("ev") or item.get("id") or "").strip()
            sid = str(item.get("short_id") or item.get("sid") or f"m{i}").strip()
            if eid:
                out[sid] = eid
        elif isinstance(item, str) and item.strip():
            out[f"m{i}"] = item.strip()
    return out


_HIT_LINE_RE = re.compile(r"\[(m\d+|f\d+)\s+ev:([^\]\s]+)")


def _extract_shown_from_resp(resp) -> tuple[list, dict[str, str]]:
    """Extract (shown_items, shown_map) from a finalized turn response dict or JSON string."""
    if isinstance(resp, str):
        try:
            resp = json.loads(resp)
        except Exception:
            return [], {}
    if not isinstance(resp, dict):
        return [], {}
    smap: dict[str, str] = {}
    items: list = []
    mem = resp.get("memory") if isinstance(resp.get("memory"), dict) else None
    if mem and mem.get("hits"):
        hits = mem.get("hits")
        if isinstance(hits, dict):
            for k, v in hits.items():
                sk, sv = str(k or "").strip(), str(v or "").strip()
                if sk and sv:
                    smap[sk] = sv
        elif isinstance(hits, list):
            for i, h in enumerate(hits, 1):
                if isinstance(h, dict):
                    eid = str(h.get("event_id") or h.get("ev") or h.get("id") or "").strip()
                    sid = str(h.get("short_id") or h.get("sid") or h.get("id") or f"m{i}").strip()
                    if eid:
                        smap[sid] = eid
                        items.append(h)
                else:
                    m = _HIT_LINE_RE.search(str(h or ""))
                    if m:
                        smap[m.group(1)] = m.group(2)
    facts = resp.get("facts")
    if isinstance(facts, list) and facts:
        items = list(facts)
        if not smap:
            for i, f in enumerate(facts, 1):
                if isinstance(f, dict):
                    eid = str(f.get("ev") or f.get("event_id") or f.get("id") or "").strip()
                    if eid:
                        smap[f"m{i}"] = eid
    return items, smap


def finalize_turn1(
    shown_items=None,
    shown_map=None,
    query: str = "",
    search_as=None,
    agent_id: str = "",
    session: str = "",
    msg_ref: str = "",
    user_message: str = "",
    resp=None,
) -> bool:
    """Merge staged + in-process candidates and persist the Turn 1 observation row."""
    if not enabled():
        return False
    try:
        bag = _TURN_OBS.get()
        _TURN_OBS.set(None)
        if not isinstance(bag, dict):
            return False
        obs_id = str(bag.get("obs_id") or "")
        if not obs_id:
            return False
        if resp is not None and shown_items is None and shown_map is None:
            shown_items, shown_map = _extract_shown_from_resp(resp)

        p = db_path()
        conn = _open_db(p)
        if conn is None:
            return False
        try:
            staged_cands = []
            staged_comps = {}
            row = conn.execute(
                "SELECT candidates_json, components_json FROM search_obs_staging WHERE obs_id=?",
                (obs_id,),
            ).fetchone()
            if row:
                try:
                    staged_cands = json.loads(row[0] or "[]")
                except Exception:
                    staged_cands = []
                try:
                    staged_comps = json.loads(row[1] or "{}")
                except Exception:
                    staged_comps = {}
                conn.execute("DELETE FROM search_obs_staging WHERE obs_id=?", (obs_id,))

            # Merge components: staged (low-level FTS/vec/RRF/rerank) + in-process (tc.rank/recency)
            merged_comps: dict[str, dict] = {}
            for bid, d in staged_comps.items():
                if isinstance(d, dict):
                    merged_comps[bid] = dict(d)
            for bid, d in (bag.get("components") or {}).items():
                if isinstance(d, dict):
                    merged_comps.setdefault(bid, {}).update(d)

            s_map = _extract_shown_map(shown_items=shown_items, shown_map=shown_map)
            shown_bare_to_short: dict[str, str] = {}
            for short_id, eid in s_map.items():
                b = _sid(eid)
                if b and b not in shown_bare_to_short:
                    shown_bare_to_short[b] = short_id

            # Build unified top-30 candidate list:
            # 1) rank_order (post tc.rank) first, 2) local candidates, 3) staged top-30, 4) any shown items
            cap = top_k_limit()
            merged_cands = []
            seen_bare = set()

            def _add_list(lst):
                for item in lst or []:
                    if not isinstance(item, dict):
                        continue
                    eid = str(item.get("event_id") or item.get("ev") or item.get("id") or "").strip()
                    bid = _sid(eid)
                    if not bid or bid in seen_bare:
                        continue
                    seen_bare.add(bid)
                    short_id = shown_bare_to_short.get(bid)
                    merged_cands.append({
                        "rank": len(merged_cands) + 1,
                        "event_id": eid,
                        "bare_id": bid,
                        "short_id": short_id,
                        "shown": short_id is not None,
                        "useful": False,
                        "total_score": _r(item.get("score"), 6) or 0.0,
                        "source": str(item.get("source") or "personal"),
                        "components": merged_comps.get(bid) or {},
                    })
                    if len(merged_cands) >= cap:
                        return True
                return False

            if not _add_list(bag.get("rank_order")):
                if not _add_list(bag.get("candidates")):
                    if not _add_list(staged_cands):
                        # Ensure any shown item not already in the list is still captured
                        extra_shown = [
                            {"event_id": eid, "score": 0.0, "source": "shown"}
                            for eid in s_map.values()
                        ]
                        _add_list(extra_shown)

            # Skip writing if no search ran and nothing was shown
            if not merged_cands and not s_map:
                conn.commit()
                return False

            ts = float(bag.get("ts") or time.time())
            eff_query = str(query or bag.get("query") or "")[:500]
            eff_sa = _norm_search_as(search_as) or str(bag.get("search_as") or "")
            eff_agent = str(agent_id or bag.get("agent_id") or "")[:120]
            eff_session = str(session or bag.get("session") or "")[:120]
            eff_ref = str(msg_ref or bag.get("msg_ref") or "")[:120]
            eff_um = str(user_message or bag.get("user_message") or "")[:300]

            conn.execute(
                """INSERT OR REPLACE INTO search_turns (
                    obs_id, ts, ts_iso, agent_id, session, msg_ref,
                    query, search_as, user_message,
                    candidates_json, shown_map_json,
                    used_ids_raw, used_event_ids_json, turn2_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)""",
                (
                    obs_id,
                    ts,
                    _iso_utc(ts),
                    eff_agent,
                    eff_session,
                    eff_ref,
                    eff_query,
                    eff_sa,
                    eff_um,
                    json.dumps(merged_cands, ensure_ascii=False, separators=(",", ":")),
                    json.dumps(s_map, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            conn.commit()
            _maybe_prune(conn, p)
            return True
        finally:
            conn.close()
    except Exception:
        return False


def record_turn2(
    session: str = "",
    agent_id: str = "",
    msg_ref: str = "",
    used_ids=None,
    hit_map: dict | None = None,
) -> bool:
    """Attach Turn 2 `used_ids` (mapping m1..mN -> event_ids) to the matching Turn 1 record."""
    if not enabled():
        return False
    try:
        tokens = _parse_used_tokens(used_ids)
        sess = str(session or "").strip()
        ref = str(msg_ref or "").strip()
        agent = str(agent_id or "").strip()
        if not tokens and not ref and not sess:
            return False

        p = db_path()
        if not os.path.isfile(p):
            return False
        conn = _open_db(p)
        if conn is None:
            return False
        try:
            row = None
            base_ref = ref[:-4] if ref.endswith("-end") else ref
            if base_ref:
                row = conn.execute(
                    "SELECT obs_id, candidates_json, shown_map_json FROM search_turns "
                    "WHERE msg_ref IN (?, ?) AND (? = '' OR session = ?) "
                    "ORDER BY ts DESC LIMIT 1",
                    (base_ref, ref, sess, sess),
                ).fetchone()
            if row is None and sess:
                cutoff = time.time() - TURN2_LOOKBACK_SEC
                if agent:
                    row = conn.execute(
                        "SELECT obs_id, candidates_json, shown_map_json FROM search_turns "
                        "WHERE session = ? AND agent_id = ? AND turn2_ts IS NULL AND ts >= ? "
                        "ORDER BY ts DESC LIMIT 1",
                        (sess, agent, cutoff),
                    ).fetchone()
                if row is None:
                    row = conn.execute(
                        "SELECT obs_id, candidates_json, shown_map_json FROM search_turns "
                        "WHERE session = ? AND turn2_ts IS NULL AND ts >= ? "
                        "ORDER BY ts DESC LIMIT 1",
                        (sess, cutoff),
                    ).fetchone()
            if row is None:
                return False

            obs_id, cands_raw, smap_raw = row
            try:
                cands = json.loads(cands_raw or "[]")
            except Exception:
                cands = []
            try:
                smap = json.loads(smap_raw or "{}")
            except Exception:
                smap = {}
            extra_map = dict(hit_map) if isinstance(hit_map, dict) else {}

            resolved_eids = []
            seen = set()
            for tok in tokens:
                mapped = smap.get(tok) or extra_map.get(tok)
                if not mapped and not re.fullmatch(r"[mf]\d+", tok):
                    mapped = tok
                eid = str(mapped or "").strip()
                if eid and eid not in seen:
                    seen.add(eid)
                    resolved_eids.append(eid)

            used_bare = {_sid(e) for e in resolved_eids if _sid(e)}
            for c in cands:
                if isinstance(c, dict):
                    bid = _sid(c.get("bare_id") or c.get("event_id"))
                    if bid and bid in used_bare:
                        c["useful"] = True

            raw_str = (
                json.dumps(used_ids, ensure_ascii=False, separators=(",", ":"))
                if isinstance(used_ids, (list, tuple))
                else str(used_ids or "").strip()
            )
            conn.execute(
                "UPDATE search_turns SET candidates_json=?, used_ids_raw=?, used_event_ids_json=?, turn2_ts=? "
                "WHERE obs_id=?",
                (
                    json.dumps(cands, ensure_ascii=False, separators=(",", ":")),
                    raw_str,
                    json.dumps(resolved_eids, ensure_ascii=False, separators=(",", ":")),
                    time.time(),
                    obs_id,
                ),
            )
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception:
        return False
