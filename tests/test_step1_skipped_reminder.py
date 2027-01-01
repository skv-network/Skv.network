"""A draft save with no context step still seals for the first two skips. The third withholds the seal."""
import json
import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for _p in (os.path.join(_ROOT, "src"), os.path.join(_ROOT, "mcp")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.turn_layer import STEP1_SKIPPED, mark_skipped_step1, reset_step1_skip_streak
import tools_turn as tt


class Step1SkippedReminderTests(unittest.TestCase):
    def test_mark_only_after_three_consecutive_skips(self):
        reset_step1_skip_streak("unit", "u1")
        for _ in range(2):
            row = {"verdict": "pass", "saved": True, "seal": "🔐 SKV | #1·abcd | ok"}
            mark_skipped_step1(row, had_first=False, has_draft=True, agent="unit", session="u1")
            self.assertNotIn("step1_skipped", row)
            self.assertTrue(row["seal"])
        third = {"verdict": "pass", "saved": True, "seal": "🔐 SKV | #3·abcd | ok"}
        mark_skipped_step1(third, had_first=False, has_draft=True, agent="unit", session="u1")
        self.assertEqual(third["step1_skipped"], STEP1_SKIPPED)
        fourth = {"saved": True, "seal": "🔐 SKV | #4·abcd | ok"}
        mark_skipped_step1(fourth, had_first=False, has_draft=True, agent="unit", session="u1")
        self.assertEqual(fourth["step1_skipped"], STEP1_SKIPPED)
        reset_step1_skip_streak("unit", "u1")
        again = {"saved": True, "seal": "🔐 SKV | #5·abcd | ok"}
        mark_skipped_step1(again, had_first=False, has_draft=True, agent="unit", session="u1")
        self.assertNotIn("step1_skipped", again)
        paired = {"saved": True, "seal": "🔐 SKV | #6·abcd | ok"}
        mark_skipped_step1(paired, had_first=True, has_draft=True, agent="unit", session="u1")
        self.assertNotIn("step1_skipped", paired)
        other = {"saved": True, "seal": "🔐 SKV | #7·abcd | ok"}
        mark_skipped_step1(other, had_first=False, has_draft=True, agent="other", session="u1")
        self.assertNotIn("step1_skipped", other)

    def test_mcp_single_call_saves_and_names_the_skipped_step(self):
        import mcp_skv as m

        def fake_req(method, path, body=None, params=None, base=None):
            if path == "/remember":
                return {"ok": True, "event_id": "u::remember_1", "saved": ["u::remember_1"], "updated": False}
            if path == "/agent/seal_next":
                return {"n": 7}
            return {"ok": True, "installed": True, "installed_by": "u_skip"}

        with mock.patch.object(m, "_active_key", return_value="sk_skip_step1"), \
             mock.patch.object(m, "_req", side_effect=fake_req), \
             mock.patch.object(tt, "_req", side_effect=fake_req), \
             mock.patch.object(tt, "_turn_hits", return_value=("", [])), \
             mock.patch.object(tt, "_board_gate", return_value=None), \
             mock.patch.object(tt, "_board_paint", side_effect=lambda payload, *a, **kw: payload), \
             mock.patch.object(tt, "_topics_chat", return_value=False), \
             mock.patch.object(tt, "_t84_pack", side_effect=lambda res, *a, **kw: res), \
             mock.patch.object(m, "_TRACK", {"sk_skip_step1": {"hits": [], "t": 0, "last_user": "", "last_eid": "", "seal": None, "saved_t": 0}}):
            def one(ref, draft):
                raw = tt.turn(
                    user_message="Where did the handshake fail?",
                    draft=draft,
                    msg_ref=ref,
                    agent_token="tok-skip",
                    session_id="skip-streak",
                )
                return json.loads(raw) if isinstance(raw, str) else raw

            first = one("t-skip-1", "The SYN-ACK is lost after the guest sends it.")
            second = one("t-skip-2", "Still lost, second save, still no context step.")
            third = one("t-skip-3", "Third save in a row with no context step.")
            for quiet in (first, second):
                self.assertEqual(quiet.get("verdict"), "pass")
                self.assertTrue(quiet.get("saved"))
                self.assertTrue(quiet.get("seal"))
                self.assertNotIn("step1_skipped", quiet)
            self.assertFalse(third.get("seal"))
            self.assertTrue(third.get("seal_withheld"))
            self.assertEqual(third.get("step1_skipped"), STEP1_SKIPPED)

            raw_ctx = tt.turn(
                user_message="Where did the handshake fail?",
                msg_ref="t-skip-4",
                agent_token="tok-skip",
                session_id="skip-streak",
            )
            ctx = json.loads(raw_ctx) if isinstance(raw_ctx, str) else raw_ctx
            self.assertEqual(ctx.get("mode"), "context")
            self.assertNotIn("step1_skipped", ctx)
            after = one("t-skip-5", "One save after the context step reset the run.")
            self.assertTrue(after.get("seal"))
            self.assertNotIn("step1_skipped", after)
            paired_ctx = tt.turn(
                user_message="Where did the handshake fail?",
                msg_ref="t-skip-6",
                agent_token="tok-skip",
                session_id="skip-streak",
            )
            paired = one("t-skip-6", "Same loss, now after the context step.")
            self.assertEqual((json.loads(paired_ctx) if isinstance(paired_ctx, str) else paired_ctx).get("mode"), "context")
            self.assertTrue(paired.get("seal"))
            self.assertNotIn("step1_skipped", paired)

    def test_streak_survives_a_cleared_process_dict(self):
        import tempfile
        from app import shelves
        from app import turn_layer as tl
        tmp = tempfile.mkdtemp()
        old = shelves.BASE_DIR
        shelves.BASE_DIR = tmp
        shelves._ready.clear()
        try:
            c = shelves.connect("u_skip_persist")
            c.close()
            uid = "u_skip_persist"
            reset_step1_skip_streak("unit", "persist", uid=uid)
            tl._SKIP_STREAK.clear()
            for _ in range(2):
                row = {"saved": True, "seal": "🔐 SKV | #1·abcd | ok"}
                mark_skipped_step1(row, had_first=False, has_draft=True, agent="unit", session="persist", uid=uid)
                self.assertNotIn("step1_skipped", row)
            tl._SKIP_STREAK.clear()
            third = {"saved": True, "seal": "🔐 SKV | #3·abcd | ok"}
            mark_skipped_step1(third, had_first=False, has_draft=True, agent="unit", session="persist", uid=uid)
            self.assertEqual(third["step1_skipped"], STEP1_SKIPPED)
            reset_step1_skip_streak("unit", "persist", uid=uid)
            tl._SKIP_STREAK.clear()
            again = {"saved": True, "seal": "🔐 SKV | #4·abcd | ok"}
            mark_skipped_step1(again, had_first=False, has_draft=True, agent="unit", session="persist", uid=uid)
            self.assertNotIn("step1_skipped", again)
        finally:
            shelves.BASE_DIR = old
            shelves._ready.clear()


if __name__ == "__main__":
    unittest.main()
