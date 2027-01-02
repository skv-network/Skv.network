"""Regression tests for consistent seal verdict (4-hex vs '!!!!' and [2 STEPS ✓/✗]).

Covers:
1. Single verdict in judge_seal / paint_seal: '!!!!' and [2 STEPS ✓] never coexist.
2. Full-mode REST turn (grok-bot flow): step 1 without draft -> step 2 with draft,
   same msg_ref, valid ctx_tag, no turn_nonce -> real 4-hex code + [2 STEPS ✓].
3. Full-mode REST/MCP negative cases: stale ctx_tag, mismatched turn_nonce, or
   skipped step 1 -> '!!!!' + [2 STEPS ✗].
4. Worker-mode strict turn_nonce enforcement -> missing/wrong nonce gives '!!!!' + [2 STEPS ✗].
5. Calling step 1 with both search_as and draft counts as skipped step 1 and withholds
   the seal (seal=None, seal_withheld=True) with clear explanation on the 3rd skip.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for _p in (os.path.join(_ROOT, "src"), os.path.join(_ROOT, "mcp")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app import ctx_canary as CC
from app import rest_turn as RT
from app import shelves as SH
from app.turn_layer import (
    STEP1_SKIPPED,
    bind_echo,
    judge_seal,
    paint_seal,
    reset_echo,
    reset_empty_used,
    reset_step1_skip_streak,
)

HEX_CODE_RE = re.compile(r"#\d+·[0-9a-fA-F]{4}\b")


class SealVerdictUnitTests(unittest.TestCase):
    def setUp(self):
        reset_empty_used("unit-seal", "s1")
        reset_step1_skip_streak("unit-seal", "s1")

    def test_full_mode_ctx_tag_without_nonce_gets_real_code_and_check(self):
        tok = bind_echo(ctx_tag="ab12", turn_nonce="")
        try:
            with mock.patch.object(CC, "check", return_value=False):
                judged = judge_seal(
                    step1=True,
                    uid="u1",
                    actor="grok-bot",
                    session="rest",
                    user_message="check status",
                    has_draft=True,
                    worker=False,
                    nonce_ok=None,
                )
        finally:
            reset_echo(tok)
        self.assertEqual(judged["steps"], "✓")
        self.assertFalse(judged["half"])
        seal = paint_seal(3627, "9f4c", judged)
        self.assertEqual(seal, "🔐 SKV | #3627·9f4c | [2 STEPS ✓] [SAVED ✓]")
        self.assertNotIn("·!!!!", seal)

    def test_full_mode_wrong_nonce_fails_both_code_and_badge(self):
        tok = bind_echo(ctx_tag="ab12", turn_nonce="deadbeef")
        try:
            with mock.patch.object(CC, "check", return_value=False):
                judged = judge_seal(
                    step1=True,
                    uid="u1",
                    actor="grok-bot",
                    session="rest",
                    user_message="check status",
                    has_draft=True,
                    worker=False,
                    nonce_ok=False,
                )
        finally:
            reset_echo(tok)
        self.assertEqual(judged["steps"], "✗")
        self.assertTrue(judged["half"])
        seal = paint_seal(3627, "9f4c", judged)
        self.assertIn("·!!!!", seal)
        self.assertIn("[2 STEPS ✗]", seal)

    def test_full_mode_bad_ctx_tag_fails_both_even_with_valid_nonce(self):
        tok = bind_echo(ctx_tag="stale", turn_nonce="a1b2c3d4")
        try:
            with mock.patch.object(CC, "check", return_value=True):
                judged = judge_seal(
                    step1=True,
                    uid="u1",
                    actor="grok-bot",
                    session="rest",
                    user_message="check status",
                    has_draft=True,
                    worker=False,
                    nonce_ok=True,
                )
        finally:
            reset_echo(tok)
        self.assertEqual(judged["steps"], "✗")
        self.assertTrue(judged["half"])
        seal = paint_seal(3627, "9f4c", judged)
        self.assertIn("·!!!!", seal)
        self.assertIn("[2 STEPS ✗]", seal)

    def test_worker_mode_requires_nonce(self):
        tok = bind_echo(turn_nonce="")
        try:
            judged_bad = judge_seal(
                step1=True,
                uid="u1",
                actor="gemini",
                session="cli",
                user_message="task",
                has_draft=True,
                worker=True,
                nonce_ok=False,
            )
        finally:
            reset_echo(tok)
        self.assertEqual(judged_bad["steps"], "✗")
        self.assertTrue(judged_bad["half"])
        seal_bad = paint_seal(12, "abcd", judged_bad)
        self.assertEqual(seal_bad, "🔐 SKV | #012·!!!! | [WORKER] [2 STEPS ✗] [SAVED ✓]")

        tok2 = bind_echo(turn_nonce="12345678")
        try:
            judged_ok = judge_seal(
                step1=True,
                uid="u1",
                actor="gemini",
                session="cli",
                user_message="task",
                has_draft=True,
                worker=True,
                nonce_ok=True,
            )
        finally:
            reset_echo(tok2)
        self.assertEqual(judged_ok["steps"], "✓")
        self.assertFalse(judged_ok["half"])
        seal_ok = paint_seal(12, "abcd", judged_ok)
        self.assertEqual(seal_ok, "🔐 SKV | #012·abcd | [WORKER] [2 STEPS ✓] [SAVED ✓]")

    def test_paint_seal_never_pairs_bangs_with_check_or_hex_with_cross(self):
        # Contradictory half=True with steps="✓" -> forces [2 STEPS ✗] with ·!!!!
        s1 = paint_seal(10, "a1b2", {"steps": "✓", "saved": "✓"}, half=True)
        self.assertIn("·!!!!", s1)
        self.assertIn("[2 STEPS ✗]", s1)
        self.assertNotIn("[2 STEPS ✓]", s1)

        # Contradictory half=False with steps="✗" -> forces ·!!!! with [2 STEPS ✗]
        s2 = paint_seal(10, "a1b2", {"steps": "✗", "saved": "✓"}, half=False)
        self.assertIn("·!!!!", s2)
        self.assertIn("[2 STEPS ✗]", s2)

        # Empty code -> forces ·!!!! with [2 STEPS ✗]
        s3 = paint_seal(10, "", {"steps": "✓", "saved": "✓"}, half=False)
        self.assertIn("·!!!!", s3)
        self.assertIn("[2 STEPS ✗]", s3)


class RestFullModeSealRegressionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._db_path = os.path.join(self._tmp.name, "rest_turn.db")
        self._seal_log = os.path.join(self._tmp.name, "skv_seals.log")
        self._shelves_dir = os.path.join(self._tmp.name, "shelves")
        self._pack_db = os.path.join(self._tmp.name, "turn_pack.db")
        os.makedirs(self._shelves_dir, exist_ok=True)
        self._orig_db = RT.DB
        self._orig_seal_log = RT.SEAL_LOG
        self._orig_shelves = SH.BASE_DIR
        self._orig_pack_db = os.environ.get("SKV_TURN_PACK_DB")
        RT.DB = self._db_path
        RT.SEAL_LOG = self._seal_log
        SH.BASE_DIR = self._shelves_dir
        os.environ["SKV_TURN_PACK_DB"] = self._pack_db
        self._counter = [3624]

    def tearDown(self):
        RT.DB = self._orig_db
        RT.SEAL_LOG = self._orig_seal_log
        SH.BASE_DIR = self._orig_shelves
        if self._orig_pack_db is None:
            os.environ.pop("SKV_TURN_PACK_DB", None)
        else:
            os.environ["SKV_TURN_PACK_DB"] = self._orig_pack_db
        self._tmp.cleanup()

    def _fake_req(self, key, method, path, body=None, params=None):
        if path == "/constitution/status":
            return {"ok": True, "installed": True, "installed_by": "u_grok"}
        if path == "/remember":
            return {"ok": True, "event_id": "u_grok::remember_1", "saved": ["u_grok::remember_1"], "updated": False}
        if path == "/agent/seal_next":
            self._counter[0] += 1
            return {"n": self._counter[0]}
        if path == "/memory/search":
            return {"hits": []}
        return {"ok": True}

    def _patches(self):
        return (
            mock.patch.object(RT, "_req", side_effect=self._fake_req),
            mock.patch.object(RT, "_lookup_ro", return_value={"user_id": "u_grok", "chain_id": ""}),
            mock.patch.object(RT, "_board_gate", return_value=None),
            mock.patch.object(RT, "_board_rel", return_value={}),
            mock.patch.object(RT, "_prof_rel", return_value={}),
            mock.patch.object(RT, "_const_heartbeat", side_effect=lambda res, *a, **kw: res),
            mock.patch.object(RT, "_board_paint", side_effect=lambda res, *a, **kw: res),
            mock.patch.object(RT, "_decorate", side_effect=lambda res, *a, **kw: res),
            mock.patch.object(RT, "_next_seal", side_effect=lambda *a, **kw: self._counter.__setitem__(0, self._counter[0] + 1) or self._counter[0]),
            mock.patch.object(RT, "_preview_seal_n", side_effect=lambda *a, **kw: self._counter[0] + 1),
        )

    def test_grok_bot_full_mode_two_step_with_ctx_tag_and_no_nonce_gets_hex_code(self):
        uid = "u_grok"
        actor = "grok-bot"
        session = "tg-main"
        reset_empty_used(actor, session, uid)
        reset_step1_skip_streak(actor, session, uid)
        # Seed a stored ctx_tag as if a prior turn completed
        stored_tag = CC.issue(uid, actor, session)
        self.assertTrue(stored_tag)

        patches = self._patches()
        for p in patches:
            p.start()
        try:
            # Step 1: no draft, passes ctx_tag, no turn_nonce
            s1 = RT.turn(
                "sk_grok",
                "Check deploy status",
                draft="",
                session_id=session,
                search_as="deploy status check",
                agent_token=actor,
                msg_ref="t3625u",
                ctx_tag=stored_tag,
            )
            self.assertEqual(s1.get("mode"), "context")
            self.assertIn("·!!!!", s1.get("next_seal") or "")

            # Step 2: with draft, same msg_ref, echoed ctx_tag, NO turn_nonce
            tag_for_s2 = s1.get("ctx_tag") or stored_tag
            s2 = RT.turn(
                "sk_grok",
                "Check deploy status",
                draft="Deploy is healthy and serving traffic.",
                session_id=session,
                search_as="deploy status check",
                agent_token=actor,
                msg_ref="t3625u",
                ctx_tag=tag_for_s2,
            )
            seal = s2.get("seal") or ""
            self.assertTrue(seal, s2)
            self.assertIn("[2 STEPS ✓]", seal)
            self.assertIn("[SAVED ✓]", seal)
            self.assertNotIn("·!!!!", seal)
            self.assertRegex(seal, HEX_CODE_RE)

            # Second (normal-mode) turn: step 1 does not rotate ctx_tag; step 2 echoes s2's ctx_tag without turn_nonce
            tag2 = s2.get("ctx_tag") or tag_for_s2
            s1_norm = RT.turn(
                "sk_grok",
                "Check logs status",
                draft="",
                session_id=session,
                search_as="logs status check",
                agent_token=actor,
                msg_ref="t3626u",
                ctx_tag=tag2,
            )
            self.assertEqual(s1_norm.get("mode"), "context")
            s2_norm = RT.turn(
                "sk_grok",
                "Check logs status",
                draft="Logs show zero errors.",
                session_id=session,
                search_as="logs status check",
                agent_token=actor,
                msg_ref="t3626u",
                ctx_tag=s1_norm.get("ctx_tag") or tag2,
            )
            seal2 = s2_norm.get("seal") or ""
            self.assertIn("[2 STEPS ✓]", seal2)
            self.assertIn("[SAVED ✓]", seal2)
            self.assertNotIn("·!!!!", seal2)
            self.assertRegex(seal2, HEX_CODE_RE)
        finally:
            for p in reversed(patches):
                p.stop()

    def test_full_mode_wrong_ctx_tag_or_wrong_nonce_gets_bangs_and_cross(self):
        uid = "u_grok"
        actor = "grok-bot"
        session = "tg-neg"
        reset_empty_used(actor, session, uid)
        reset_step1_skip_streak(actor, session, uid)
        stored_tag = CC.issue(uid, actor, session)
        self.assertTrue(stored_tag)

        patches = self._patches()
        for p in patches:
            p.start()
        try:
            # Case A: valid step 1, then step 2 with WRONG turn_nonce -> ·!!!! + [2 STEPS ✗]
            s1 = RT.turn(
                "sk_grok",
                "Check nginx config",
                draft="",
                session_id=session,
                search_as="nginx config",
                agent_token=actor,
                msg_ref="t-neg-1",
                ctx_tag=stored_tag,
            )
            self.assertTrue(s1.get("turn_nonce"))
            s2_bad_nonce = RT.turn(
                "sk_grok",
                "Check nginx config",
                draft="Nginx is configured on port 8000.",
                session_id=session,
                search_as="nginx config",
                agent_token=actor,
                msg_ref="t-neg-1",
                ctx_tag=s1.get("ctx_tag") or stored_tag,
                turn_nonce="00000000",
            )
            seal_a = s2_bad_nonce.get("seal") or ""
            self.assertIn("·!!!!", seal_a)
            self.assertIn("[2 STEPS ✗]", seal_a)
            self.assertNotIn("[2 STEPS ✓]", seal_a)

            # Case B: valid step 1, then step 2 with STALE ctx_tag even with matching turn_nonce -> ·!!!! + [2 STEPS ✗]
            fresh_tag = s2_bad_nonce.get("ctx_tag") or CC.issue(uid, actor, session)
            s1b = RT.turn(
                "sk_grok",
                "Check redis config",
                draft="",
                session_id=session,
                search_as="redis config",
                agent_token=actor,
                msg_ref="t-neg-2",
                ctx_tag=fresh_tag,
            )
            s2_bad_tag = RT.turn(
                "sk_grok",
                "Check redis config",
                draft="Redis is listening locally.",
                session_id=session,
                search_as="redis config",
                agent_token=actor,
                msg_ref="t-neg-2",
                ctx_tag="xxxx",
                turn_nonce=s1b.get("turn_nonce") or "",
            )
            seal_b = s2_bad_tag.get("seal") or ""
            self.assertIn("·!!!!", seal_b)
            self.assertIn("[2 STEPS ✗]", seal_b)
            self.assertNotIn("[2 STEPS ✓]", seal_b)
        finally:
            for p in reversed(patches):
                p.stop()

    def test_step1_with_both_search_as_and_draft_withholds_seal_on_third_skip(self):
        uid = "u_grok"
        actor = "grok-bot"
        session = "tg-skip"
        reset_empty_used(actor, session, uid)
        reset_step1_skip_streak(actor, session, uid)
        stored_tag = CC.issue(uid, actor, session)

        patches = self._patches()
        for p in patches:
            p.start()
        try:
            tag = stored_tag
            # Calls 1 and 2: search_as + draft without prior step 1 -> ·!!!! + [2 STEPS ✗]
            for i in (1, 2):
                res = RT.turn(
                    "sk_grok",
                    f"Single-call turn {i}",
                    draft=f"Direct answer {i}.",
                    session_id=session,
                    search_as=f"single call {i}",
                    agent_token=actor,
                    msg_ref=f"t-skip-{i}",
                    ctx_tag=tag,
                )
                seal = res.get("seal") or ""
                self.assertIn("·!!!!", seal)
                self.assertIn("[2 STEPS ✗]", seal)
                self.assertFalse(res.get("seal_withheld"))
                tag = res.get("ctx_tag") or tag

            # Call 3: seal is withheld (seal=None, seal_withheld=True) and documented in response
            res3 = RT.turn(
                "sk_grok",
                "Single-call turn 3",
                draft="Direct answer 3.",
                session_id=session,
                search_as="single call 3",
                agent_token=actor,
                msg_ref="t-skip-3",
                ctx_tag=tag,
            )
            self.assertIsNone(res3.get("seal"))
            self.assertTrue(res3.get("seal_withheld"))
            self.assertEqual(res3.get("step1_skipped"), STEP1_SKIPPED)
            self.assertEqual(res3.get("next"), STEP1_SKIPPED)
        finally:
            for p in reversed(patches):
                p.stop()


class McpFullModeSealRegressionTests(unittest.TestCase):
    def test_mcp_full_mode_two_step_without_nonce_gets_hex_code(self):
        import mcp_skv as m
        import tools_turn as tt

        def fake_req(method, path, body=None, params=None, base=None):
            if path == "/remember":
                return {"ok": True, "event_id": "u_mcp::remember_1", "saved": ["u_mcp::remember_1"], "updated": False}
            if path == "/agent/seal_next":
                return {"n": 44}
            return {"ok": True, "installed": True, "installed_by": "u_mcp"}

        sess = "mcp-full-no-nonce"
        reset_empty_used("tok-mcp", sess)
        reset_step1_skip_streak("tok-mcp", sess)
        with mock.patch.object(m, "_active_key", return_value="sk_mcp"), \
             mock.patch.object(m, "_req", side_effect=fake_req), \
             mock.patch.object(tt, "_req", side_effect=fake_req), \
             mock.patch.object(tt, "_turn_hits", return_value=("nginx port", [])), \
             mock.patch.object(tt, "_board_gate", return_value=None), \
             mock.patch.object(tt, "_board_paint", side_effect=lambda payload, *a, **kw: payload), \
             mock.patch.object(tt, "_topics_chat", return_value=False), \
             mock.patch.object(tt, "_t84_pack", side_effect=lambda res, *a, **kw: res), \
             mock.patch.object(CC, "check", return_value=False), \
             mock.patch.object(m, "_TRACK", {"sk_mcp": {"hits": [], "t": 0, "last_user": "", "last_eid": "", "seal": None, "saved_t": 0}}):
            raw1 = tt.turn(
                user_message="Which port is open?",
                msg_ref="m-full-1",
                agent_token="tok-mcp",
                session_id=sess,
                search_as="open port",
            )
            ctx = json.loads(raw1) if isinstance(raw1, str) else raw1
            self.assertEqual(ctx.get("mode"), "context")

            raw2 = tt.turn(
                user_message="Which port is open?",
                draft="Port 8000 is open.",
                msg_ref="m-full-1",
                agent_token="tok-mcp",
                session_id=sess,
                search_as="open port",
            )
            saved = json.loads(raw2) if isinstance(raw2, str) else raw2
            seal = saved.get("seal") or ""
            self.assertIn("[2 STEPS ✓]", seal)
            self.assertIn("[SAVED ✓]", seal)
            self.assertNotIn("·!!!!", seal)
            self.assertRegex(seal, HEX_CODE_RE)


if __name__ == "__main__":
    unittest.main()
