"""GB-86 phase 2: account zone, explicit UTC, profile source, recap, while_away, snippets, L2, used_ids."""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone, date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "mcp"))


class _Open:
    def __init__(self, conn):
        self._c = conn

    def close(self):
        return None

    def __getattr__(self, name):
        return getattr(self._c, name)


def test_today_window_uses_the_account_zone(monkeypatch):
    import app.server_time as st
    from app.turn_pack.core import window_for_turn
    from app.turn_pack.window import msk_today

    def zone(uid=""):
        return "America/New_York" if uid == "ny" else "Europe/Moscow"

    monkeypatch.setattr(st, "account_tz", zone)
    now = datetime(2026, 12, 28, 2, 30, tzinfo=timezone.utc)
    assert msk_today(now, uid="ny").isoformat() == "2026-12-27"
    assert msk_today(now, uid="msk").isoformat() == "2026-12-28"
    seen = {}

    def wrap(now=None, uid=""):
        seen["uid"] = uid
        return date(2026, 12, 27)

    monkeypatch.setattr("app.turn_pack.msk_today", wrap)
    window, _src = window_for_turn("what happened yesterday", uid="ny-user")
    assert seen["uid"] == "ny-user"
    assert window["since"] == "2026-12-26"
    assert window["label"] == "yesterday"


def test_explicit_utc_stays_utc(monkeypatch, tmp_path):
    import app.shelves as shelves
    from app.profile import get_tz, set_tz, stored_tz
    from app.server_time import account_tz

    monkeypatch.setattr(shelves, "BASE_DIR", str(tmp_path))
    shelves._ready.clear()
    uid = "phase2@example.invalid"
    assert stored_tz(uid) is None
    assert get_tz(uid) == "UTC"
    assert account_tz(uid) == "Europe/Moscow"
    set_tz(uid, "UTC")
    assert stored_tz(uid) == "UTC"
    assert account_tz(uid) == "UTC"
    set_tz(uid, "America/New_York")
    assert account_tz(uid) == "America/New_York"


def test_profile_candidate_ignores_the_agent_reply():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    import app.profile as P
    old_db, old_shared = P._db, P.SHARED_DB
    try:
        P.SHARED_DB = path + ".flags"
        P._db = lambda uid: _Open(conn)
        P.ensure(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS event_metadata (event_id TEXT, raw_dialogue TEXT)")
        P.set_flag("u1", True)
        rule = "From now on always answer in Russian, that is a lasting rule."
        P.apply("u1", "u1::ea", "Instructions to Build: from now on log map usage in BUILD_PROGRESS.", "", None)
        P.apply("u1", "u1::eq", "Q: " + rule + "\nA: I will always answer in Russian.", "I will always answer in Russian.", None)
        P.apply("u1", "u1::er", rule, rule, None)
        n = conn.execute("SELECT COUNT(*) FROM profile_duties WHERE kind='profile_candidate' AND status='open'").fetchone()[0]
        assert n == 1
    finally:
        P._db = old_db
        P.SHARED_DB = old_shared
        conn.close()
        os.remove(path)


def test_recap_is_not_saved_twice(tmp_path, monkeypatch):
    import app.turn_watch_rest as TW

    monkeypatch.setattr(TW, "DB", str(tmp_path / "rest.db"))
    calls = []

    def req(key, method, path, body):
        calls.append(body["query"])
        return {"ok": True, "event_id": "u::remember_%d" % len(calls)}

    one = [{"ref": "t11u", "user": "hi", "answer": "yo"}]
    first = TW.save_recaps(req, "k", "user#a", one, "s", [], lambda t, s: t)
    second = TW.save_recaps(req, "k", "user#a", one, "s", [], lambda t, s: t)
    assert first["recap_saved"] == 1
    assert second["recap_saved"] == 0
    assert second["recap_already_saved"] == ["t11u"]
    pair = [
        {"ref": "t12u", "user": "a", "answer": "b"},
        {"ref": "t12u", "user": "a", "answer": "b"},
    ]
    third = TW.save_recaps(req, "k", "user#a", pair, "s", [], lambda t, s: t)
    assert third["recap_saved"] == 1
    assert third["recap_already_saved"] == ["t12u"]
    assert len(calls) == 2


def test_while_away_is_not_sliced(monkeypatch):
    from app import turn_diet17 as diet

    text = "grok-bot 10:00 MSK: the whole gist stays [ev:remember_9@grok-bot] " + ("word " * 80)
    resp = {"facts": [], "while_away": text, "duties": [], "board": []}
    diet.apply_quotas(resp, message="hello")
    assert resp["while_away"] == text
    assert "…" not in resp["while_away"]


def test_memory_snippets_are_not_cut(monkeypatch):
    from app.memory_recall import _best_snippet
    from app.memory_v2 import build_hits

    text = "Always cite the event id. " + ("noise " * 50)
    snip = _best_snippet(text, ["cite"], 8)
    assert "…" not in snip
    assert "cite" in snip.lower()
    full = "A" * 400 + " tail."

    def rows(uid, ids):
        return {"e1": {"rowid": 1, "event_id": "e1", "date": "2026-12-27", "text": full}}

    monkeypatch.setattr("app.memory_v2._event_rows", rows)
    hits, _used = build_hits("u", [("e1", "fts", 1.0)], budget=20)
    assert hits[0]["text"] == full
    assert "…" not in hits[0]["text"]


def test_l2_package_carries_profile_for_review(monkeypatch):
    from app.summary_package import build_l2_package, l2_instruction

    instr = l2_instruction(2, "l1:1,l1:2")
    assert "Profile cleanup" in instr
    assert "profile_review" in instr
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE summary_l1 (session_id TEXT, topic TEXT, summary_text TEXT, "
        "created_at TEXT, from_rowid INT, to_rowid INT, chain_id TEXT)"
    )
    conn.execute("INSERT INTO summary_l1 VALUES ('s','t','sum','2026-12-27',1,2,'')")
    conn.execute(
        "CREATE TABLE summary_l2_blocks (period_key TEXT, chain_id TEXT, from_rowid INT, to_rowid INT, source TEXT)"
    )
    long_rule = "always cite the event id in every answer " + ("x" * 40)

    def snap(uid, chain_id=""):
        return {
            "rows": [{"id": "p1", "kind": "rule", "scope": "global", "text": long_rule}],
            "open_duties": [{"id": "pd_1", "kind": "profile_candidate", "signal": "always"}],
        }

    monkeypatch.setattr("app.profile.review_snapshot", snap)
    pkg = build_l2_package(conn, min_l1=1, max_l1=5, user_id="u1")
    assert pkg["profile_rows"][0]["text"] == long_rule
    assert pkg["profile_duties"][0]["id"] == "pd_1"


def test_used_ids_hint_when_hits_were_shown():
    from app.turn_pack.core import note_used_ids

    shown = {"facts": [{"fact": "whole hit", "ev": "remember_1"}], "guidance": {"mandatory": [], "optional": []}}
    note_used_ids(shown, "")
    assert any("used_ids" in line for line in shown["guidance"]["optional"])
    filled = {"facts": [{"fact": "whole hit"}], "guidance": {"mandatory": [], "optional": []}}
    note_used_ids(filled, "remember_1")
    assert filled["guidance"]["optional"] == []
    empty = {"facts": [], "guidance": {"mandatory": [], "optional": []}}
    note_used_ids(empty, "")
    assert empty["guidance"]["optional"] == []
