import ast
import hashlib
import os
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app import board as B
from app import cubes_v2 as CV2
from app import duty_now as DN
from app import rest_turn as RT
from app import turn_layer as TL
from app import turn_pack as TP
from app import turn_reminders as TR


def _init_events_db(path: str, n_events: int = 10, user: str = "u_step1"):
    c = sqlite3.connect(path)
    c.execute(
        "CREATE TABLE event_metadata ("
        "event_id TEXT PRIMARY KEY, session_id TEXT, timestamp TEXT, "
        "raw_dialogue TEXT, essence TEXT, topic TEXT, kind TEXT, chain_id TEXT)"
    )
    c.execute(
        "CREATE TABLE summary_l1 ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, topic TEXT, "
        "summary_text TEXT, created_at TEXT, from_rowid INTEGER, to_rowid INTEGER, chain_id TEXT)"
    )
    c.execute(
        "CREATE TABLE summary_l2_blocks ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, period_key TEXT, source TEXT, "
        "summary_text TEXT, from_rowid INTEGER, to_rowid INTEGER, chain_id TEXT)"
    )
    for i in range(1, n_events + 1):
        c.execute(
            "INSERT INTO event_metadata(event_id, session_id, timestamp, raw_dialogue, essence, topic, kind, chain_id) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                f"{user}::remember_{i}",
                "s1",
                f"2026-12-27T00:{i:02d}:00",
                f"User: msg {i}\nAssistant: ans {i}",
                f"essence {i}",
                "work",
                "dialogue",
                "",
            ),
        )
    c.commit()
    c.close()


def _make_rest_harness(tmp_path, monkeypatch, user="u_step1", events_db=None):
    db_file = str(tmp_path / "rest_turn.db")
    compact_db = str(tmp_path / "compact.db")
    pack_db = str(tmp_path / "pack.db")
    monkeypatch.setattr(RT, "DB", db_file)
    monkeypatch.setattr(RT, "COMPACT_DB", compact_db)
    monkeypatch.setenv("SKV_TURN_PACK_DB", pack_db)
    monkeypatch.setenv("SKV_SEAL_KEY", "test-seal-secret-key")
    monkeypatch.setattr(RT, "_lookup_ro", lambda key: {"key_id": "k1", "user_id": user, "chain_id": "", "key_name": "agent"})
    monkeypatch.setattr(RT, "_board_paint", lambda res, *a, **kw: res)
    monkeypatch.setattr(RT, "_board_rel", lambda *a, **kw: {})
    monkeypatch.setattr(RT, "_prof_rel", lambda *a, **kw: {})
    monkeypatch.setattr(RT, "_with_room", lambda key, r, *a, **kw: r)
    monkeypatch.setattr(RT, "_const_heartbeat", lambda r, *a, **kw: r)
    monkeypatch.setattr(RT, "_attach_hooks", lambda *a, **kw: None)
    monkeypatch.setattr(RT, "_note_board_task", lambda *a, **kw: None)
    monkeypatch.setattr(RT, "_apply_seal_gaps", lambda res, *a, **kw: res)
    monkeypatch.setattr(RT, "_turn_hits", lambda *a, **kw: ("q", []))

    saved_calls = []

    def fake_req(key, method, path, body=None, params=None, base=None):
        if path == "/constitution/status":
            return {"installed_by": user, "status": 200}
        if path.startswith("/event/"):
            return {"ok": False, "status": 404, "error": "not found"}
        if path == "/remember":
            saved_calls.append(dict(body or {}))
            eid = f"{user}::remember_{len(saved_calls)}"
            if events_db and (body or {}).get("query"):
                c = sqlite3.connect(events_db)
                c.execute(
                    "INSERT OR REPLACE INTO event_metadata(event_id, session_id, timestamp, raw_dialogue, essence, topic, kind, chain_id) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (eid, (body or {}).get("session_id") or "s1", "2026-12-27T01:00:00",
                     f"User: {(body or {}).get('query')}\nAssistant: {(body or {}).get('response')}",
                     "ess", "work", "dialogue", ""),
                )
                c.commit()
                c.close()
            out = {"status": "ok", "saved": [eid], "event_id": eid, "updated": False}
            if events_db:
                cd = DN.context_duties(user, events_db=events_db, shared_db=str(tmp_path / "no_shared.db"))
                if cd.get("summary_due"):
                    out["summary_due"] = cd["summary_due"]
            return out
        return {}

    monkeypatch.setattr(RT, "_req", fake_req)
    monkeypatch.setattr(RT, "_next_seal", _counter_seal())
    if events_db:
        from app import memory_v2
        monkeypatch.setattr(memory_v2, "db_path", lambda u: events_db)
    return {"pack_db": pack_db, "compact_db": compact_db, "rest_db": db_file, "saved_calls": saved_calls}


