"""Tests for Design 1 (historical spent-nonce ancestor audit), Design 3 (skv_hook compaction telemetry),
and the compressed=true step_one fix (full profile + letter_from_past + step_one_context for grok-bot).
"""
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT / "src"), str(ROOT / "mcp")):
    if p not in sys.path:
        sys.path.insert(0, p)


def _load_installer_mod(name: str):
    path = ROOT / "installer" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Design1AncestorAuditTest(unittest.TestCase):
    def setUp(self):
        from app import ctx_canary, l1_letter, profile, rest_turn, shelves, shown_recent
        self.CC = ctx_canary
        self.LL = l1_letter
        self.PF = profile
        self.RT = rest_turn
        self.SR = shown_recent
        self.tmp = tempfile.mkdtemp()
        self._old_base = shelves.BASE_DIR
        self._old_shared = profile.SHARED_DB
        shelves.BASE_DIR = self.tmp
        shelves._ready.clear()
        profile.SHARED_DB = os.path.join(self.tmp, "shared.db")
        os.environ.pop("SKV_CTX_CANARY", None)
        os.environ["SKV_CTX_AUDIT_EVERY"] = "1"
        os.environ["SKV_TURN_PACK_DB"] = os.path.join(self.tmp, "pack.db")
        os.environ["SKV_SEAL_KEY"] = "test-seal-secret-key"
        self.saved = {}
        for name, val in {
            "DB": os.path.join(self.tmp, "rest.db"),
            "COMPACT_DB": os.path.join(self.tmp, "compact.db"),
        }.items():
            self.saved[name] = getattr(rest_turn, name)
            setattr(rest_turn, name, val)
        self._seal_seq = [100]

        def fake_req(key, method, path, body=None, params=None, base=None):
            if path == "/constitution/status":
                return {"installed_by": "u_d1", "status": 200}
            if path == "/remember":
                return {"status": "ok", "saved": ["u_d1::remember_1"], "event_id": "u_d1::remember_1", "updated": False}
            if path.startswith("/event/"):
                return {"ok": False, "status": 404, "error": "not found"}
            return {}

        def fake_next_seal(key, user, same=False):
            if not same:
                self._seal_seq[0] += 1
            return self._seal_seq[0]

        self.patches = {
            "_lookup_ro": lambda key: {"key_id": "k1", "user_id": "u_d1", "chain_id": "", "key_name": "agent"},
            "_board_paint": lambda res, *a, **kw: res,
            "_board_rel": lambda *a, **kw: {},
            "_with_room": lambda key, r, *a, **kw: r,
            "_const_heartbeat": lambda r, *a, **kw: r,
            "_attach_hooks": lambda *a, **kw: None,
            "_note_board_task": lambda *a, **kw: None,
            "_apply_seal_gaps": lambda res, *a, **kw: res,
            "_turn_hits": lambda *a, **kw: ("q", []),
            "_req": fake_req,
            "_next_seal": fake_next_seal,
            "_rest_actor": lambda api_key, agent_token, session: agent_token or "grok-bot",
        }
        for k, v in self.patches.items():
            self.saved[k] = getattr(rest_turn, k)
            setattr(rest_turn, k, v)

    def tearDown(self):
        from app import profile, shelves
        shelves.BASE_DIR = self._old_base
        shelves._ready.clear()
        profile.SHARED_DB = self._old_shared
        for k, v in self.saved.items():
            setattr(self.RT, k, v)
        os.environ.pop("SKV_CTX_CANARY", None)
        os.environ.pop("SKV_CTX_AUDIT_EVERY", None)
        self.LL.drop_pending_ping()

    def _turn(self, msg, draft="", ref="", actor="grok-bot", session="s1", **kw):
        return self.RT.turn("sk_test", msg, draft=draft, session_id=session, msg_ref=ref, agent_token=actor, **kw)

    def test_aborted_step1_never_enters_ring_and_dup_step1_pins_challenge(self):
        # Commit turn 1 & turn 2
        s1 = self._turn("first real topic about vault", ref="m1")
        n1 = s1["turn_nonce"]
        self._turn("first real topic about vault", draft="ans 1", ref="m1", turn_nonce=n1)
        s2 = self._turn("second real topic about deploy", ref="m2")
        n2 = s2["turn_nonce"]
        self._turn("second real topic about deploy", draft="ans 2", ref="m2", turn_nonce=n2)
        # Aborted step 1 (no step 2 ever called)
        s_abort = self._turn("aborted message that never saves", ref="m_abort")
        self.assertIn("ctx_audit", s_abort)
        # Turn 3 step 1 called twice (duplicate step 1 retry) -> pinned to same challenge
        s3a = self._turn("third real topic about cubes", ref="m3")
        s3b = self._turn("third real topic about cubes", ref="m3")
        self.assertEqual(s3a.get("ctx_audit"), s3b.get("ctx_audit"))
        # Aborted nonce must NOT be in ring
        c = self.CC._conn("u_d1")
        try:
            nonces = {r[0] for r in c.execute("SELECT nonce FROM ctx_ring").fetchall()}
        finally:
            c.close()
        self.assertNotIn(s_abort["turn_nonce"], nonces)
        self.assertIn(n1, nonces)
        self.assertIn(n2, nonces)

    def test_parallel_conversations_isolated_by_last_seal(self):
        # Tab A: commits seal 101 -> 102
        self.CC.record_commit("u_d1", "grok-bot", "mcp", seal_n=101, base_ref="a1", preview="tab A first", nonce="aaaa1111")
        self.CC.record_commit("u_d1", "grok-bot", "mcp", seal_n=102, base_ref="a2", preview="tab A second", nonce="aaaa2222", last_seal="#101")
        # Tab B: commits seal 201 -> 202 (independent chain via last_seal)
        self.CC.record_commit("u_d1", "grok-bot", "mcp", seal_n=201, base_ref="b1", preview="tab B first", nonce="bbbb1111")
        self.CC.record_commit("u_d1", "grok-bot", "mcp", seal_n=202, base_ref="b2", preview="tab B second", nonce="bbbb2222", last_seal="#201")

        # Auditing Tab A (last_seal=#102) MUST only pick Tab A's ancestor (#101), never Tab B
        picked_a = self.CC.pick_audit("u_d1", "grok-bot", "mcp", last_seal="#102", force=True)
        self.assertIsNotNone(picked_a)
        self.assertEqual(picked_a["seal_n"], 101)
        # Auditing Tab B (last_seal=#202) MUST only pick Tab B's ancestor (#201), never Tab A
        picked_b = self.CC.pick_audit("u_d1", "grok-bot", "mcp", last_seal="#202", force=True)
        self.assertIsNotNone(picked_b)
        self.assertEqual(picked_b["seal_n"], 201)

    def test_audit_miss_is_nonblocking_sends_step_one_letter_clears_shown_recent_and_advances_epoch(self):
        # Seed profile rules (distinct topics so dedup keeps all 6) and a letter for grok-bot
        self.PF.set_flag("u_d1", True)
        rules = [
            "Always run unit tests before deploying containers",
            "Never push secrets or tokens to git repositories",
            "Prefer concise terminal output without fluff",
            "Use UTC timestamps in server logs and audits",
            "Keep SQLite connections short-lived with timeouts",
            "Verify health endpoints after every service restart",
        ]
        for i, txt in enumerate(rules):
            self.PF.apply(
                "u_d1", f"u_d1::ev{i}", "", "",
                [{"op": "add", "kind": "rule", "scope": "global", "text": txt}],
                actor_id="grok-bot",
            )
        self.LL.save("u_d1", "grok-bot", "", "l1:1", ["Remember to check nginx port", "Finish audit tests"], turn_no=1)

        # Commit turn 1 & turn 2
        s1 = self._turn("first message about nginx", ref="m1")
        self._turn("first message about nginx", draft="ans 1", ref="m1", turn_nonce=s1["turn_nonce"])
        s2 = self._turn("second message about redis", ref="m2")
        self._turn("second message about redis", draft="ans 2", ref="m2", turn_nonce=s2["turn_nonce"])

        # Seed shown_recent for grok-bot via filter_shown (within an active step)
        self.SR.begin_step()
        try:
            self.SR.filter_shown([{"event_id": "ev_recent_1", "text": "alpha"}, {"event_id": "ev_recent_2", "text": "beta"}], agent="grok-bot", chain="")
        finally:
            self.SR.end_step()
        # Confirm ev_recent_1 is currently suppressed on the next step
        self.SR.begin_step()
        try:
            kept_before = self.SR.filter_shown([{"event_id": "ev_recent_1", "text": "alpha"}], agent="grok-bot", chain="")
        finally:
            self.SR.end_step()
        self.assertEqual(kept_before, [])

        # Turn 3: audit challenge issued; agent omits audit_nonce -> compaction recovery on Step 2
        s3 = self._turn("third message after silent compaction", ref="m3")
        self.assertIn("ctx_audit", s3)
        r3 = self._turn("third message after silent compaction", draft="ans 3", ref="m3", turn_nonce=s3["turn_nonce"], audit_nonce="")
        # Non-blocking: saved=True, real seal with [2 STEPS ✓], no ·!!!!
        self.assertTrue(r3.get("saved"))
        self.assertIn("[2 STEPS ✓]", r3.get("seal") or "")
        self.assertNotIn("·!!!!", r3.get("seal") or "")
        # Step one pack + letter_from_past + full profile attached
        self.assertTrue(r3.get("step_one"))
        self.assertTrue(r3.get("compaction_detected"))
        self.assertTrue(r3.get("compaction_restart"))
        self.assertTrue(r3.get("audit_failed"))
        self.assertEqual(r3.get("layer_mode"), "step_one")
        s1ctx = r3.get("step_one_context") or {}
        self.assertIsInstance(s1ctx, dict)
        self.assertGreaterEqual(len(s1ctx.get("profile") or []), 6)
        self.assertIn("letter_from_past", r3)
        self.assertNotIn("ctx_tag", r3)
        # shown_recent cleared: ev_recent_1 is no longer suppressed
        self.SR.begin_step()
        try:
            kept_after = self.SR.filter_shown([{"event_id": "ev_recent_1", "text": "alpha"}], agent="grok-bot", chain="")
        finally:
            self.SR.end_step()
        self.assertEqual(len(kept_after), 1)
        # Epoch advanced -> next turn has no pre-epoch candidates
        self.assertIsNone(self.CC.pick_audit("u_d1", "grok-bot", "s1", force=True))

    def test_compressed_true_for_grok_bot_returns_real_step_one_full_profile_and_letter(self):
        """Reproduce ADDITIONAL CHECK: compressed=true for actor grok-bot must return a real
        step_one with step_one_context, full profile (>4 rules), and letter_from_past —
        including on consecutive compressed=true calls within 300s and duplicate step 1."""
        self.PF.set_flag("u_d1", True)
        distinct_rules = [
            "Speak English in all technical code reviews",
            "Restart skv_api docker container after backend deploys",
            "Check port 8765 after restarting skv-mcp-public",
            "Never expose vault secrets in tool responses",
            "Prefer surgical edits over rewriting whole modules",
            "Always deliver full profile inside step_one_context",
            "Re-arm letter_from_past whenever compaction occurs",
        ]
        for i, txt in enumerate(distinct_rules):
            self.PF.apply(
                "u_d1", f"u_d1::p{i}", "", "",
                [{"op": "add", "kind": "rule", "scope": "global", "text": txt}],
                actor_id="grok-bot",
            )
        self.LL.save("u_d1", "grok-bot", "", "l1:99", ["Check step_one pack on compaction", "Verify full profile"], turn_no=1)

        # Normal initial turn so session already exists (existed=True)
        t1 = self._turn("initial turn before compaction", ref="t1", actor="grok-bot", session="tg-grok")
        self._turn("initial turn before compaction", draft="ok", ref="t1", actor="grok-bot", session="tg-grok", turn_nonce=t1["turn_nonce"])

        # First compressed=true call
        c1 = self._turn("woke up after compaction", ref="t2", actor="grok-bot", session="tg-grok", compressed=True)
        self.assertTrue(c1.get("step_one"), c1.keys())
        self.assertTrue(c1.get("compaction_restart"), c1.keys())
        self.assertEqual(c1.get("layer_mode"), "step_one")
        self.assertIsInstance(c1.get("step_one_context"), dict)
        self.assertGreaterEqual(len(c1["step_one_context"].get("profile") or []), 7)
        self.assertIn("letter_from_past", c1)

        # Second compressed=true call immediately after (within 300s) — previously downgraded to normal!
        c2 = self._turn("repeat step one request", ref="t3", actor="grok-bot", session="tg-grok", compressed=True)
        self.assertTrue(c2.get("step_one"), c2.keys())
        self.assertTrue(c2.get("compaction_restart"), c2.keys())
        self.assertEqual(c2.get("layer_mode"), "step_one")
        self.assertIsInstance(c2.get("step_one_context"), dict)
        self.assertGreaterEqual(len(c2["step_one_context"].get("profile") or []), 7)
        self.assertIn("letter_from_past", c2)

        # Duplicate step-1 upgraded with compressed=true (same ref & message) also delivers letter + step_one
        self._turn("duplicate msg upgrade", ref="t4", actor="grok-bot", session="tg-grok")
        c3 = self._turn("duplicate msg upgrade", ref="t4", actor="grok-bot", session="tg-grok", compressed=True)
        self.assertTrue(c3.get("step_one"), c3.keys())
        self.assertEqual(c3.get("layer_mode"), "step_one")
        self.assertIsInstance(c3.get("step_one_context"), dict)
        self.assertGreaterEqual(len(c3["step_one_context"].get("profile") or []), 7)
        self.assertIn("letter_from_past", c3)

    def test_design3_server_arm_and_consume_compaction_triggers_step_one(self):
        # Establish existing session
        t1 = self._turn("hello before host compact", ref="h1")
        self._turn("hello before host compact", draft="hi", ref="h1", turn_nonce=t1["turn_nonce"])
        # Host hook arms compaction_pending out-of-band
        self.assertTrue(self.CC.arm_compaction("u_d1", chain="", seq=1, source="hook:claude_compact"))
        # Next Step 1 with compressed=False automatically gets full step_one!
        t2 = self._turn("message right after host PreCompact", ref="h2", compressed=False)
        self.assertTrue(t2.get("step_one"), t2.keys())
        self.assertTrue(t2.get("compaction_detected"), t2.keys())
        self.assertTrue(t2.get("compaction_restart"), t2.keys())
        self.assertEqual(t2.get("layer_mode"), "step_one")
        self.assertIsInstance(t2.get("step_one_context"), dict)
        # Flag was consumed: next normal turn is lean again
        self._turn("message right after host PreCompact", draft="recovered", ref="h2", turn_nonce=t2["turn_nonce"])
        t3 = self._turn("normal turn after recovery", ref="h3", compressed=False)
        self.assertNotEqual(t3.get("layer_mode"), "step_one")
        self.assertNotIn("step_one_context", t3)


