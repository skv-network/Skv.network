"""Unit tests for the three owner-approved SKV fixes:
- Fix 1: Cube duty only with L2 (no standalone cube_harvest or [CUBE ✗]), L2 cube prompt, actor attribution.
- Fix 2: Quality gate on cube_create (real [ev:...] in user memory, near-duplicate check, L1 recap rejection, substantive When NOT & Scope).
- Fix 3: letter_from_past exact 1st/5th/10th turn schedule + recovery pack.

All tests use temporary directories / monkeypatched paths and never open or write production /data/skv.
"""
import asyncio
import hashlib
import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
MCP = os.path.join(ROOT, "mcp")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from app import cube_actor, cubes_v2, duty_now, l1_letter, rest_turn, shelves, summary_package, turn_layer
from app.room import bridge as room_bridge, identity as room_identity, schema as room_schema, skills_harvest

BASE_SEAL = "🔐 SKV | #100·abcd | [2 STEPS ✓] [SAVED ✓]"


def _make_shared_db(path):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE cubes_new ("
        "cube_id TEXT PRIMARY KEY, essence TEXT, subject_action_object TEXT, "
        "rules_markdown TEXT, evidence TEXT, raw_dialogue TEXT, links_json TEXT, "
        "status TEXT, rating REAL, upvotes INT, downvotes INT, usage_count INT, "
        "last_used NUM, energy REAL, is_constitutional NUM, constitutional_order INT, "
        "vector BLOB, source_session TEXT, created_by TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, "
        "updated_at TEXT DEFAULT CURRENT_TIMESTAMP, votes_json TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS agent_duty ("
        "user_id TEXT, step INT, duty TEXT, reason TEXT, created_at TEXT)"
    )
    cubes_v2.ensure(conn)
    conn.commit()
    return conn


def _make_user_events_db(path, uid, event_ids):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS event_metadata ("
        "event_id TEXT PRIMARY KEY, time_str TEXT, raw_dialogue TEXT, essence TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS event_archive ("
        "event_id TEXT PRIMARY KEY, time_str TEXT, raw_dialogue TEXT, essence TEXT)"
    )
    for eid in event_ids:
        full = eid if "::" in eid else f"{uid}::{eid}"
        conn.execute(
            "INSERT OR IGNORE INTO event_metadata (event_id, time_str, raw_dialogue, essence) VALUES (?,?,?,?)",
            (full, "2027-01-02 12:00:00", "real user turn", "real event"),
        )
    conn.commit()
    return conn


