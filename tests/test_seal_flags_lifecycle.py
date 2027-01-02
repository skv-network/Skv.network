"""Tests for the single linear SKV seal-flag lifecycle and L1/L2 material + letter delivery.

Owner rule (Deniz, 02.01):
  Server issues duty (with required material) -> agent closes it or it becomes overdue
  -> only then does the ✗ badge appear. Turn counters decide WHEN to issue; they never
  set a cross by themselves.
"""
from __future__ import annotations

import copy
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (os.path.join(ROOT, "src"), os.path.join(ROOT, "mcp")):
    if p not in sys.path:
        sys.path.insert(0, p)

from app import duty_now as DN
from app import l1_letter as LL
from app import profile as PF
from app import shelves
from app.turn_layer import bind_echo, judge_seal, reset_echo


BASE_SEAL = "🔐 SKV | #100·abcd | [2 STEPS ✓] [SAVED ✓]"


def _l1_due(ids=None, pending=15, backlog=False, with_turns=True, prev_letter=None):
    ids = ids or [f"remember_{i}" for i in range(1, 13)]
    pkg = {
        "mandatory": True,
        "count": len(ids),
        "pending_total": pending,
        "backlog": backlog,
        "source_event_ids": ids,
        "instruction": "Write L1 summary for these turns.",
        "turns": [{"id": eid, "q": f"q {eid}", "a": f"a {eid}"} for eid in ids] if with_turns else [],
    }
    if prev_letter:
        pkg["prev_letter"] = prev_letter
    return {
        "l1": "L1 due",
        "l1_pending": pending,
        "l1_source_event_ids": ",".join(ids),
        "l1_package": pkg,
    }


def _l2_due(pending=10, with_rows=True, prev_letter=None):
    rows = [{"id": f"l1:{i}", "text": f"L1 stage summary block {i}"} for i in range(1, 6)] if with_rows else []
    pkg = {
        "mandatory": True,
        "count": len(rows),
        "pending_total": pending,
        "l1_summaries": rows,
        "source_l1_ids": [r["id"] for r in rows],
        "instruction": "Write L2 summary for these L1 blocks.",
    }
    if prev_letter:
        pkg["prev_letter"] = prev_letter
    return {
        "l2": "L2 due",
        "l2_pending": pending,
        "l2_source_l1_ids": ",".join(r["id"] for r in rows),
        "l2_package": pkg,
    }


class TestSealFlagsLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="skv_seal_flags_")
        self._orig_shelves = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp
        shelves._ready.clear()

    def tearDown(self):
        LL.drop_pending_ping()
        shelves.BASE_DIR = self._orig_shelves
        shelves._ready.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_counter_alone_never_sets_l1_or_l2_cross(self):
        tok = bind_echo()
        try:
            # High pending counters alone without issued+overdue must NOT set ✗
            res = judge_seal(
                step1=True, actor="a", session="s", user_message="hello",
                l1_pending=25, l2_pending=12,
            )
            self.assertNotIn("[L1+LETTER ✗]", res["flags"])
            self.assertNotIn("[L2 ✗]", res["flags"])

            # Overdue flags (from duty lifecycle) DO set ✗
            ov = judge_seal(
                step1=True, actor="a", session="s", user_message="hello",
                l1_overdue=True, l2_overdue=True,
            )
            self.assertIn("[L1+LETTER ✗]", ov["flags"])
            self.assertIn("[L2 ✗]", ov["flags"])
        finally:
            reset_echo(tok)

        # Writing L1/L2 on this turn sets ✓ and never ✗ even if overdue was True
        tok = bind_echo(l1_summary="Stage summary text", l2_summary="L2 map text")
        try:
            done = judge_seal(
                step1=True, actor="a", session="s", user_message="hello",
                l1_overdue=True, l2_overdue=True,
            )
            self.assertIn("[L1+LETTER ✓]", done["flags"])
            self.assertIn("[L2 ✓]", done["flags"])
            self.assertNotIn("[L1+LETTER ✗]", done["flags"])
            self.assertNotIn("[L2 ✗]", done["flags"])
        finally:
            reset_echo(tok)

    def test_l1_without_material_or_stripped_by_recovery_never_counts_as_issued(self):
        db = os.path.join(self.tmp, "dn.db")
        # 1) Empty turns -> not counted as issued, no [L1+LETTER ✗] even after 3 turns
        for i in range(3):
            resp = {
                "mode": "context",
                "seal": BASE_SEAL,
                "summary_due": _l1_due(pending=18, with_turns=False),
                "duties": [],
            }
            out = DN.apply(resp, {"state_db": db, "user": "u1", "session": "s_nomat", "message": f"m{i}"})
            self.assertNotIn("[L1+LETTER ✗]", out["seal"])
            self.assertNotIn("[L1 ✗]", out["seal"])
        flags = DN.seal_overdue_flags(db, "u1", "s_nomat")
        self.assertFalse(flags["l1"])

        # 2) Recovery wins keep_one_heavy and strips l1_material -> duty_now dropped, miss not bumped, not issued
        for i in range(3):
            resp = {
                "mode": "context",
                "seal": BASE_SEAL,
                "recovery": "light",
                "summary_due": _l1_due(pending=18, with_turns=True),
                "duties": [],
                "guidance": {"mandatory": ["[L1 ✗] L1 summary overdue (3 turns): l1_summary=x"], "optional": []},
            }
            out = DN.apply(resp, {"state_db": db, "user": "u1", "session": "s_recov", "message": f"m{i}"})
            self.assertNotIn("l1_material", out)
            self.assertNotIn("duty_now", out)
            self.assertNotIn("[L1+LETTER ✗]", out["seal"])
            self.assertNotIn("[L1 ✗]", out["seal"])
        flags2 = DN.seal_overdue_flags(db, "u1", "s_recov")
        self.assertFalse(flags2["l1"])

    def test_l1_full_linear_lifecycle_and_step2_delivery(self):
        db = os.path.join(self.tmp, "dn_l1.db")
        prev_let = {"from_l1": "l1:42", "points": [{"text": "check seal flags", "status": "open", "carry": 0}]}

        # Turn 1 Step 1: L1 issued with material + prev_letter -> count=1, NOT overdue yet
        r1_s1 = DN.apply(
            {"mode": "context", "seal": BASE_SEAL, "summary_due": _l1_due(pending=15, prev_letter=prev_let), "duties": []},
            {"state_db": db, "user": "u1", "session": "s1", "message": "t1"},
        )
        self.assertEqual(r1_s1["duty_now"]["kind"], "l1")
        self.assertIn("l1_material", r1_s1)
        self.assertEqual(r1_s1["l1_material"]["letter"], prev_let)
        self.assertEqual(r1_s1["letter_from_past"], prev_let)
        self.assertNotIn("[L1+LETTER ✗]", r1_s1["seal"])
        self.assertFalse(DN.seal_overdue_flags(db, "u1", "s1")["l1"])

        # Turn 1 Step 2: l1_material and letter_from_past survive to Step 2; still clean seal
        r1_s2 = DN.apply(
            {"verdict": "pass", "saved": True, "seal": BASE_SEAL, "summary_due": _l1_due(pending=15, prev_letter=prev_let), "duties": []},
            {"state_db": db, "user": "u1", "session": "s1", "message": "t1", "second_turn": True},
        )
        self.assertIn("l1_material", r1_s2)
        self.assertEqual(r1_s2["l1_material"]["letter"], prev_let)
        self.assertEqual(r1_s2["letter_from_past"], prev_let)
        self.assertNotIn("[L1+LETTER ✗]", r1_s2["seal"])

        # Turn 2 Step 1: L1 still open, re-issued with material -> count=2 -> OVERDUE
        r2_s1 = DN.apply(
            {"mode": "context", "seal": BASE_SEAL, "summary_due": _l1_due(pending=16, prev_letter=prev_let), "duties": []},
            {"state_db": db, "user": "u1", "session": "s1", "message": "t2"},
        )
        self.assertIn("[L1+LETTER ✗]", r2_s1["seal"])
        self.assertTrue(DN.seal_overdue_flags(db, "u1", "s1")["l1"])

        # Turn 2 Step 2: agent does not close L1 -> [L1+LETTER ✗] appears on Step 2 seal
        r2_s2 = DN.apply(
            {"verdict": "pass", "saved": True, "seal": BASE_SEAL + " [L1+LETTER ✗]", "summary_due": _l1_due(pending=16, prev_letter=prev_let), "duties": []},
            {"state_db": db, "user": "u1", "session": "s1", "message": "t2", "second_turn": True},
        )
        self.assertIn("[L1+LETTER ✗]", r2_s2["seal"])

        # Turn 3 Step 2: agent closes L1 -> issued cleared, [L1+LETTER ✓] kept, NO ✗
        tok = DN.set_request(l1_summary="Stage 1: implemented seal flags and verified all unit tests cleanly.")
        try:
            r3_s2 = DN.apply(
                {
                    "verdict": "pass",
                    "saved": True,
                    "_summary_posted": True,
                    "seal": BASE_SEAL + " [L1+LETTER ✓]",
                    "summary_due": _l1_due(pending=12),
                    "duties": [],
                },
                {"state_db": db, "user": "u1", "session": "s1", "message": "t3", "second_turn": True},
            )
        finally:
            DN.reset_request(tok)
        self.assertIn("[L1+LETTER ✓]", r3_s2["seal"])
        self.assertNotIn("[L1+LETTER ✗]", r3_s2["seal"])
        self.assertFalse(DN.seal_overdue_flags(db, "u1", "s1")["l1"])

        # Turn 4: right after close, even if pending >= 10, NO [L1+LETTER ✗]
        r4_s2 = DN.apply(
            {"verdict": "pass", "saved": True, "seal": BASE_SEAL, "summary_due": _l1_due(pending=12), "duties": []},
            {"state_db": db, "user": "u1", "session": "s1", "message": "t4", "second_turn": True},
        )
        self.assertNotIn("[L1+LETTER ✗]", r4_s2["seal"])

    def test_l2_linear_lifecycle_and_delivery(self):
        db = os.path.join(self.tmp, "dn_l2.db")
        prev_let = {"from_l1": "l1:99", "points": [{"text": "finish L2 map", "status": "open", "carry": 0}]}

        # 1st issuance with material -> clean seal, l2_material + letter delivered
        r1 = DN.apply(
            {"mode": "context", "seal": BASE_SEAL, "summary_due": _l2_due(pending=10, prev_letter=prev_let), "duties": []},
            {"state_db": db, "user": "u2", "session": "s2", "message": "t1"},
        )
        self.assertEqual(r1["duty_now"]["kind"], "l2")
        self.assertIn("l2_material", r1)
        self.assertEqual(r1["l2_material"]["letter"], prev_let)
        self.assertEqual(r1["letter_from_past"], prev_let)
        self.assertNotIn("[L2 ✗]", r1["seal"])
        self.assertFalse(DN.seal_overdue_flags(db, "u2", "s2")["l2"])

        # 2nd issuance with material -> overdue -> [L2 ✗]
        r2 = DN.apply(
            {"mode": "context", "seal": BASE_SEAL, "summary_due": _l2_due(pending=10, prev_letter=prev_let), "duties": []},
            {"state_db": db, "user": "u2", "session": "s2", "message": "t2"},
        )
        self.assertIn("[L2 ✗]", r2["seal"])
        self.assertTrue(DN.seal_overdue_flags(db, "u2", "s2")["l2"])

        # Close L2 -> [L2 ✗] cleared immediately
        tok = DN.set_request(l2_summary="L2 architecture map covering all ten L1 stage summaries in full.")
        try:
            r3 = DN.apply(
                {"verdict": "pass", "saved": True, "_summary_posted": True, "seal": BASE_SEAL + " [L2 ✓]", "summary_due": _l2_due(pending=10), "duties": []},
                {"state_db": db, "user": "u2", "session": "s2", "message": "t3", "second_turn": True},
            )
        finally:
            DN.reset_request(tok)
        self.assertIn("[L2 ✓]", r3["seal"])
        self.assertNotIn("[L2 ✗]", r3["seal"])
        self.assertFalse(DN.seal_overdue_flags(db, "u2", "s2")["l2"])

    def test_context_duties_resolves_agent_token_to_deliver_prev_letter(self):
        from app.room.identity import token_hash

        uid = "u_ctx_letter"
        raw_token = "skv_agt_test_secret_token_999"
        db_path = os.path.join(self.tmp, "events.db")
        c = sqlite3.connect(db_path)
        try:
            c.execute("CREATE TABLE agents (name TEXT, token_hash TEXT, key_id TEXT)")
            c.execute("INSERT INTO agents VALUES (?, ?, ?)", ("claude", token_hash(raw_token), "k1"))
            c.execute(
                "CREATE TABLE event_metadata ("
                "event_id TEXT, timestamp TEXT, raw_text TEXT, essence TEXT, topic TEXT, kind TEXT, chain_id TEXT)"
            )
            for i in range(1, 13):
                c.execute(
                    "INSERT INTO event_metadata VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (f"remember_{i}", f"2027-01-02 10:{i:02d}:00", f"Q: turn {i}\nA: answer {i}", "", "work", "dialogue", ""),
                )
            c.commit()
        finally:
            c.close()

        # Save a letter under the canonical actor name "claude"
        LL.save(uid, actor="claude", chain="", l1_sid="l1:1", letter=["remember to check prev_letter"], turn_no=5)

        # Call context_duties with the RAW agent_token (as rest_turn does)
        cd = DN.context_duties(uid, chain_id="", actor_id=raw_token, events_db=db_path, shared_db=os.path.join(self.tmp, "missing_shared.db"))
        pkg = (cd.get("summary_due") or {}).get("l1_package") or {}
        self.assertTrue(pkg.get("turns"), "expected L1 turns in summary_due.l1_package")
        self.assertIsInstance(pkg.get("prev_letter"), dict)
        self.assertEqual(pkg["prev_letter"]["points"][0]["text"], "remember to check prev_letter")

    def test_profile_flag_requires_duty_issued_before_overdue(self):
        uid = "u_prof_flag"
        p_db = os.path.join(self.tmp, "prof.db")
        c = sqlite3.connect(p_db)
        try:
            PF.ensure(c)
            PF._st_set(c, "turn_n", 10)
            c.execute(
                "INSERT INTO profile_duties (id, kind, event_id, signal, ref_ids, opened_turn, status, chain_id, issued_turn) "
                "VALUES ('pd_1', 'profile_candidate', 'ev_1', 'always', NULL, 1, 'open', '', 0)"
            )
            c.commit()
            # Never issued -> NO [PROFILE ✗] even though turn_n - opened_turn == 10 > 2
            self.assertEqual(PF._due_mark(c, []), "")

            # Mark issued on turn 10 -> turn 11 (cur=11, 11-10=1 <= 2) still NO [PROFILE ✗]
            c.execute("UPDATE profile_duties SET issued_turn=10 WHERE id='pd_1'")
            c.commit()
            self.assertEqual(PF._due_mark(c, []), "")

            # Advance to turn 12 (cur=13, 13-10=3 > 2) -> [PROFILE ✗] appears
            PF._st_set(c, "turn_n", 12)
            c.commit()
            self.assertEqual(PF._due_mark(c, []), "[PROFILE ✗]")

            # Dismissed on this turn -> cleared
            self.assertEqual(PF._due_mark(c, [{"op": "dismiss", "duty_id": "pd_1"}]), "")
        finally:
            c.close()

    def test_other_debt_flags_follow_same_issued_then_overdue_rule(self):
        db = os.path.join(self.tmp, "dn_other.db")
        cases = [
            ("housekeeping", "[CLEAN ✗]", {"id": "housekeeping", "kind": "housekeeping", "do": "clean board"}, "cleanup_ok"),
            ("vote", "[VOTE ✗]", {"id": "vote", "kind": "vote", "cube_id": "cube_12345678", "do": "vote cube"}, "vote_nothing"),
            ("cube", "[CUBE ✗]", {"id": "cube_harvest", "kind": "cube", "do": "publish a cube"}, "cube_nothing"),
            ("unsealed", "[GAP ✗]", {"id": "unsealed_gap", "kind": "unsealed_gap", "n": 1, "do": "send recap"}, "unsealed_gap_nothing"),
        ]
        for kind, badge, duty_item, close_duty in cases:
            sess = f"s_{kind}"
            # Unissued: even if badge was pre-stamped, reconcile strips it
            unissued = DN.apply(
                {"mode": "context", "seal": BASE_SEAL + " " + badge, "duties": []},
                {"state_db": db, "user": "u_other", "session": sess, "message": "m0"},
            )
            self.assertNotIn(badge, unissued["seal"], f"{badge} must not appear when {kind} was never issued")

            # 1st issuance: duty shown, count=1 -> clean seal
            t1 = DN.apply(
                {"mode": "context", "seal": BASE_SEAL, "duties": [copy.deepcopy(duty_item)]},
                {"state_db": db, "user": "u_other", "session": sess, "message": "m1"},
            )
            self.assertNotIn(badge, t1["seal"], f"{badge} must not appear on 1st issuance of {kind}")

            # 2nd issuance: still open -> overdue -> badge appears
            t2 = DN.apply(
                {"mode": "context", "seal": BASE_SEAL, "duties": [copy.deepcopy(duty_item)]},
                {"state_db": db, "user": "u_other", "session": sess, "message": "m2"},
            )
            self.assertIn(badge, t2["seal"], f"{badge} must appear when {kind} is issued and overdue")

            # Close -> badge cleared immediately
            tok = DN.set_request(duty=close_duty, duty_reason="reviewed and closed cleanly")
            try:
                t3 = DN.apply(
                    {
                        "verdict": "pass",
                        "saved": True,
                        "seal": BASE_SEAL + " " + badge,
                        "duties": [],
                        "housekeeping_ack": (kind == "housekeeping"),
                    },
                    {"state_db": db, "user": "u_other", "session": sess, "message": "m3", "second_turn": True, "duty_reason": "reviewed and closed cleanly"},
                )
            finally:
                DN.reset_request(tok)
            self.assertNotIn(badge, t3["seal"], f"{badge} must clear right after closing {kind}")
            self.assertFalse(DN.seal_overdue_flags(db, "u_other", sess)[kind])


if __name__ == "__main__":
    unittest.main()
