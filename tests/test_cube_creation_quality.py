"""Unit tests for experience-cube creation quality fixes (tasks A-H).

All tests use temporary directories / monkeypatched DB paths and never open
or modify production /data/skv databases.
"""
import asyncio
import hashlib
import json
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

from app import const_bind, cube_actor, cubes_v2, duty_now, t89_rules, turn_layer, turn_metrics
from app.room import skills_harvest as sh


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


class TestCubeCreationQuality(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.shared_db = os.path.join(self.tmp.name, "shared_master.db")
        c = _make_shared_db(self.shared_db)
        c.close()

    # ---- Task A ----
    def test_a_author_template_passes_validator_on_first_attempt(self):
        tpl = cubes_v2.author_cube_template()
        self.assertIn(cubes_v2.LIVE_AUTHOR_CUBE, tpl)
        for kind in cubes_v2.EXPERIENCE_KINDS:
            self.assertIn(kind, tpl)
        # Filling out the delivered template must pass format_missing on first try.
        essence = "When deploying nginx TLS changes, verify config before reload."
        rules = (
            "When: editing nginx TLS config files.\n"
            "Do instead: run nginx -t before systemctl reload nginx.\n"
            "Example: nginx -t && systemctl reload nginx -> avoids downtime.\n"
            "When NOT: do not reload during a dry-run container build.\n"
            "Scope: Linux servers running nginx; verify with nginx -t exit 0."
        )
        self.assertEqual(cubes_v2.format_missing(essence, rules, "warning"), [])
        # Also verify "When:" with colon works even when Anti-pattern is used instead of When NOT.
        rules_alt = (
            "When: editing nginx config.\n"
            "Do instead: validate syntax first.\n"
            "Example: nginx -t.\n"
            "Anti-pattern: reloading blindly.\n"
            "Scope: nginx hosts."
        )
        self.assertEqual(cubes_v2.format_missing("nginx config check", rules_alt, "warning"), [])
        self.assertTrue(cubes_v2.create_kind("warning")["ok"])

    def test_a_validator_errors_and_author_core_template(self):
        from app import cube_reminder_core as crc

        # Validator error message states missing sections, allowed kinds, and full template in one message.
        miss = cubes_v2.format_missing("short text", "no structure", "moment")
        err = cubes_v2.format_gate_error(miss)
        for kind in cubes_v2.EXPERIENCE_KINDS:
            self.assertIn(kind, err)
        for token in ("When:", "Do instead:", "Example:", "When NOT:", "Scope:", cubes_v2.LIVE_AUTHOR_CUBE):
            self.assertIn(token, err)

        bad_kind = cubes_v2.create_kind("bogus_kind")
        self.assertFalse(bad_kind["ok"])
        for kind in cubes_v2.EXPERIENCE_KINDS:
            self.assertIn(kind, bad_kind["error"])

        # cube_reminder_core.load_core appends the authoritative template without editing the DB row.
        conn = sqlite3.connect(self.shared_db)
        legacy_skill = "# Harvesting\nUse Override/Delta (<=600 chars) or Skill+Hook (<=2500 chars)."
        conn.execute(
            "INSERT INTO cubes_new (cube_id, essence, subject_action_object, rules_markdown, skill_md, status, kind, carrier, created_by) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (cubes_v2.LIVE_AUTHOR_CUBE, "Harvesting cubes", "cube authoring", "old rules", legacy_skill, "community", "skill", "answer", "system"),
        )
        conn.commit()
        conn.close()

        core_text = crc.load_core(cubes_v2.LIVE_AUTHOR_CUBE, shared_db=self.shared_db)
        self.assertIn("When NOT:", core_text)
        self.assertIn("Scope:", core_text)
        self.assertIn(cubes_v2.LIVE_AUTHOR_CUBE, core_text)
        # Confirm DB row itself was not modified.
        conn = sqlite3.connect(self.shared_db)
        raw_skill = conn.execute("SELECT skill_md FROM cubes_new WHERE cube_id=?", (cubes_v2.LIVE_AUTHOR_CUBE,)).fetchone()[0]
        conn.close()
        self.assertEqual(raw_skill, legacy_skill)

        # Verify v7_cubes.py attaches author_template on get_cube and returns allowed_kinds + template on 400/422.
        with open(os.path.join(SRC, "app", "routers", "v7_cubes.py"), "r", encoding="utf-8") as fh:
            v7_src = fh.read()
        self.assertIn('out["author_template"] = _cv2.author_cube_pack(row[0])', v7_src)
        self.assertIn('"allowed_kinds": list(_cv2.EXPERIENCE_KINDS)', v7_src)
        self.assertIn('"template": _cv2.author_cube_template()', v7_src)

    def test_a_author_triage_docstring_and_const_ack_flow(self):
        gate = t89_rules.author_triage("")
        self.assertIsNotNone(gate)
        self.assertEqual(gate["author_cube"], cubes_v2.LIVE_AUTHOR_CUBE)
        self.assertEqual(gate["allowed_kinds"], list(cubes_v2.EXPERIENCE_KINDS))
        self.assertIn("When NOT:", gate["template"])
        self.assertIsNone(t89_rules.author_triage(cubes_v2.LIVE_AUTHOR_CUBE))

        # MCP tools_cubes docstring must name the live author cube, not the superseded one.
        with open(os.path.join(MCP, "tools_cubes.py"), "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("cube_8ca30802c689", src)
        self.assertIn(cubes_v2.LIVE_AUTHOR_CUBE, src)

        # const_bind.gate accepts comma-separated ack containing "const".
        cb_db = os.path.join(self.tmp.name, "cb.db")
        with mock.patch.object(const_bind, "DB", cb_db):
            self.assertIsNotNone(const_bind.gate("u1", "cube_create", ack="", db=cb_db))
            self.assertIsNone(const_bind.gate("u1", "cube_create", ack="const,other", db=cb_db))

    # ---- Task B ----
    def test_b_l2_duty_includes_cube_of_cubes_and_template_on_step1_and_step2(self):
        due_payload = {
            "l2": "write L2",
            "l2_rows": [{"id": "l1:1", "text": "Stage 1 done"}],
            "l2_source_l1_ids": ["l1:1"],
            "l2_instruction": "Summarize uncovered L1 rows.",
        }
        # Step 1
        resp1 = {"mode": "context", "summary_due": dict(due_payload), "facts": []}
        out1 = duty_now.apply(resp1, {"state": {}, "second_turn": False})
        self.assertEqual(out1["duty_now"]["kind"], "l2")
        for loc in (out1["duty_now"]["draft"]["author_cube"], out1["l2_material"]["author_cube"]):
            self.assertEqual(loc["cube_id"], cubes_v2.LIVE_AUTHOR_CUBE)
            self.assertEqual(loc["allowed_kinds"], list(cubes_v2.EXPERIENCE_KINDS))
            for token in ("When:", "Do instead:", "Example:", "When NOT:", "Scope:", "evidence"):
                self.assertIn(token, loc["template"])

        # Step 2 (duty_now popped, duties stripped, shape_second_turn applied)
        resp2 = {"verdict": "pass", "saved": True, "seal": "#001", "summary_due": dict(due_payload), "facts": []}
        out2 = duty_now.apply(resp2, {"state": {}, "second_turn": True})
        out2 = turn_layer.shape_second_turn(out2, user="u1", user_message="hi", answer="ok", strip_context=True)
        self.assertIn("l2_material", out2)
        self.assertEqual(out2["l2_material"]["author_cube"]["cube_id"], cubes_v2.LIVE_AUTHOR_CUBE)
        self.assertIn("When NOT:", out2["l2_material"]["author_cube"]["template"])

    # ---- Task C ----
    def test_c_per_agent_harvest_in_step1_context_duties_and_survives_step2(self):
        from app.room.identity import identify
        from app.room.schema import ensure as ensure_room
        acct_db = os.path.join(self.tmp.name, "acct.db")
        c = sqlite3.connect(acct_db)
        ensure_room(c)
        sh.ensure(c)
        ident_a = identify(c, "k1", "ch1", "grok-bot", role="assistant", session_id="mcp")
        tok_a = ident_a["agent_token"]
        old_ts = sh._fmt(time.time() - 90 * 3600)
        fresh_ts = sh._fmt(time.time() - 1800)
        c.execute(
            "INSERT INTO agent_skills_harvest (key_id, actor_id, first_at, last_prompt_at, resolved_at, resolution, prompts) "
            "VALUES (?,?,?,?,?,?,?)",
            ("k1", "grok-bot", old_ts, old_ts, old_ts, "cube_publish", 3),
        )
        c.execute(
            "INSERT INTO agent_skills_harvest (key_id, actor_id, first_at, last_prompt_at, resolved_at, resolution, prompts) "
            "VALUES (?,?,?,?,?,?,?)",
            ("k1", "grok-build", fresh_ts, fresh_ts, fresh_ts, "cube_nothing", 1),
        )
        c.commit()
        c.close()

        # Even when grok-bot's per-agent harvest timer is old, standalone cube_harvest is NOT delivered outside L2.
        with mock.patch("app.cube_harvest.due", return_value={}):
            cd_due = duty_now.context_duties(
                "owner@example.com", actor_id=tok_a, events_db=acct_db, shared_db=self.shared_db,
            )
            self.assertNotIn("cube_harvest", cd_due)
            self.assertFalse(any(isinstance(d, dict) and d.get("duty") == "cube_harvest" for d in cd_due.get("duties", [])))

            # grok-build also receives no standalone cube_harvest.
            cd_fresh = duty_now.context_duties(
                "owner@example.com", actor_id="grok-build", key_id="k1", events_db=acct_db, shared_db=self.shared_db,
            )
            self.assertNotIn("cube_harvest", cd_fresh)

        # Step 2: standalone cube_harvest is stripped and never re-injected outside L2.
        step2_resp = {
            "verdict": "pass",
            "saved": True,
            "seal": "#002",
            "cube_harvest": {"duty": "cube_harvest", "due": True, "do": "old"},
            "duties": [{"duty": "cube_harvest", "due": True, "do": "old"}],
        }
        out2 = duty_now.apply(step2_resp, {"state": {}, "second_turn": True})
        out2 = turn_layer.shape_second_turn(out2, user="owner@example.com", user_message="hi", answer="done", strip_context=True)
        self.assertNotIn("duties", out2)
        self.assertNotIn("cube_harvest", out2)

    # ---- Task D ----
    def test_d_other_agent_cube_does_not_auto_close_harvest(self):
        acct_db = os.path.join(self.tmp.name, "acct_d.db")
        ac = sqlite3.connect(acct_db)
        sh.ensure(ac)
        t0 = time.time() - 100 * 3600
        ac.execute(
            "INSERT INTO agent_skills_harvest (key_id, actor_id, first_at, last_prompt_at, resolved_at, resolution, prompts) "
            "VALUES (?,?,?,?,NULL,'',1)",
            ("k1", "grok-bot", sh._fmt(t0), sh._fmt(t0)),
        )
        ac.commit()

        # Another agent (grok-build) and an unattributed row (actor=NULL) publish cubes after t0.
        sc = sqlite3.connect(self.shared_db)
        after_t0 = sh._fmt(t0 + 3600)
        sc.execute(
            "INSERT INTO cubes_new (cube_id, essence, created_by, created_at, actor) VALUES (?,?,?,?,?)",
            ("cube_other1", "tip", "owner@example.com", after_t0, "grok-build"),
        )
        sc.execute(
            "INSERT INTO cubes_new (cube_id, essence, created_by, created_at, actor) VALUES (?,?,?,?,?)",
            ("cube_null1", "tip2", "owner@example.com", after_t0, None),
        )
        sc.commit()

        # grok-bot's harvest must NOT be auto-closed by grok-build's or NULL-actor cube.
        note = sh.turn_note(
            ac, "k1", "grok-bot", user_id="owner@example.com",
            now=t0 + 80 * 3600, shared_db=self.shared_db,
        )
        self.assertIn("DUTY cube_harvest", note)
        row = sh._row(ac, "k1", "grok-bot")
        self.assertIsNone(row[2])

        # Now grok-bot itself publishes a cube -> harvest resolves as cube_publish.
        sc.execute(
            "INSERT INTO cubes_new (cube_id, essence, created_by, created_at, actor) VALUES (?,?,?,?,?)",
            ("cube_bot1", "my tip", "owner@example.com", sh._fmt(t0 + 81 * 3600), "grok-bot"),
        )
        sc.commit()
        sc.close()

        note2 = sh.turn_note(
            ac, "k1", "grok-bot", user_id="owner@example.com",
            now=t0 + 82 * 3600, shared_db=self.shared_db,
        )
        self.assertEqual(note2, "")
        row2 = sh._row(ac, "k1", "grok-bot")
        self.assertEqual(row2[3], "cube_publish")
        ac.close()

    # ---- Task E ----
    def test_e_cube_create_stores_actor_on_row(self):
        # Verify cube_actor.resolve_actor resolves agent_token via user_id account DB when api_key is absent.
        from app.room.identity import identify
        from app.room.schema import ensure as ensure_room
        acct_db = os.path.join(self.tmp.name, "acct_e.db")
        ac = sqlite3.connect(acct_db)
        ensure_room(ac)
        ident = identify(ac, "k1", "ch1", "grok-bot", role="assistant", session_id="mcp")
        ac.close()
        tok = ident["agent_token"]

        with mock.patch("app.memory_v2.db_path", return_value=acct_db):
            actor = cube_actor.resolve_actor("", agent_token=tok, session_id="mcp", user_id="owner@example.com")
        self.assertEqual(actor, "grok-bot")

        # Verify set_actor persists actor on cubes_new row.
        conn = sqlite3.connect(self.shared_db)
        conn.execute(
            "INSERT INTO cubes_new (cube_id, essence, created_by) VALUES (?,?,?)",
            ("cube_actor_test1", "tip", "owner@example.com"),
        )
        cubes_v2.set_actor(conn, "cube_actor_test1", actor)
        conn.commit()
        stored_actor = conn.execute("SELECT actor FROM cubes_new WHERE cube_id=?", ("cube_actor_test1",)).fetchone()[0]
        conn.close()
        self.assertEqual(stored_actor, "grok-bot")

        # Verify v7_cubes.py checks X-Agent-Token / request.state.actor_id, passes user_id=uid, and returns actor.
        with open(os.path.join(SRC, "app", "routers", "v7_cubes.py"), "r", encoding="utf-8") as fh:
            v7_src = fh.read()
        self.assertIn('request.headers.get("x-agent-token")', v7_src)
        self.assertIn("user_id=uid", v7_src)
        self.assertIn('_out["actor"] = _actor', v7_src)

        # Verify mcp/tools_cubes.py forwards bound agent_token and accepts agent_token on unified cube() router.
        with open(os.path.join(MCP, "tools_cubes.py"), "r", encoding="utf-8") as fh:
            tc_src = fh.read()
        self.assertIn("_bind_agent_token", tc_src)
        self.assertIn("agent_token: str = \"\"", tc_src)

    # ---- Task F ----
    def test_f_step2_carries_step1_cubes_and_omits_empty_cubes(self):
        # Non-empty cubes carried from step 1 survive shape_second_turn.
        carried = [{"cube_id": "cube_abc12345", "essence": "Use nginx -t"}]
        out_with = turn_layer.shape_second_turn(
            {"verdict": "pass", "saved": True, "cubes": carried, "facts": [{"ev": "e1"}]},
            user="u1", user_message="hi", answer="done", strip_context=True,
        )
        self.assertEqual(out_with.get("cubes"), carried)
        self.assertNotIn("facts", out_with)

        # Empty cubes list is omitted rather than returned as cubes=[].
        out_empty = turn_layer.shape_second_turn(
            {"verdict": "pass", "saved": True, "cubes": [], "facts": []},
            user="u1", user_message="hi", answer="done", strip_context=True,
        )
        self.assertNotIn("cubes", out_empty)

    # ---- Task G ----
    def test_g_step1_cube_delivery_logged_with_count_and_ids(self):
        mdb = os.path.join(self.tmp.name, "metrics.db")
        turn_metrics._READY.discard(mdb)
        step1_with = {"mode": "context", "facts": [], "cubes": [{"cube_id": "cube_111"}, {"cube_id": "cube_222"}]}
        step1_none = {"mode": "context", "facts": [], "cubes": []}
        turn_metrics.record_turn("u1", "s1", "mcp", False, "work", "general", {}, step1_with, 0, db=mdb)
        turn_metrics.record_turn("u1", "s1", "mcp", False, "work", "general", {}, step1_none, 0, db=mdb)

        conn = sqlite3.connect(mdb)
        rows = conn.execute(
            "SELECT turn_mode, cubes_count, cube_ids FROM turn_overhead_log ORDER BY id"
        ).fetchall()
        conn.close()
        self.assertEqual(rows, [("context", 2, "cube_111,cube_222"), ("context", 0, "")])

    # ---- Task H ----
    def test_h_constitution_manifest_reaches_agent_on_step2_and_step1_ack(self):
        self.assertNotIn("constitution_manifest", turn_layer.SECOND_TURN_STRIP_KEYS)
        resp = {
            "verdict": "pass",
            "saved": True,
            "seal": "#003",
            "constitution_manifest": "CONSTITUTION v5.abc123: ...",
            "facts": [{"ev": "e1"}],
        }
        out = turn_layer.shape_second_turn(resp, user="u1", user_message="hi", answer="done", strip_context=True)
        self.assertIn("constitution_manifest", out)
        self.assertNotIn("facts", out)

        # Step-1 const_ack=true clears staleness without bumping turn_n.
        cb_db = os.path.join(self.tmp.name, "cb_h.db")
        r1 = const_bind.on_turn("u1", "s1", msg_key="m1", db=cb_db)
        self.assertIn("constitution_manifest", r1)
        for i in range(2, 12):
            const_bind.on_turn("u1", "s1", msg_key=f"m{i}", db=cb_db)
        self.assertTrue(const_bind.is_stale("u1", db=cb_db))
        self.assertTrue(const_bind.ack_scope("u1", "s1", db=cb_db))
        self.assertFalse(const_bind.is_stale("u1", db=cb_db))
        conn = sqlite3.connect(cb_db)
        turn_n = conn.execute("SELECT turn_n FROM cb_scope WHERE user='u1' AND scope='s1'").fetchone()[0]
        conn.close()
        self.assertEqual(turn_n, 11)


if __name__ == "__main__":
    unittest.main()