class Design3HookAndConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_skv_home = os.environ.get("SKV_HOME")
        os.environ["SKV_HOME"] = self.tmp
        with open(os.path.join(self.tmp, "key"), "w", encoding="utf-8") as f:
            f.write("sk_test_hook_key")
        self.hook = _load_installer_mod("skv_hook")
        self.cfg = _load_installer_mod("skv_config")

    def tearDown(self):
        if self.old_skv_home is None:
            os.environ.pop("SKV_HOME", None)
        else:
            os.environ["SKV_HOME"] = self.old_skv_home

    def test_mark_compaction_and_transcript_detection(self):
        calls = []

        def fake_arm(sid, seq, source, timeout=4):
            calls.append((sid, seq, source))
            return True

        with mock.patch.object(self.hook, "arm_server_compaction", side_effect=fake_arm), \
             mock.patch.object(self.hook, "preload_memory", return_value=""):
            # 1) Explicit PreCompact hook
            seq = self.hook.mark_compaction("sess-1", "hook:claude_compact")
            self.assertEqual(seq, 1)
            self.assertEqual(calls[-1], ("sess-1", 1, "hook:claude_compact"))
            ctx = self.hook.build_prompt_context("continue work", "hook:claude_code", "sess-1")
            self.assertIn(self.hook.COMPACT_NOTE, ctx)
            # One-shot: next prompt without new compaction has no notice
            ctx2 = self.hook.build_prompt_context("next turn", "hook:claude_code", "sess-1")
            self.assertNotIn(self.hook.COMPACT_NOTE, ctx2)

            # 2) JSONL transcript boundary detection
            tp = os.path.join(self.tmp, "transcript.jsonl")
            with open(tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n")
            self.assertFalse(self.hook.check_transcript_compaction("sess-2", tp, "hook:claude_code"))
            with open(tp, "a", encoding="utf-8") as f:
                f.write(json.dumps({"type": "summary", "summary": "compacted history"}) + "\n")
            self.assertTrue(self.hook.check_transcript_compaction("sess-2", tp, "hook:claude_code"))
            self.assertEqual(calls[-1][0], "sess-2")

            # 3) File contraction detection
            with open(tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "short"}}) + "\n")
            self.assertTrue(self.hook.check_transcript_compaction("sess-2", tp, "hook:claude_code"))

    def test_config_registers_compaction_hooks(self):
        fake_home = tempfile.mkdtemp()
        skv_home = os.path.join(fake_home, ".skv")
        os.makedirs(skv_home, exist_ok=True)
        with open(os.path.join(skv_home, "key"), "w", encoding="utf-8") as f:
            f.write("sk_cfg_test")
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = fake_home
        try:
            for client, rel, ev_key, mode in (
                ("claude-code", ".claude/settings.json", "PreCompact", "claude-compact"),
                ("grok-build", ".grok/hooks/skv.json", "PreCompact", "claude-compact"),
                ("gemini-cli", ".gemini/settings.json", "PreCompress", "gemini-compact"),
                ("cursor", ".cursor/hooks.json", "preCompact", "cursor-compact"),
            ):
                with mock.patch.object(sys, "argv", ["skv_config.py", "install", client, skv_home, "https://skv.network"]):
                    self.cfg.main()
                with open(os.path.join(fake_home, rel), encoding="utf-8") as fh:
                    data = json.load(fh)
                self.assertIn(ev_key, data.get("hooks") or {}, f"{client} missing {ev_key}")
                self.assertIn(mode, json.dumps(data["hooks"][ev_key]))
        finally:
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home


if __name__ == "__main__":
    unittest.main()