def _counter_seal():
    n = [0]
    def _fn(key, user, same=False):
        if not same or n[0] == 0:
            n[0] += 1
        return n[0]
    return _fn


def _pack_turn_count(pack_db: str, user: str, session: str = "rest") -> int:
    st, _ = TP._load_sess(pack_db, user, session)
    return int(st.get("turn") or 0)


def _duty_turn_count(compact_db: str, user: str, session: str = "rest") -> int:
    st = DN._load(compact_db, user, session)
    return int((st or {}).get("turn") or 0)


def test_two_step_10_user_turns_counts_10_not_20_and_fires_l1_on_turn11_step1(tmp_path, monkeypatch):
    user = "u_ten"
    events_db = str(tmp_path / "events.db")
    _init_events_db(events_db, n_events=0, user=user)
    h = _make_rest_harness(tmp_path, monkeypatch, user=user, events_db=events_db)

    # Also test board_session.turn_n stays at 10 (not 20)
    from app import shelves as SH
    monkeypatch.setattr(SH, "BASE_DIR", str(tmp_path))
    B._conn(user).close()

    for i in range(1, 11):
        r1 = RT._turn_main_impl("sk_test", f"user message {i}", session_id="s1", msg_ref=f"m{i}")
        assert r1["mode"] == "context"
        B.slice_for(user, "s1", "inbox", count_turn=True)

        r2 = RT._turn_main_impl("sk_test", f"user message {i}", draft=f"answer {i}", session_id="s1", msg_ref=f"m{i}")
        assert r2["verdict"] == "pass"
        assert r2["seal"]
        B.slice_for(user, "s1", "inbox", count_turn=False)
        assert "duty_now" not in r2
        assert "summary_due" not in r2
        assert "board_hint" not in r2
        assert "reminders" not in r2

    assert _pack_turn_count(h["pack_db"], user, "s1") == 10
    assert _duty_turn_count(h["compact_db"], user, "s1") == 10
    assert B._sess_load(user, "s1")["turn_n"] == 10

    # context_duties immediately sees the 10 uncovered events for L1
    cd10 = DN.context_duties(user, events_db=events_db, shared_db=str(tmp_path / "no_shared.db"))
    assert cd10.get("summary_due", {}).get("l1_pending") == 10

    # Turn 11 is cycle_turn=10 (heavy project slot, defers summary_due to cycle_turn=1);
    # Turn 12 Step 1 (cycle_turn=1) delivers L1 duty_now with l1_package!
    RT._turn_main_impl("sk_test", "user message 11", session_id="s1", msg_ref="m11")
    RT._turn_main_impl("sk_test", "user message 11", draft="answer 11", session_id="s1", msg_ref="m11")
    r12_1 = RT._turn_main_impl("sk_test", "user message 12", session_id="s1", msg_ref="m12")
    assert r12_1["mode"] == "context"
    assert r12_1.get("duty_now", {}).get("id") == "l1"
    sids = (r12_1["duty_now"].get("draft") or {}).get("source_event_ids") or []
    assert len(sids) >= 10


def test_step2_accepts_explicit_l1_summary_and_vote_close_without_emitting_new_duty():
    state = {"miss": {"l1": 2, "vote": 1}, "turn": 11, "urgent_turn": 0}
    # Step 2 closes L1 explicitly while a FIFO backlog still exists in summary_due
    resp_l1 = {
        "saved": True,
        "verdict": "pass",
        "seal": "🔐 SKV | #11 · abcd",
        "_summary_posted": True,
        "summary_due": {
            "l1": "write L1",
            "l1_pending": 15,
            "l1_source_event_ids": "e1,e2,e3,e4,e5,e6,e7,e8,e9,e10",
        },
    }
    tok = DN.set_request(l1_summary="Stage 1: completed all ten turns cleanly and verified tests.")
    try:
        out = DN.apply(resp_l1, {"state": state, "message": "m11", "second_turn": True})
    finally:
        DN.reset_request(tok)
    assert out["duty_result"]["status"] == "ACCEPTED"
    assert out["duty_result"]["id"] == "l1"
    assert state["miss"].get("l1", 0) == 0
    assert state["turn"] == 11
    assert "duty_now" not in out
    assert "[L1 ✗]" not in out["seal"]

    # Step 2 closes vote explicitly
    resp_vote = {
        "saved": True,
        "verdict": "pass",
        "seal": "🔐 SKV | #12 · ef01",
        "duties": ["• RATE: cube_xyz"],
    }
    tok2 = DN.set_request(duty_ack="vote", duty_reason="cube was not applicable here")
    try:
        out2 = DN.apply(resp_vote, {"state": state, "message": "m12", "second_turn": True})
    finally:
        DN.reset_request(tok2)
    assert out2["duty_result"]["status"] == "ACCEPTED"
    assert state["miss"].get("vote", 0) == 0
    assert state["turn"] == 11
    assert "duty_now" not in out2


