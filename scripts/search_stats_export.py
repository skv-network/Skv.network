#!/usr/bin/env python3
"""Export passive turn contextual memory search statistics for offline ranking analysis.

Usage:
    python3 scripts/search_stats_export.py --since 2027-01-01
    python3 scripts/search_stats_export.py --since 2027-01-01 --format csv --out /tmp/stats.csv
    python3 scripts/search_stats_export.py --db /path/to/search_stats.db --limit 100
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "src"))

from app import search_stats as SS  # noqa: E402


def _parse_date_bound(val: str, end_of_day: bool = False) -> float | None:
    s = str(val or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            if fmt == "%Y-%m-%d" and end_of_day:
                dt = dt.replace(hour=23, minute=59, second=59)
            return dt.timestamp()
        except ValueError:
            continue
    raise ValueError(f"Unsupported date format: {val!r} (expected YYYY-MM-DD or ISO-8601)")


def query_turns(
    db_file: str,
    since: str = "",
    until: str = "",
    session: str = "",
    agent: str = "",
    limit: int = 0,
) -> list[dict]:
    if not os.path.isfile(db_file):
        return []
    where = []
    params: list = []
    since_ts = _parse_date_bound(since, end_of_day=False) if since else None
    until_ts = _parse_date_bound(until, end_of_day=True) if until else None
    if since_ts is not None:
        where.append("ts >= ?")
        params.append(since_ts)
    if until_ts is not None:
        where.append("ts <= ?")
        params.append(until_ts)
    if session:
        where.append("session = ?")
        params.append(session)
    if agent:
        where.append("agent_id = ?")
        params.append(agent)

    sql = (
        "SELECT obs_id, ts, ts_iso, agent_id, session, msg_ref, query, search_as, "
        "user_message, candidates_json, shown_map_json, used_ids_raw, used_event_ids_json, turn2_ts "
        "FROM search_turns"
    )
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY ts ASC"
    if limit and limit > 0:
        sql += " LIMIT ?"
        params.append(int(limit))

    conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=5)
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()

    out = []
    for r in rows:
        try:
            cands = json.loads(r[9] or "[]")
        except Exception:
            cands = []
        try:
            smap = json.loads(r[10] or "{}")
        except Exception:
            smap = {}
        try:
            used_eids = json.loads(r[12] or "[]") if r[12] else []
        except Exception:
            used_eids = []
        out.append({
            "obs_id": r[0],
            "ts": r[1],
            "ts_iso": r[2],
            "agent_id": r[3] or "",
            "session": r[4] or "",
            "msg_ref": r[5] or "",
            "query": r[6] or "",
            "search_as": r[7] or "",
            "user_message": r[8] or "",
            "shown_count": sum(1 for c in cands if isinstance(c, dict) and c.get("shown")),
            "useful_count": sum(1 for c in cands if isinstance(c, dict) and c.get("useful")),
            "shown_map": smap,
            "used_ids_raw": r[11] or "",
            "used_event_ids": used_eids,
            "turn2_ts": r[13],
            "candidates": cands,
        })
    return out


def export_records(records: list[dict], fmt: str, fh) -> None:
    if fmt == "json":
        json.dump(records, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
        return
    if fmt == "jsonl":
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        return
    if fmt == "csv":
        comp_keys: list[str] = []
        seen_k = set()
        for rec in records:
            for c in rec.get("candidates") or []:
                for k in (c.get("components") or {}).keys():
                    if k not in seen_k:
                        seen_k.add(k)
                        comp_keys.append(k)
        comp_keys.sort()
        base_cols = [
            "obs_id", "ts_iso", "agent_id", "session", "msg_ref", "query", "search_as",
            "rank", "event_id", "short_id", "shown", "useful", "total_score", "source",
        ]
        writer = csv.DictWriter(fh, fieldnames=base_cols + [f"comp_{k}" for k in comp_keys])
        writer.writeheader()
        for rec in records:
            for c in rec.get("candidates") or []:
                row = {
                    "obs_id": rec["obs_id"],
                    "ts_iso": rec["ts_iso"],
                    "agent_id": rec["agent_id"],
                    "session": rec["session"],
                    "msg_ref": rec["msg_ref"],
                    "query": rec["query"],
                    "search_as": rec["search_as"],
                    "rank": c.get("rank"),
                    "event_id": c.get("event_id"),
                    "short_id": c.get("short_id") or "",
                    "shown": int(bool(c.get("shown"))),
                    "useful": int(bool(c.get("useful"))),
                    "total_score": c.get("total_score"),
                    "source": c.get("source") or "",
                }
                comps = c.get("components") or {}
                for k in comp_keys:
                    row[f"comp_{k}"] = comps.get(k, "")
                writer.writerow(row)
        return
    raise ValueError(f"Unsupported format: {fmt}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Export SKV turn contextual search statistics.")
    ap.add_argument("--db", default=SS.db_path(), help="Path to search_stats SQLite DB")
    ap.add_argument("--since", default="", help="Start UTC date/timestamp (YYYY-MM-DD or ISO-8601)")
    ap.add_argument("--until", default="", help="End UTC date/timestamp (YYYY-MM-DD or ISO-8601)")
    ap.add_argument("--session", default="", help="Filter by session_id")
    ap.add_argument("--agent", default="", help="Filter by agent_id")
    ap.add_argument("--limit", type=int, default=0, help="Maximum number of turns to export")
    ap.add_argument("--format", choices=("jsonl", "json", "csv"), default="jsonl", help="Output format")
    ap.add_argument("--out", default="", help="Output file path (default: stdout)")
    args = ap.parse_args(argv)

    records = query_turns(
        args.db,
        since=args.since,
        until=args.until,
        session=args.session,
        agent=args.agent,
        limit=args.limit,
    )
    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="") as fh:
            export_records(records, args.format, fh)
    else:
        export_records(records, args.format, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
