"""Canonical actor wiring: pause, turn-watch, clock, L1 lease. No search retriever."""
from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "mcp"))

from app.room.schema import ensure
from app.step_zero_light import _ensure_state, check_turn_signal


def test_canonical_event_time_is_not_a_long_pause():
    conn = sqlite3.connect(":memory:")
    ensure(conn)
    conn.execute(
        "CREATE TABLE event_metadata (event_id TEXT, time_str TEXT, raw_dialogue TEXT, actor_agent_id TEXT)"
    )
    _ensure_state(conn)
    now = datetime(2026, 12, 27, 17, 10, tzinfo=timezone.utc)
    stale = (now - timedelta(hours=143)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO agent_light_state (key_id, actor_id, profile_version, profile_seq, last_turn_at, last_seen_at) "
        "VALUES ('k1','grok-bot','',0,?,?)",
        (stale, stale),
    )
    conn.execute(
        "INSERT INTO event_metadata (event_id, time_str, actor_agent_id) VALUES (?,?,?)",
        ("e1", "2026-12-27 17:08", "grok-bot"),
    )
    conn.commit()
    hint = check_turn_signal(conn, "k1", "grok-bot", context_state="normal", now=now)
    assert hint == ""
    assert "Pause" not in hint


def test_other_label_does_not_clear_the_pause():
    conn = sqlite3.connect(":memory:")
    ensure(conn)
    conn.execute(
        "CREATE TABLE event_metadata (event_id TEXT, time_str TEXT, raw_dialogue TEXT, actor_agent_id TEXT)"
    )
    _ensure_state(conn)
    now = datetime(2026, 12, 27, 17, 10, tzinfo=timezone.utc)
    stale = (now - timedelta(hours=143)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO agent_light_state (key_id, actor_id, profile_version, profile_seq, last_turn_at, last_seen_at) "
        "VALUES ('k1','grok-bot','',0,?,?)",
        (stale, stale),
    )
    conn.execute(
        "INSERT INTO event_metadata (event_id, time_str, actor_agent_id) VALUES (?,?,?)",
        ("e1", "2026-12-27 17:08", "tok:c1987a6d066f7f69"),
    )
    conn.commit()
    hint = check_turn_signal(conn, "k1", "grok-bot", context_state="normal", now=now)
    assert "Pause" in hint


def test_turn_watch_uses_only_the_actor_key(tmp_path, monkeypatch):
    import mcp_skv as m

    monkeypatch.setattr(m, "COMPACT_DB", str(tmp_path / "tw.db"))
    c = m._tw_cov_db()
    c.execute("insert into tw_ref values(?,?,?)", ("user", 3492, 1))
    c.execute("insert into tw_ref values(?,?,?)", ("user#grok-bot", 3137, 1))
    c.execute("insert into tw_ref values(?,?,?)", ("user#grok-build", 6, 1))
    c.commit()
    c.close()

    prev, gap, missing = m._tw_ref("user#grok-bot", (3138, 3138), False)
    assert prev == 3137
    assert gap == 0
    assert missing == []

    prev_b, gap_b, _ = m._tw_ref("user#grok-build", (7, 7), False)
    assert prev_b == 6
    assert gap_b == 0


def test_server_time_uses_account_zone_without_age(monkeypatch):
    from app.server_time import format_server_time
    from datetime import datetime, timezone

    monkeypatch.setattr("app.server_time.account_tz", lambda uid="": "Europe/Moscow")
    stamp = format_server_time("", now=datetime(2026, 12, 27, 17, 10, 18, tzinfo=timezone.utc))
    assert "20:10:18" in stamp
    assert "ago" not in stamp
    assert "UTC" not in stamp


def test_l1_lease_matches_the_canonical_name_only():
    from app.summary_package import build_l1_package

    conn = sqlite3.connect(":memory:")
    ensure(conn)
    conn.execute(
        "CREATE TABLE event_metadata ("
        "event_id TEXT, time_str TEXT, raw_dialogue TEXT, essence TEXT, actor_agent_id TEXT)"
    )
    for i in range(10):
        conn.execute(
            "INSERT INTO event_metadata (event_id, time_str, raw_dialogue, essence, actor_agent_id) "
            "VALUES (?,?,?,?,?)",
            ("ev%d" % i, "2026-12-27 17:0%d" % (i % 10), "turn %d" % i, "", "grok-bot"),
        )
    conn.execute(
        "CREATE TABLE summary_duty_leases ("
        "chain_id TEXT NOT NULL DEFAULT '', level TEXT NOT NULL, watermark TEXT NOT NULL, "
        "agent_id TEXT NOT NULL, acquired_at REAL NOT NULL, expires_at REAL NOT NULL, "
        "PRIMARY KEY (chain_id, level))"
    )
    conn.execute(
        "INSERT INTO summary_duty_leases VALUES ('','l1','1','grok-bot',0,9999999999)"
    )
    conn.commit()
    pkg = build_l1_package(conn, agent_id="grok-bot", chain_id=None, now=1_700_000_000)
    assert pkg is not None
    assert pkg.get("turns")

    conn.execute("UPDATE summary_duty_leases SET agent_id='tok:c1987a6d066f7f69'")
    conn.commit()
    held = build_l1_package(conn, agent_id="grok-bot", chain_id=None, now=1_700_000_000)
    assert held is None