def test_step2_un_nudges_rate_hint_so_vote_arrives_on_next_step1(tmp_path):
    shared_db = str(tmp_path / "shared.db")
    c = sqlite3.connect(shared_db)
    c.execute(
        "CREATE TABLE cubes_new ("
        "cube_id TEXT PRIMARY KEY, user_id TEXT, topic TEXT, essence TEXT, "
        "status TEXT DEFAULT 'active', created_at TEXT)"
    )
    CV2.ensure(c)
    c.execute(
        "INSERT INTO cubes_new(cube_id, user_id, kind, topic, essence, status, created_at) "
        "VALUES ('cube_abc', 'other', 'rule', 'deploy', 'test essence', 'active', datetime('now'))"
    )
    st0 = CV2._state(c, "u_vote")
    st0["rate_pending"] = ["cube_abc"]
    CV2._save_state(c, "u_vote", st0)
    # Simulate Step 2 /remember marking cube_abc as rate_nudged
    hints = CV2.duty_hints(c, "u_vote")
    rate_just = list(CV2.take_rate_just())
    c.commit()
    assert "cube_abc" in rate_just
    assert "cube_abc" in (CV2._state(c, "u_vote").get("rate_nudged") or [])
    c.close()

    state = {"miss": {}, "turn": 1, "urgent_turn": 0}
    step2 = DN.apply(
        {
            "saved": True,
            "verdict": "pass",
            "seal": "#1",
            "duties": list(hints),
            "rate_nudged_now": rate_just,
        },
        {"state": state, "user": "u_vote", "shared_db": shared_db, "second_turn": True},
    )
    assert "duty_now" not in step2

    # Verify rate_nudged was rolled back so the next Step 1 can emit it!
    c = sqlite3.connect(shared_db)
    nudged = list(CV2._state(c, "u_vote").get("rate_nudged") or [])
    c.close()
    assert "cube_abc" not in nudged

    # Next Step 1 hydrates context_duties and receives vote duty_now
    cd = DN.context_duties("u_vote", shared_db=shared_db, events_db=str(tmp_path / "none.db"))
    step1_next = DN.apply(
        {"mode": "context", "facts": [], **cd},
        {"state": state, "user": "u_vote", "shared_db": shared_db, "second_turn": False},
    )
    assert step1_next.get("duty_now", {}).get("kind") == "vote"


def test_step2_retry_after_revise_and_long_gap_2h_still_counts_zero(tmp_path, monkeypatch):
    user = "u_revise"
    h = _make_rest_harness(tmp_path, monkeypatch, user=user)
    t0 = 1_700_000_000.0

    with patch.object(RT.time, "time", return_value=t0):
        r1 = RT._turn_main_impl("sk_test", "deploy fix", session_id="s1", msg_ref="m_long")
        assert r1["mode"] == "context"
    assert _pack_turn_count(h["pack_db"], user, "s1") == 1
    assert _duty_turn_count(h["compact_db"], user, "s1") == 1

    # 1h later: Step 2 fails with verdict="revise" (bad [ev:fake])
    with patch.object(RT.time, "time", return_value=t0 + 3600):
        r2_bad = RT._turn_main_impl("sk_test", "deploy fix", draft="see [ev:fake_999]", session_id="s1", msg_ref="m_long")
        assert r2_bad["verdict"] == "revise"
        assert r2_bad["seal"] is None
    assert _pack_turn_count(h["pack_db"], user, "s1") == 1
    assert _duty_turn_count(h["compact_db"], user, "s1") == 1

    # 2h after Step 1: Step 2 retry passes, still counts 0 (total=1), seal=#001
    with patch.object(RT.time, "time", return_value=t0 + 7200):
        r2_ok = RT._turn_main_impl("sk_test", "deploy fix", draft="clean answer", session_id="s1", msg_ref="m_long")
        assert r2_ok["verdict"] == "pass"
        assert "#001" in (r2_ok.get("seal") or "")
        assert "duty_now" not in r2_ok
    assert _pack_turn_count(h["pack_db"], user, "s1") == 1
    assert _duty_turn_count(h["compact_db"], user, "s1") == 1