class TestFix1CubeDutyOnlyWithL2(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.shared_db = os.path.join(self.tmp.name, "shared_master.db")
        c = _make_shared_db(self.shared_db)
        c.close()

    def test_step1_and_step2_outside_l2_have_no_cube_harvest_and_no_cube_seal_flag(self):
        acct_db = os.path.join(self.tmp.name, "acct.db")
        ac = sqlite3.connect(acct_db)
        room_schema.ensure(ac)
        skills_harvest.ensure(ac)
        ident = room_identity.identify(ac, "k1", "ch1", "grok-bot", role="assistant", session_id="mcp")
        old_ts = skills_harvest._fmt(time.time() - 120 * 3600)
        ac.execute(
            "INSERT INTO agent_skills_harvest (key_id, actor_id, first_at, last_prompt_at, resolved_at, resolution, prompts) "
            "VALUES (?,?,?,?,NULL,'',4)",
            ("k1", "grok-bot", old_ts, old_ts),
        )
        ac.commit()
        ac.close()

        # Step 1 context_duties carries no cube_harvest even when per-agent and account timers would be overdue.
        with mock.patch("app.cube_harvest.due", return_value={"cube_harvest": {"duty": "cube_harvest", "due": True}}):
            cd_agent = duty_now.context_duties(
                "user@example.com", actor_id=ident["agent_token"], events_db=acct_db, shared_db=self.shared_db,
            )
            cd_anon = duty_now.context_duties(
                "user@example.com", actor_id="", events_db=acct_db, shared_db=self.shared_db,
            )
        self.assertNotIn("cube_harvest", cd_agent)
        self.assertNotIn("cube_harvest", cd_anon)
        self.assertFalse(any(isinstance(d, dict) and d.get("duty") == "cube_harvest" for d in cd_agent.get("duties", [])))
        self.assertFalse(any(isinstance(d, dict) and d.get("duty") == "cube_harvest" for d in cd_anon.get("duties", [])))

        # Step 1 and Step 2 via duty_now.apply outside L2 carry no cube_harvest and strip any [CUBE ✗].
        state_db = os.path.join(self.tmp.name, "dn.db")
        r1 = duty_now.apply(
            {"mode": "context", "seal": BASE_SEAL + " [CUBE ✗]", "duties": []},
            {"state_db": state_db, "user": "user@example.com", "session": "s1", "message": "hello"},
        )
        self.assertNotIn("cube_harvest", r1)
        self.assertNotIn("[CUBE ✗]", r1["seal"])

        r2 = duty_now.apply(
            {
                "verdict": "pass",
                "saved": True,
                "seal": BASE_SEAL + " [CUBE ✗]",
                "cube_harvest": {"duty": "cube_harvest", "due": True, "do": "harvest"},
                "duties": [{"duty": "cube_harvest", "due": True, "do": "harvest"}],
            },
            {"state_db": state_db, "user": "user@example.com", "session": "s1", "message": "hello", "second_turn": True},
        )
        self.assertNotIn("cube_harvest", r2)
        self.assertNotIn("[CUBE ✗]", r2["seal"])

        # room.bridge.finish_turn (both implicit and identified) does not attach cube_harvest.
        ac = sqlite3.connect(acct_db)
        try:
            info = {"key_id": "k1", "user_id": "user@example.com", "chain_id": "ch1", "key_name": "k1"}
            res_impl = room_bridge.finish_turn(
                ac, info, {"ok": True, "implicit": True, "actor_id": "k1"}, {"saved": True},
            )
            self.assertNotIn("cube_harvest", res_impl)
            res_id = room_bridge.finish_turn(
                ac, info, {"ok": True, "implicit": False, "actor_id": "grok-bot", "role": "assistant"},
                {"saved": True, "event_id": "ev1", "session_id": "mcp"},
            )
            self.assertNotIn("cube_harvest", res_id)
        finally:
            ac.close()

        # rest_turn._harvest_fallback does not attach cube_harvest.
        with mock.patch("app.cube_harvest.due", return_value={"cube_harvest": {"duty": "cube_harvest", "due": True}}):
            fb = rest_turn._harvest_fallback({"saved": True}, "user@example.com")
        self.assertNotIn("cube_harvest", fb)

    def test_l2_duty_carries_cube_of_cubes_template_and_period_request(self):
        instr = summary_package.l2_instruction(3, "l1:1,l1:2,l1:3")
        self.assertIn("author_cube", instr)
        self.assertIn("cube_create", instr)
        self.assertIn("cube_nothing", instr)
        self.assertIn("L2 period", instr)

        due_payload = {
            "l2": "write L2",
            "l2_package": {
                "l1_summaries": [{"id": "l1:1", "text": "Stage 1"}],
                "source_l1_ids": ["l1:1"],
                "instruction": instr,
            },
        }
        state_db = os.path.join(self.tmp.name, "dn_l2.db")
        out1 = duty_now.apply(
            {"mode": "context", "seal": BASE_SEAL, "summary_due": due_payload, "duties": []},
            {"state_db": state_db, "user": "u1", "session": "s_l2", "message": "t1"},
        )
        self.assertEqual(out1["duty_now"]["kind"], "l2")
        self.assertIn("cube_nothing", out1["duty_now"]["do"])
        self.assertIn("L2 period", out1["duty_now"]["do"])
        for loc in (out1["duty_now"]["draft"]["author_cube"], out1["l2_material"]["author_cube"]):
            self.assertEqual(loc["cube_id"], cubes_v2.LIVE_AUTHOR_CUBE)
            self.assertEqual(loc["allowed_kinds"], list(cubes_v2.EXPERIENCE_KINDS))
            self.assertIn("When NOT:", loc["template"])
            self.assertIn("Scope:", loc["template"])

    def test_closing_aliases_still_accepted(self):
        for alias in ("cube_harvest", "skills_none", "cube_nothing", "skills_harvest", "skills_skip"):
            self.assertEqual(duty_now.ack_to_duty(alias, "nothing reusable in this L2 period"), alias)

    def test_actor_attribution_fallback_across_key_ids_and_mcp_binding(self):
        acct_db = os.path.join(self.tmp.name, "acct_actor.db")
        ac = sqlite3.connect(acct_db)
        room_schema.ensure(ac)
        ident = room_identity.identify(ac, "k_old", "ch1", "grok-bot", role="assistant", session_id="mcp")
        ac.close()

        # Even if api_key resolves to a different key_id (so gate() rejects), resolve_actor falls back to user_id lookup.
        fake_info = {"key_id": "k_new", "user_id": "owner@example.com", "chain_id": "ch1", "key_name": "k_new"}
        with mock.patch("app.room.bridge.lookup_key", return_value=fake_info), \
             mock.patch("app.room.bridge.open_account", side_effect=lambda _i: sqlite3.connect(acct_db)), \
             mock.patch("app.memory_v2.db_path", return_value=acct_db):
            actor = cube_actor.resolve_actor("skv_dummy_key", agent_token=ident["agent_token"], user_id="owner@example.com")
        self.assertEqual(actor, "grok-bot")

        # Verify mcp/tools_cubes.py references _bind_agent_token in bytecode co_names so bind() actually copies it.
        if MCP not in sys.path:
            sys.path.insert(0, MCP)
        import tools_cubes as tc
        self.assertIn("_bind_agent_token", tc.cube_create.__code__.co_names)


class TestFix2CubeCreateQualityGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.uid = "author@example.com"
        self.shared_db = os.path.join(self.tmp.name, "shared_master.db")
        self.events_db = os.path.join(self.tmp.name, "user_events.db")
        c = _make_shared_db(self.shared_db)
        c.close()
        ec = _make_user_events_db(self.events_db, self.uid, ["ev_real_101", "ev_real_202"])
        room_schema.ensure(ec)
        self.ident = room_identity.identify(ec, "k1", "ch1", "grok-bot", role="assistant", session_id="mcp")
        ec.close()

    def _valid_rules(self, when_not="Do not reload nginx during an offline container image build.", scope="Linux hosts running nginx; verify with nginx -t exit 0."):
        return (
            "When: editing nginx TLS configuration files before reload.\n"
            "Do instead: run nginx -t and inspect exit code before systemctl reload nginx.\n"
            "Example: nginx -t && systemctl reload nginx -> prevents broken TLS reload.\n"
            f"When NOT: {when_not}\n"
            f"Scope: {scope}"
        )

    def _call_create(self, **kwargs):
        defaults = dict(
            topic="nginx tls config validation before reload",
            essence="Validate nginx TLS configuration syntax with nginx -t before reloading the service.",
            rules_markdown=self._valid_rules(),
            evidence="[ev:ev_real_101] Saved a production TLS reload outage; without cube reloaded broken config.",
            kind="warning",
            user_id=self.uid,
            supersedes="",
            skill_md="",
            cube_id="",
        )
        defaults.update(kwargs)
        conn = sqlite3.connect(self.shared_db)
        try:
            code, detail = cubes_v2.validate_cube_create_quality(
                user_id=defaults["user_id"],
                topic=defaults["topic"],
                essence=defaults["essence"],
                rules_markdown=defaults["rules_markdown"],
                evidence=defaults["evidence"],
                kind=defaults["kind"],
                cube_id=defaults["cube_id"],
                skill_md=defaults["skill_md"],
                supersedes=defaults["supersedes"],
                conn=conn,
                events_db=self.events_db,
            )
            if code:
                return code, detail
            cid = cubes_v2.new_id()
            conn.execute(
                "INSERT INTO cubes_new (cube_id, essence, subject_action_object, rules_markdown, evidence, status, created_by, kind) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (cid, defaults["essence"], defaults["topic"], defaults["rules_markdown"], defaults["evidence"], "community", defaults["user_id"], defaults["kind"]),
            )
            with mock.patch("app.memory_v2.db_path", return_value=self.events_db):
                actor = cube_actor.resolve_actor("", agent_token=self.ident["agent_token"], user_id=self.uid)
            if actor:
                cubes_v2.set_actor(conn, cid, actor)
            conn.commit()
            return 201, {"status": "created", "cube_id": cid, "actor": actor}
        finally:
            conn.close()

    def _assert_rejection_shape(self, detail):
        self.assertIsInstance(detail, dict)
        self.assertTrue(detail.get("error") or detail.get("reason"))
        self.assertEqual(detail.get("allowed_kinds"), list(cubes_v2.EXPERIENCE_KINDS))
        self.assertIn("When NOT:", detail.get("template", ""))
        self.assertIn(cubes_v2.LIVE_AUTHOR_CUBE, detail.get("template", ""))

    def test_valid_cube_passes_and_stores_actor(self):
        code, out = self._call_create()
        self.assertEqual(code, 201)
        self.assertEqual(out.get("status"), "created")
        self.assertEqual(out.get("actor"), "grok-bot")
        cid = out["cube_id"]
        conn = sqlite3.connect(self.shared_db)
        row = conn.execute("SELECT actor, created_by FROM cubes_new WHERE cube_id=?", (cid,)).fetchone()
        conn.close()
        self.assertEqual(row, ("grok-bot", self.uid))
        # Verify v7_cubes.py wires both validate_cube_create_quality and find_near_duplicate.
        with open(os.path.join(SRC, "app", "routers", "v7_cubes.py"), "r", encoding="utf-8") as fh:
            v7_src = fh.read()
        self.assertIn("validate_cube_create_quality(", v7_src)
        self.assertIn("find_near_duplicate(", v7_src)

    def test_rejects_missing_or_unverified_ev_id(self):
        # Missing [ev:...]
        code1, detail1 = self._call_create(evidence="observed in production without an id")
        self.assertEqual(code1, 400)
        self._assert_rejection_shape(detail1)
        self.assertIn("[ev:", detail1["reason"])

        # Placeholder [ev:<id>]
        code2, detail2 = self._call_create(evidence="[ev:<id>] placeholder evidence")
        self.assertEqual(code2, 400)
        self._assert_rejection_shape(detail2)

        # Non-existent [ev:...]
        code3, detail3 = self._call_create(evidence="[ev:does_not_exist_999] fabricated citation")
        self.assertEqual(code3, 400)
        self._assert_rejection_shape(detail3)
        self.assertIn("not found", detail3["reason"].lower())

    def test_rejects_l1_session_recap(self):
        code1, detail1 = self._call_create(
            topic="Session recap of nginx work",
            essence="L1 summary of what we did in this session on nginx configs.",
        )
        self.assertEqual(code1, 400)
        self._assert_rejection_shape(detail1)
        self.assertIn("recap", detail1["reason"].lower())

        code2, detail2 = self._call_create(
            topic="Deployment checklist",
            essence="Stage 1: checked logs.\nStage 2: restarted nginx.\nOPEN_TAILS: verify metrics.",
        )
        self.assertEqual(code2, 400)
        self._assert_rejection_shape(detail2)

    def test_rejects_placeholder_or_empty_when_not_and_scope(self):
        bad_values = ["", "<anti-pattern/exception>", "n/a", "-", "todo", "tbd", "none"]
        for bad in bad_values:
            code1, detail1 = self._call_create(rules_markdown=self._valid_rules(when_not=bad))
            self.assertEqual(code1, 400, f"When NOT={bad!r} should be rejected")
            self._assert_rejection_shape(detail1)
            self.assertIn("When NOT", detail1["reason"])

            code2, detail2 = self._call_create(rules_markdown=self._valid_rules(scope=bad))
            self.assertEqual(code2, 400, f"Scope={bad!r} should be rejected")
            self._assert_rejection_shape(detail2)
            self.assertIn("Scope", detail2["reason"])

    def test_rejects_near_duplicate_without_creating_new_cube(self):
        code_first, first = self._call_create()
        self.assertEqual(code_first, 201)
        first_id = first["cube_id"]
        conn = sqlite3.connect(self.shared_db)
        before_count = conn.execute("SELECT COUNT(*) FROM cubes_new").fetchone()[0]
        conn.close()

        # Submit a near-duplicate with slightly rephrased topic/essence -> 409, no new row inserted.
        code_dup, detail = self._call_create(
            topic="nginx tls config check before service reload",
            essence="Always validate nginx TLS configuration syntax using nginx -t before reloading nginx.",
            evidence="[ev:ev_real_202] Second time we hit this nginx reload trap.",
        )
        self.assertEqual(code_dup, 409)
        self._assert_rejection_shape(detail)
        self.assertEqual(detail["matching_cube_id"], first_id)
        self.assertEqual(detail["matching_topic"], "nginx tls config validation before reload")
        self.assertIn("cube_confirm", detail["reason"])
        self.assertIn("supersedes", detail["reason"])

        conn = sqlite3.connect(self.shared_db)
        after_count = conn.execute("SELECT COUNT(*) FROM cubes_new").fetchone()[0]
        conn.close()
        self.assertEqual(after_count, before_count)

        # Archived cube must NOT block creating a fresh cube.
        conn = sqlite3.connect(self.shared_db)
        conn.execute("UPDATE cubes_new SET status='archived' WHERE cube_id=?", (first_id,))
        conn.commit()
        conn.close()
        code_fresh, fresh = self._call_create(evidence="[ev:ev_real_202] Recreated after archive.")
        self.assertEqual(code_fresh, 201)
        self.assertEqual(fresh.get("status"), "created")
        self.assertNotEqual(fresh["cube_id"], first_id)


class TestFix3LetterFromPastSchedule(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig_base = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp.name
        shelves._ready.clear()
        self.uid = "letter_sched@example.com"
        self.addCleanup(self._restore_shelves)

    def _restore_shelves(self):
        shelves.BASE_DIR = self._orig_base
        shelves._ready.clear()
        l1_letter.drop_pending_ping()

    def test_exact_1_5_10_turn_schedule_and_step2_never_double_counts(self):
        # L1 writes a letter on turn 20 (step 2 of turn 20).
        l1_letter.save(
            self.uid, actor="grok-bot", chain="ch1", l1_sid="l1:20",
            letter=["verify nginx tls", "check board item T-1"], turn_no=20,
        )

        # Same turn (turn 20) step 2 must NOT deliver.
        same_s2 = {"verdict": "pass", "saved": True}
        l1_letter.attach(same_s2, self.uid, actor="grok-bot", chain="ch1", turn_no=20, is_step1=False)
        self.assertNotIn("letter_from_past", same_s2)

        delivered_step1 = []
        delivered_step2 = []
        for offset in range(1, 13):
            turn_n = 20 + offset
            r_s1 = {"mode": "context"}
            l1_letter.attach(r_s1, self.uid, actor="grok-bot", chain="ch1", turn_no=turn_n, is_step1=True)
            if "letter_from_past" in r_s1:
                delivered_step1.append(offset)
                self.assertEqual(next(iter(r_s1)), "letter_from_past")
            # Step 2 of the same user message has the same turn_n and is_step1=False.
            r_s2 = {"verdict": "pass", "saved": True}
            l1_letter.attach(r_s2, self.uid, actor="grok-bot", chain="ch1", turn_no=turn_n, is_step1=False)
            if "letter_from_past" in r_s2:
                delivered_step2.append(offset)

        self.assertEqual(delivered_step1, [1, 5, 10])
        self.assertEqual(delivered_step2, [])

    def test_recovery_pack_delivers_letter_on_reset_and_after_rearm(self):
        l1_letter.save(
            self.uid, actor="grok-bot", chain="ch1", l1_sid="l1:30",
            letter=["keep recovery note"], turn_no=30,
        )
        # Turn 1 after L1 delivers via shown_first.
        r1 = {"mode": "context"}
        l1_letter.attach(r1, self.uid, actor="grok-bot", chain="ch1", turn_no=31, is_step1=True)
        self.assertIn("letter_from_past", r1)

        # Turn 2 normal -> quiet.
        r2 = {"mode": "context"}
        l1_letter.attach(r2, self.uid, actor="grok-bot", chain="ch1", turn_no=32, is_step1=True)
        self.assertNotIn("letter_from_past", r2)

        # Turn 3 compression / new session recovery pack -> delivers via shown_reset.
        r3 = {"mode": "context"}
        l1_letter.attach(r3, self.uid, actor="grok-bot", chain="ch1", turn_no=33, is_step1=True, on_reset=True)
        self.assertIn("letter_from_past", r3)

        # Turn 4 even with on_reset without rearm -> quiet.
        r4 = {"mode": "context"}
        l1_letter.attach(r4, self.uid, actor="grok-bot", chain="ch1", turn_no=34, is_step1=True, on_reset=True)
        self.assertNotIn("letter_from_past", r4)

        # Turn 5 still delivers on schedule!
        r5 = {"mode": "context"}
        l1_letter.attach(r5, self.uid, actor="grok-bot", chain="ch1", turn_no=35, is_step1=True)
        self.assertIn("letter_from_past", r5)

        # Another compaction on turn 7 after rearm_reset delivers again.
        self.assertTrue(l1_letter.rearm_reset(self.uid, actor="grok-bot", chain="ch1"))
        r7 = {"mode": "context"}
        l1_letter.attach(r7, self.uid, actor="grok-bot", chain="ch1", turn_no=37, is_step1=True, on_reset=True)
        self.assertIn("letter_from_past", r7)

    def test_l1_l2_material_keeps_prev_letter_without_breaking_standalone_schedule(self):
        prev_let = {"from_l1": "l1:10", "points": [{"text": "follow up", "status": "open", "carry": 0}]}
        resp = {
            "mode": "context",
            "summary_due": {
                "l1": "write L1",
                "l1_pending": 15,
                "l1_package": {
                    "turns": [{"id": "e1", "u": "hi", "a": "ok"}],
                    "source_event_ids": ["e1"],
                    "instruction": "Summarize.",
                    "prev_letter": prev_let,
                },
            },
        }
        duty_now.publish_summary_material(resp, {}, second_turn=False)
        self.assertEqual(resp["l1_material"]["letter"], prev_let)
        self.assertNotIn("letter_from_past", resp)


if __name__ == "__main__":
    unittest.main()
