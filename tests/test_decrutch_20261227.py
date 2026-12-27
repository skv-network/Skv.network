"""GB-86 phase 1: alias, letter, clock, inbox retry, migration dry-run."""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "ops"))

from app.room.identity import find_by_token, identify, token_hash
from app.room.schema import ensure


def test_alias_cannot_authenticate():
    conn = sqlite3.connect(":memory:")
    ensure(conn)
    conn.execute(
        "INSERT INTO agents (id, key_id, chain_id, name, display_name, role, token_hash, created_at, last_seen_at) "
        "VALUES ('grok-bot','k1','ch','grok-bot','grok-bot','assistant',?, 't','t')",
        (token_hash("real-token"),),
    )
    conn.execute(
        "CREATE TABLE actor_alias (label TEXT PRIMARY KEY, actor_id TEXT, updated_at TEXT)"
    )
    conn.execute("INSERT INTO actor_alias VALUES ('tok:c1987a6d066f7f69','grok-bot','t')")
    conn.commit()
    assert find_by_token(conn, "k1", "ch", token_hash("real-token"))[0] == "grok-bot"
    assert find_by_token(conn, "k1", "ch", "c1987a6d066f7f69" + "ab" * 24) is None


def test_empty_key_id_updates_that_row_only():
    conn = sqlite3.connect(":memory:")
    ensure(conn)
    old = token_hash("old-token")
    other = token_hash("other-token")
    conn.execute(
        "INSERT INTO agents (id, key_id, chain_id, name, display_name, role, token_hash, created_at, last_seen_at, session_id) "
        "VALUES ('grok-bot','','ch','grok-bot','grok-bot','assistant',?, 't','t','s')",
        (old,),
    )
    conn.execute(
        "INSERT INTO agents (id, key_id, chain_id, name, display_name, role, token_hash, created_at, last_seen_at, session_id) "
        "VALUES ('other','k-request','ch','other','other','assistant',?, 't','t','s')",
        (other,),
    )
    conn.commit()
    out = identify(conn, "k-request", "ch", "grok-bot", agent_token="old-token", session_id="s")
    assert out.get("error") is None
    assert out["name"] == "grok-bot"
    assert out.get("agent_token") and out["agent_token"] != "old-token"
    row = conn.execute("SELECT token_hash FROM agents WHERE key_id='' AND id='grok-bot'").fetchone()
    assert row[0] != old
    still = conn.execute("SELECT token_hash FROM agents WHERE key_id='k-request' AND id='other'").fetchone()
    assert still[0] == other
    assert conn.execute("SELECT 1 FROM agents WHERE key_id='k-request' AND id='grok-bot'").fetchone() is None


