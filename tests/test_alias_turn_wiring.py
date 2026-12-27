"""Actor alias wiring: pause, missed turns, server_time, L1 lease. No search retriever."""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "mcp"))

from app.room.identity import bind_actor_alias
from app.room.schema import ensure
from app.step_zero_light import _ensure_state, check_turn_signal


def test_alias_event_time_is_not_a_long_pause():
    conn = sqlite3.connect(":memory:")
    ensure(conn)
    conn.execute(
        "CREATE TABLE event_metadata (event_id TEXT, time_str TEXT, raw_dialogue TEXT, actor_agent_id TEXT)"
    )
    _ensure_state(conn)
    bind_actor_alias(conn, "tok:c1987a6d066f7f69", "grok-bot")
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
    assert hint == ""
    assert "Pause" not in hint


def test_via_alias_shares_base_turn_ref_and_direct_actor_does_not(tmp_path, monkeypatch):
    import mcp_skv as m

    monkeypatch.setattr(m, "COMPACT_DB", str(tmp_path / "tw.db"))
    c = m._tw_cov_db()
    c.execute("insert into tw_ref values(?,?,?)", ("user", 3492, 1))
    c.execute("insert into tw_ref values(?,?,?)", ("user#grok-bot", 3137, 1))
    c.execute("insert into tw_ref values(?,?,?)", ("user#grok-build", 6, 1))
    c.commit()
    c.close()

    m._tr()["room_who"] = {
        "ok": True,
        "via_alias": True,
        "actor_id": "grok-bot",
        "alias_ids": ["grok-bot", "tok:c1987a6d066f7f69"],
    }
    prev, gap, missing = m._tw_ref("user#grok-bot", (3493, 3493), False)
    assert prev == 3492
    assert gap == 0
    assert missing == []

    m._tr()["room_who"] = {
        "ok": True,
        "via_alias": False,
        "actor_id": "grok-build",
        "alias_ids": ["grok-build"],
    }
    prev_b, gap_b, _ = m._tw_ref("user#grok-build", (7, 7), False)
    assert prev_b == 6
    assert gap_b == 0


def test_local_times_moscow_rewrites_utc_clock():
    import mcp_skv as m

    loc = m._local_times("2026-12-27 17:10:18 UTC", "Europe/Moscow")
    assert "20:10" in loc
    assert "MSK" in loc
    assert "UTC" not in loc


def test_with_time_overwrites_existing_utc_stamp(monkeypatch):
    import mcp_skv as m

    monkeypatch.setattr(m, "_user_tz", lambda: "Europe/Moscow")
    wrapped = m._with_time(lambda: '{"server_time":"2026-12-27 17:10:18 UTC","ok":true}', "turn")
    out = json.loads(wrapped())
    assert "20:10" in out["server_time"]
    assert "MSK" in out["server_time"]
    assert "UTC" not in out["server_time"]


def test_l1_lease_held_by_tok_label_still_returns_package():
    from app.summary_package import build_l1_package

    conn = sqlite3.connect(":memory:")
    ensure(conn)
    conn.execute(
        "CREATE TABLE event_metadata ("
        "event_id TEXT, time_str TEXT, raw_dialogue TEXT, essence TEXT, actor_agent_id TEXT)"
    )
    tok = "tok:c1987a6d066f7f69"
    bind_actor_alias(conn, tok, "grok-bot")
    for i in range(10):
        conn.execute(
            "INSERT INTO event_metadata (event_id, time_str, raw_dialogue, essence, actor_agent_id) "
            "VALUES (?,?,?,?,?)",
            ("ev%d" % i, "2026-12-27 17:0%d" % (i % 10), "turn %d" % i, "", tok),
        )
    conn.execute(
        "CREATE TABLE summary_duty_leases ("
        "chain_id TEXT NOT NULL DEFAULT '', level TEXT NOT NULL, watermark TEXT NOT NULL, "
        "agent_id TEXT NOT NULL, acquired_at REAL NOT NULL, expires_at REAL NOT NULL, "
        "PRIMARY KEY (chain_id, level))"
    )
    conn.execute(
        "INSERT INTO summary_duty_leases VALUES ('','l1','1',?,0,9999999999)",
        (tok,),
    )
    conn.commit()
    pkg = build_l1_package(conn, agent_id="grok-bot", chain_id=None, now=1_700_000_000)
    assert pkg is not None
    assert pkg.get("turns")
