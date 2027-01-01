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
        self.assertEqual(missed["step1"], "✗")
        self.assertEqual(missed["tag"], "✓")
        self.assertEqual(missed["ids"], "—")
        self.assertEqual(missed["l1"], "—")
        line = paint_seal(4, "ab12", missed, half=True)
        self.assertIn("·!!!!", line)
        self.assertIn("[STEP1 ✗]", line)
        self.assertIn("[L1 —]", line)
        self.assertNotIn("OUTPUT", line)
        self.assertFalse(nonce_matches(new_turn_nonce(), ""))
        nonce = "a1b2c3d4"
        self.assertTrue(nonce_matches(nonce, nonce))
        self.assertFalse(nonce_matches(nonce, "ffffffff"))

    def test_used_ids_must_be_a_subset_and_empty_streak_marks_the_seal(self):
        self.assertEqual(issued_csv([{"ev": "remember_9"}]), "remember_9")
        tok = bind_echo(used_ids="ev:other")
        try:
            bad = judge_seal(
                step1=True, actor="unit", session="flags", issued="remember_9", search_as="port check",
            )
        finally:
            reset_echo(tok)
        self.assertEqual(bad["ids"], "✗")
        for _ in range(EMPTY_USED_AFTER - 1):
            tok = bind_echo(used_ids="")
            try:
                quiet = judge_seal(
                    step1=True, actor="unit", session="flags", issued="remember_9", search_as="port check",
                )
            finally:
                reset_echo(tok)
            self.assertEqual(quiet["ids"], "✓")
        tok = bind_echo(used_ids="")
        try:
            marked = judge_seal(
                step1=True, actor="unit", session="flags", issued="remember_9", search_as="port check",
            )
        finally:
            reset_echo(tok)
        self.assertEqual(marked["ids"], "✗")
        self.assertGreaterEqual(marked["empty_streak"], EMPTY_USED_AFTER)
        tok = bind_echo(used_ids="")
        try:
            filler = judge_seal(
                step1=True, actor="unit", session="flags", issued="remember_9", search_as="-",
            )
        finally:
            reset_echo(tok)
        self.assertEqual(filler["ids"], "✓")
        tok = bind_echo(l1_summary="window closed")
        try:
            wrote = judge_seal(
                step1=True, actor="unit", session="flags", had_mandatory=True,
                l1_pending=20, search_as="-",
            )
        finally:
            reset_echo(tok)
        self.assertEqual(wrote["l1"], "✓")
        self.assertEqual(wrote["duty"], "✓")
        tok = bind_echo()
        try:
            late = judge_seal(
                step1=True, actor="unit", session="flags", had_mandatory=True,
                l1_pending=20, search_as="-",
            )
        finally:
            reset_echo(tok)
        self.assertEqual(late["l1"], "✗")
        self.assertEqual(late["duty"], "✗")
        self.assertEqual(late["ids"], "—")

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
                session_id="nonce-sess",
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
                session_id="nonce-sess",
                search_as="nginx port",
                turn_nonce=ctx["turn_nonce"],
                used_ids="remember_9",
            )
            saved = json.loads(good) if isinstance(good, str) else good
            self.assertTrue(saved.get("seal"))
            self.assertIn("[STEP1 ✓]", saved["seal"])
            self.assertNotIn("·!!!!", saved["seal"])
            self.assertIn("[IDS ✓]", saved["seal"])
            bad = tt.turn(
                user_message="Which port does nginx use now?",
                draft="Still 8000, nonce dropped by the wrapper.",
                msg_ref="t-nonce-2",
                agent_token="tok-nonce",
                session_id="nonce-sess",
                search_as="nginx port",
            )
            missed = json.loads(bad) if isinstance(bad, str) else bad
            self.assertIn("[STEP1 ✗]", missed.get("seal") or "")
            self.assertIn("·!!!!", missed.get("seal") or "")


if __name__ == "__main__":
    unittest.main()
