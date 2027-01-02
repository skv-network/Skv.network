"""Seal flags, step-1 nonce, used_ids, and the three-skip withhold (addendum 0058)."""
import json
import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for _p in (os.path.join(_ROOT, "src"), os.path.join(_ROOT, "mcp")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.turn_layer import (
    EMPTY_USED_AFTER,
    bind_echo,
    issued_csv,
    judge_seal,
    mark_skipped_step1,
    new_turn_nonce,
    nonce_matches,
    paint_seal,
    reset_echo,
    reset_empty_used,
    reset_step1_skip_streak,
)
import tools_turn as tt


class SealFlagTests(unittest.TestCase):
    def setUp(self):
        reset_empty_used("unit", "flags")
        reset_step1_skip_streak("unit", "flags")

    def test_read_verify_correct_and_half_nonce(self):
        tok = bind_echo(ctx_tag="abcd")
        try:
            missed = judge_seal(step1=False, actor="unit", session="flags", search_as="-")
        finally:
            reset_echo(tok)
        self.assertEqual(missed["steps"], "✗")
        self.assertEqual(missed["saved"], "✗")
        self.assertEqual(missed["flags"], [])
        line = paint_seal(4, "ab12", missed, half=True)
        self.assertIn("·!!!!", line)
        self.assertIn("[2 STEPS ✗]", line)
        self.assertIn("[SAVED ✗]", line)
        self.assertNotIn("OUTPUT", line)
        self.assertNotIn("[IDS", line)
        self.assertFalse(nonce_matches(new_turn_nonce(), ""))
        nonce = "a1b2c3d4"
        self.assertTrue(nonce_matches(nonce, nonce))
        self.assertFalse(nonce_matches(nonce, "ffffffff"))

    def test_used_ids_must_be_a_subset_and_empty_streak_marks_the_seal(self):
        """Legacy test name preserved; verifies the corrected [IDS ✗] rule."""
        self.assertEqual(issued_csv([{"ev": "remember_9"}]), "remember_9")
        # Short ctx id (m2) passed -> no [IDS ✗] even when issued holds event ids
        for val in ("m2", "+m1,-m2", "", "-", "[]", []):
            tok = bind_echo(used_ids=val)
            try:
                ok = judge_seal(
                    step1=True, actor="unit", session="flags", issued="remember_9", search_as="port check",
                )
            finally:
                reset_echo(tok)
            self.assertNotIn("[IDS ✗]", ok["flags"], f"used_ids={val!r} should not trigger [IDS ✗]")
        # Omitted (None) with memory hits -> [IDS ✗]
        tok = bind_echo()
        try:
            missing = judge_seal(
                step1=True, actor="unit", session="flags", issued="remember_9", search_as="port check",
            )
        finally:
            reset_echo(tok)
        self.assertIn("[IDS ✗]", missing["flags"])
        # Omitted (None) without memory hits -> no [IDS ✗]
        tok = bind_echo()
        try:
            no_hits = judge_seal(
                step1=True, actor="unit", session="flags", issued="", search_as="port check",
            )
        finally:
            reset_echo(tok)
        self.assertNotIn("[IDS ✗]", no_hits["flags"])
        tok = bind_echo(l1_summary="window closed", l2_summary="map closed")
        try:
            wrote = judge_seal(
                step1=True, actor="unit", session="flags", user_message="seal spec",
                l1_pending=20, l2_pending=10, search_as="-",
            )
        finally:
            reset_echo(tok)
        self.assertIn("[L1+LETTER ✓]", wrote["flags"])
        self.assertIn("[L2 ✓]", wrote["flags"])
        self.assertEqual(wrote["saved"], "✓")
        tok = bind_echo()
        try:
            # Single linear seal-flag rule: raw pending counters alone (l1_pending/l2_pending >= 10)
            # must NEVER set [L1+LETTER ✗] or [L2 ✗]; only an issued & overdue duty (l1_overdue/l2_overdue) does.
            counter_only = judge_seal(
                step1=True, actor="unit", session="flags", user_message="seal spec",
                l1_pending=20, l2_pending=10, search_as="-",
            )
            late = judge_seal(
                step1=True, actor="unit", session="flags", user_message="seal spec",
                l1_overdue=True, l2_overdue=True, search_as="-",
            )
            quiet_due = judge_seal(
                step1=True, actor="unit", session="flags", user_message="seal spec",
                l1_pending=0, l2_pending=0, search_as="-",
            )
        finally:
            reset_echo(tok)
        self.assertNotIn("[L1+LETTER ✗]", counter_only["flags"])
        self.assertNotIn("[L2 ✗]", counter_only["flags"])
        self.assertIn("[L1+LETTER ✗]", late["flags"])
        self.assertIn("[L2 ✗]", late["flags"])
        self.assertNotIn("[L1+LETTER", " ".join(quiet_due["flags"]))
        self.assertNotIn("[L2", " ".join(quiet_due["flags"]))

    def test_third_skip_withholds_the_seal(self):
        for _ in range(2):
            row = {"saved": True, "seal": "🔐 SKV | #1·abcd | [READ ✗]"}
            mark_skipped_step1(row, had_first=False, has_draft=True, agent="unit", session="flags")
            self.assertTrue(row["seal"])
            self.assertNotIn("seal_withheld", row)
        third = {"saved": True, "seal": "🔐 SKV | #3·!!!! | [READ ✗]"}
        mark_skipped_step1(third, had_first=False, has_draft=True, agent="unit", session="flags")
        self.assertIsNone(third["seal"])
        self.assertTrue(third["seal_withheld"])
        self.assertEqual(third["step1_recovery"], "light")

    def test_step2_echoes_the_nonce_or_gets_a_half_seal(self):
        import mcp_skv as m

        def fake_req(method, path, body=None, params=None, base=None):
            if path == "/remember":
                return {"ok": True, "event_id": "u::remember_1", "saved": ["u::remember_1"], "updated": False}
            if path == "/agent/seal_next":
                return {"n": 8}
            return {"ok": True, "installed": True, "installed_by": "u_nonce"}

        hits = [{"event_id": "u::remember_9", "summary": "nginx listens on 8000", "time": "t"}]
        sess = "nonce-" + new_turn_nonce()
        with mock.patch.object(m, "_active_key", return_value="sk_nonce"), \
             mock.patch.object(m, "_req", side_effect=fake_req), \
             mock.patch.object(tt, "_req", side_effect=fake_req), \
             mock.patch.object(tt, "_turn_hits", return_value=("nginx port", hits)), \
             mock.patch.object(tt, "_board_gate", return_value=None), \
             mock.patch.object(tt, "_board_paint", side_effect=lambda payload, *a, **kw: payload), \
             mock.patch.object(tt, "_topics_chat", return_value=False), \
             mock.patch.object(tt, "_t84_pack", side_effect=lambda res, *a, **kw: res), \
             mock.patch.object(m, "_TRACK", {"sk_nonce": {"hits": [], "t": 0, "last_user": "", "last_eid": "", "seal": None, "saved_t": 0}}):
            raw = tt.turn(
                user_message="Which port does nginx use?",
                msg_ref="t-nonce-1",
                agent_token="tok-nonce",
                session_id=sess,
                search_as="nginx port",
            )
            ctx = json.loads(raw) if isinstance(raw, str) else raw
            self.assertEqual(ctx.get("mode"), "context")
            self.assertTrue(ctx.get("turn_nonce"))
            self.assertIn("·!!!!", ctx.get("next_seal") or "")
            good = tt.turn(
                user_message="Which port does nginx use?",
                draft="nginx listens on 8000.",
                msg_ref="t-nonce-1",
                agent_token="tok-nonce",
                session_id=sess,
                search_as="nginx port",
                turn_nonce=ctx["turn_nonce"],
                used_ids="remember_9",
            )
            saved = json.loads(good) if isinstance(good, str) else good
            self.assertTrue(saved.get("seal"))
            self.assertIn("[2 STEPS ✓]", saved["seal"])
            self.assertIn("[SAVED ✓]", saved["seal"])
            self.assertNotIn("·!!!!", saved["seal"])
            self.assertNotIn("[IDS", saved["seal"])
            bad = tt.turn(
                user_message="Which port does nginx use now?",
                draft="Still 8000, nonce dropped by the wrapper.",
                msg_ref="t-nonce-2",
                agent_token="tok-nonce",
                session_id=sess,
                search_as="nginx port",
            )
            missed = json.loads(bad) if isinstance(bad, str) else bad
            self.assertIn("[2 STEPS ✗]", missed.get("seal") or "")
            self.assertIn("·!!!!", missed.get("seal") or "")


if __name__ == "__main__":
    unittest.main()