def test_gemini_two_draft_calls_msg_ref_end_counts_once(tmp_path, monkeypatch):
    user = "u_gem"
    h = _make_rest_harness(tmp_path, monkeypatch, user=user)

    c1 = RT._turn_main_impl("sk_test", "refactor module", draft="plan: edit core.py", session_id="s1", msg_ref="g1")
    assert c1["verdict"] == "pass"
    assert _pack_turn_count(h["pack_db"], user, "s1") == 1
    assert _duty_turn_count(h["compact_db"], user, "s1") == 1

    c2 = RT._turn_main_impl("sk_test", "refactor module", draft="done: edited core.py", recap="edited core.py", session_id="s1", msg_ref="g1-end")
    assert c2["verdict"] == "pass"
    assert "duty_now" not in c2
    assert "board_hint" not in c2
    assert _pack_turn_count(h["pack_db"], user, "s1") == 1
    assert _duty_turn_count(h["compact_db"], user, "s1") == 1


def test_single_call_recap_and_single_call_draft_still_count_and_trigger_l1(tmp_path, monkeypatch):
    user = "u_single"
    events_db = str(tmp_path / "events_single.db")
    _init_events_db(events_db, n_events=0, user=user)
    h = _make_rest_harness(tmp_path, monkeypatch, user=user, events_db=events_db)

    # 10 single-call drafts without Step 1 -> each counts +1 (no two_step_session heuristic);
    # turns 9..11 are heavy cadence slots (cycle_turn 8..10), so turn 12 (cycle_turn=1) triggers L1!
    for i in range(1, 12):
        r = RT._turn_main_impl("sk_test", f"single msg {i}", draft=f"single ans {i}", session_id="s_draft", msg_ref=f"sd{i}")
        assert r["verdict"] == "pass"
    assert _pack_turn_count(h["pack_db"], user, "s_draft") == 11
    assert _duty_turn_count(h["compact_db"], user, "s_draft") == 11
    r12 = RT._turn_main_impl("sk_test", "single msg 12", draft="single ans 12", session_id="s_draft", msg_ref="sd12")
    assert r12["verdict"] == "pass"
    assert _pack_turn_count(h["pack_db"], user, "s_draft") == 12
    assert _duty_turn_count(h["compact_db"], user, "s_draft") == 12
    assert r12.get("duty_now", {}).get("id") == "l1"

    # Single-call recap (mode="context" without draft) counts +1 per call
    for i in range(1, 4):
        r = RT._turn_main_impl(
            "sk_test",
            f"recap msg {i}",
            recap=[{"ref": f"rc{i}", "user": f"prev {i}", "answer": f"prev ans {i}"}],
            session_id="s_recap",
            msg_ref=f"r{i}",
        )
        assert r["mode"] == "context"
    assert _pack_turn_count(h["pack_db"], user, "s_recap") == 3
    assert _duty_turn_count(h["compact_db"], user, "s_recap") == 3


def test_identical_short_message_da_different_msg_ref_counts_as_two(tmp_path, monkeypatch):
    user = "u_da_ref"
    h = _make_rest_harness(tmp_path, monkeypatch, user=user)

    # Turn 1: "да" with msg_ref="t1"
    r1_1 = RT._turn_main_impl("sk_test", "да", session_id="s1", msg_ref="t1")
    assert r1_1["mode"] == "context"
    r1_2 = RT._turn_main_impl("sk_test", "да", draft="ok 1", session_id="s1", msg_ref="t1")
    assert r1_2["verdict"] == "pass"

    # Turn 2: identical "да" with DIFFERENT msg_ref="t2" -> MUST be a new turn!
    r2_1 = RT._turn_main_impl("sk_test", "да", session_id="s1", msg_ref="t2")
    assert r2_1["mode"] == "context"
    r2_2 = RT._turn_main_impl("sk_test", "да", draft="ok 2", session_id="s1", msg_ref="t2")
    assert r2_2["verdict"] == "pass"

    assert _pack_turn_count(h["pack_db"], user, "s1") == 2
    assert _duty_turn_count(h["compact_db"], user, "s1") == 2
    assert r1_2["seal"] != r2_2["seal"]


