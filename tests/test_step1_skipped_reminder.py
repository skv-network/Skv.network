"""A draft save with no context step for that msg_ref still seals, and says step 1 was skipped."""
import json
import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for _p in (os.path.join(_ROOT, "src"), os.path.join(_ROOT, "mcp")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.turn_layer import STEP1_SKIPPED, mark_skipped_step1
import tools_turn as tt


class Step1SkippedReminderTests(unittest.TestCase):
    def test_mark_only_when_the_context_step_is_missing(self):
        saved = {"verdict": "pass", "saved": True, "seal": "🔐 SKV | #1·abcd | ok"}
        mark_skipped_step1(saved, had_first=False, has_draft=True)
        self.assertEqual(saved["step1_skipped"], STEP1_SKIPPED)
        self.assertTrue(saved["seal"])
        paired = {"verdict": "pass", "seal": "🔐 SKV | #2·abcd | ok"}
        mark_skipped_step1(paired, had_first=True, has_draft=True)
        self.assertNotIn("step1_skipped", paired)
        mark_skipped_step1(paired, had_first=False, has_draft=False)
        self.assertNotIn("step1_skipped", paired)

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
            raw = tt.turn(
                user_message="Where did the handshake fail?",
                draft="The SYN-ACK is lost after the guest sends it.",
                msg_ref="t-skip-1",
                agent_token="tok",
            )
            out = json.loads(raw) if isinstance(raw, str) else raw
            self.assertEqual(out.get("verdict"), "pass")
            self.assertTrue(out.get("saved"))
            self.assertTrue(out.get("seal"))
            self.assertEqual(out.get("step1_skipped"), STEP1_SKIPPED)

            raw2 = tt.turn(user_message="Where did the handshake fail?", msg_ref="t-skip-2", agent_token="tok")
            ctx = json.loads(raw2) if isinstance(raw2, str) else raw2
            self.assertEqual(ctx.get("mode"), "context")
            self.assertNotIn("step1_skipped", ctx)
            raw3 = tt.turn(
                user_message="Where did the handshake fail?",
                draft="Same loss, now after the context step.",
                msg_ref="t-skip-2",
                agent_token="tok",
            )
            second = json.loads(raw3) if isinstance(raw3, str) else raw3
            self.assertTrue(second.get("seal"))
            self.assertNotIn("step1_skipped", second)


if __name__ == "__main__":
    unittest.main()