def test_raw_token_never_stored_and_fifth_show_uses_turn_no(tmp_path, monkeypatch):
    import app.l1_letter as L
    import app.shelves as shelves
    monkeypatch.setattr(shelves, "BASE_DIR", str(tmp_path))
    shelves._ready.clear()
    uid = "letter-user"
    raw = "NotAName_raw_token_value_1234567890"
    saved = L.save(uid, actor=raw, chain="ch", l1_sid="s", letter=["one point"], turn_no=10)
    assert saved
    stored = L._conn(uid).execute("SELECT actor_id FROM l1_letter").fetchone()[0]
    assert stored != raw
    assert stored.startswith("tok:")
    assert raw not in stored
    named = L.save(uid, actor="grok-bot", chain="ch", l1_sid="s2", letter=["keep this"], turn_no=10)
    assert named
    first, early, fifth = {}, {}, {}
    L.attach(first, uid, actor="grok-bot", chain="ch", turn_no=10, is_step1=True)
    assert "letter_from_past" in first
    L.attach(early, uid, actor="grok-bot", chain="ch", turn_no=14, is_step1=True)
    assert "letter_from_past" not in early
    L.attach(fifth, uid, actor="grok-bot", chain="ch", turn_no=15, is_step1=True)
    assert fifth["letter_from_past"]["points"][0]["text"] == "keep this"
    shown = L._conn(uid).execute(
        "SELECT shown_fifth FROM l1_letter WHERE actor_id='grok-bot' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert shown[0] == 15
    other = {}
    L.attach(other, uid, actor="grok-bot", chain="ch-other", turn_no=20, is_step1=True)
    assert "letter_from_past" not in other


def test_clock_follows_account_zone(monkeypatch):
    from datetime import datetime, timezone
    from app.server_time import format_server_time
    monkeypatch.setattr("app.server_time.account_tz", lambda uid="": "America/New_York")
    stamp = format_server_time("u", now=datetime(2026, 12, 27, 17, 10, 18, tzinfo=timezone.utc))
    assert stamp.startswith("2026-12-27 12:10:18")
    assert "ago" not in stamp


def test_inbox_retry_is_one_message():
    from app.room.inbox import send_message
    conn = sqlite3.connect(":memory:")
    ensure(conn)
    a = send_message(conn, "ch", "grok-build", "all", "status is ready now")
    b = send_message(conn, "ch", "grok-build", "all", "status is ready now")
    assert a["ok"] and b["ok"]
    assert a["msg_id"] == b["msg_id"]
    assert b.get("duplicate") is True
    n = conn.execute("SELECT COUNT(*) FROM room_inbox").fetchone()[0]
    assert n == 1


def test_revise_does_not_enqueue(tmp_path, monkeypatch):
    import app.board as board
    import app.shelves as shelves
    monkeypatch.setattr(shelves, "BASE_DIR", str(tmp_path))
    uid = "u-inbox"
    name = shelves._name(uid)
    open(os.path.join(tmp_path, name + ".db"), "w").close()
    calls = []
    monkeypatch.setattr(board, "commit_note", lambda *a, **k: calls.append(1) or {"op": "inbox_to"})
    note = "to grok-bot: please look at the lease"
    board.paint_turn(
        {"verdict": "revise", "saved": False}, uid, note=note, draft="the draft",
    )
    assert calls == []
    board.paint_turn(
        {"verdict": "pass", "saved": True}, uid, note=note, draft="the draft",
    )
    assert calls == [1]


def test_l1_package_drops_extra_turns_over_the_text_budget():
    from app.summary_package import L1_MIN_TURNS, L1_PACKAGE_TEXT_BUDGET, _fit_l1_batch
    turns = [{"text": "x" * 2000, "event_id": "e%d" % i} for i in range(15)]
    ids = ["e%d" % i for i in range(15)]
    kept, kids = _fit_l1_batch(turns, ids)
    assert len(kept) == L1_MIN_TURNS
    assert len(kids) == L1_MIN_TURNS
    assert sum(len(t["text"]) for t in kept) <= L1_PACKAGE_TEXT_BUDGET or len(kept) == L1_MIN_TURNS


def test_migration_dry_run_leaves_excluded_labels(tmp_path, capsys):
    import decrutch_migrate_20261227 as mig
    account = tmp_path / "account.db"
    mcp = tmp_path / "mcp.db"
    rest = tmp_path / "rest.db"
    conn = sqlite3.connect(account)
    conn.execute(
        "CREATE TABLE actor_alias (label TEXT PRIMARY KEY, actor_id TEXT, updated_at TEXT)"
    )
    conn.execute("INSERT INTO actor_alias VALUES (?,?, 't')", (mig.LABEL, "grok-bot"))
    conn.execute(
        "CREATE TABLE event_metadata (event_id TEXT, actor_agent_id TEXT, chain_id TEXT)"
    )
    conn.execute("CREATE TABLE agent_light_state (key_id TEXT, actor_id TEXT)")
    conn.execute(
        "CREATE TABLE summary_duty_leases (chain_id TEXT, level TEXT, watermark TEXT, agent_id TEXT, acquired_at REAL, expires_at REAL)"
    )
    conn.execute("CREATE TABLE l1_letter (id INTEGER PRIMARY KEY, actor_id TEXT, chain_id TEXT)")
    conn.execute("INSERT INTO event_metadata VALUES ('a', ?, ?)", (mig.LABEL, mig.OWNER_CHAIN))
    conn.execute("INSERT INTO event_metadata VALUES ('b', ?, '')", (mig.LABEL,))
    conn.execute("INSERT INTO event_metadata VALUES ('c', ?, ?)", (mig.LABEL, mig.TIRE_CHAIN))
    for bad in mig.EXCLUDED:
        conn.execute("INSERT INTO event_metadata VALUES ('x', ?, ?)", (bad, mig.OWNER_CHAIN))
    conn.execute("INSERT INTO agent_light_state VALUES ('k', ?)", (mig.LABEL,))
    conn.execute("INSERT INTO l1_letter (actor_id, chain_id) VALUES (?, ?)", (mig.LABEL, mig.OWNER_CHAIN))
    conn.commit()
    conn.close()
    c2 = sqlite3.connect(mcp)
    c2.execute("CREATE TABLE tw_ref (k TEXT, last_ref INT, t REAL)")
    c2.execute("INSERT INTO tw_ref VALUES (?, 3, 1)", ("user#" + mig.LABEL,))
    c2.execute("INSERT INTO tw_ref VALUES (?, 9, 1)", ("user#" + mig.EXCLUDED[0],))
    c2.commit()
    c2.close()
    c3 = sqlite3.connect(rest)
    c3.execute("CREATE TABLE rtw_ref (k TEXT, last_ref INT, t REAL)")
    c3.execute("INSERT INTO rtw_ref VALUES ('user#grok-bot', 1, 1)")
    c3.commit()
    c3.close()
    rc = mig.main(["--account", str(account), "--mcp", str(mcp), "--rest", str(rest)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "mode=dry-run" in out
    assert "event_metadata" in out
    assert mig.TIRE_CHAIN not in out
    again = sqlite3.connect(account)
    assert again.execute(
        "SELECT COUNT(*) FROM event_metadata WHERE actor_agent_id=?", (mig.LABEL,)
    ).fetchone()[0] == 3
    for bad in mig.EXCLUDED:
        assert again.execute(
            "SELECT COUNT(*) FROM event_metadata WHERE actor_agent_id=?", (bad,)
        ).fetchone()[0] == 1
    again.close()