def test_identical_short_message_da_no_msg_ref_after_sealed_save_counts_as_two(tmp_path, monkeypatch):
    user = "u_da_noref"
    h = _make_rest_harness(tmp_path, monkeypatch, user=user)

    # 2-step Turn 1 with "да" and NO msg_ref
    RT._turn_main_impl("sk_test", "да", session_id="s1")
    r1_2 = RT._turn_main_impl("sk_test", "да", draft="done 1", session_id="s1")
    assert r1_2["verdict"] == "pass"

    # 2-step Turn 2 with identical "да" and NO msg_ref after sealed save -> counts as 2!
    RT._turn_main_impl("sk_test", "да", session_id="s1")
    r2_2 = RT._turn_main_impl("sk_test", "да", draft="done 2", session_id="s1")
    assert r2_2["verdict"] == "pass"

    assert _pack_turn_count(h["pack_db"], user, "s1") == 2
    assert _duty_turn_count(h["compact_db"], user, "s1") == 2

    # Also verify single-call drafts with identical "да" and NO msg_ref count as 2
    RT._turn_main_impl("sk_test", "да", draft="single 1", session_id="s2")
    RT._turn_main_impl("sk_test", "да", draft="single 2", session_id="s2")
    assert _pack_turn_count(h["pack_db"], user, "s2") == 2
    assert _duty_turn_count(h["compact_db"], user, "s2") == 2


def test_duplicate_step1_before_seal_counts_once_and_after_seal_is_new_turn(tmp_path, monkeypatch):
    user = "u_dup"
    h = _make_rest_harness(tmp_path, monkeypatch, user=user)

    RT._turn_main_impl("sk_test", "да", session_id="s1")
    RT._turn_main_impl("sk_test", "да", search_as="clarified query", session_id="s1")
    assert _pack_turn_count(h["pack_db"], user, "s1") == 1
    assert _duty_turn_count(h["compact_db"], user, "s1") == 1

    RT._turn_main_impl("sk_test", "да", draft="final answer", session_id="s1")
    assert _pack_turn_count(h["pack_db"], user, "s1") == 1

    # After sealed save, another Step 1 with "да" is a new turn (count becomes 2)
    RT._turn_main_impl("sk_test", "да", session_id="s1")
    assert _pack_turn_count(h["pack_db"], user, "s1") == 2
    assert _duty_turn_count(h["compact_db"], user, "s1") == 2


def test_context_duties_endpoint_enforces_rest_key_isolation(monkeypatch):
    # Verify route definition never accepts user_id query param and resolves uid strictly via _key_line(request, "").
    src = open(os.path.join(os.path.dirname(__file__), "..", "src", "app", "routers", "v7_memory.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    fn = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "turn_context_duties"
    )
    arg_names = [a.arg for a in fn.args.args]
    assert "user_id" not in arg_names
    body_src = ast.get_source_segment(src, fn) or ""
    assert '_key_line(request, "")' in body_src
    assert "HTTPException(401" in body_src

    try:
        from fastapi import HTTPException
        from app.routers import v7_memory as V7M
    except ImportError:
        return

    req_unauth = SimpleNamespace(headers={}, state=SimpleNamespace(user_id=""))
    monkeypatch.setattr(V7M, "_key_line", lambda req, uid="": ("", ""))
    with pytest.raises(HTTPException) as exc:
        V7M.turn_context_duties(req_unauth, session_id="s1")
    assert exc.value.status_code == 401

    captured = {}
    monkeypatch.setattr(V7M, "_key_line", lambda req, uid="": ("owner_alice", "line_work"))
    monkeypatch.setattr(V7M, "_room_actor", lambda req, uid, tok, sid: ("actor_a", "agent", "", "k1"))
    monkeypatch.setattr(
        DN,
        "context_duties",
        lambda uid, **kw: (captured.update(uid=uid, **kw) or {"summary_due": {"l1_pending": 10}}),
    )
    req_auth = SimpleNamespace(headers={"authorization": "Bearer sk_alice"}, state=SimpleNamespace(user_id="owner_alice"))
    res = V7M.turn_context_duties(req_auth, session_id="s1", agent_token="tok_a")
    assert res == {"summary_due": {"l1_pending": 10}}
    assert captured["uid"] == "owner_alice"
    assert captured["chain_id"] == "line_work"
    assert captured["actor_id"] == "actor_a"
