"""Unit tests for server-decided worker turn mode (REST + MCP parity)."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

if "httpx" not in sys.modules:
    try:
        import httpx  # noqa: F401
    except ImportError:
        sys.modules["httpx"] = types.SimpleNamespace(
            Client=object, request=lambda *a, **kw: None, Timeout=lambda *a, **kw: None
        )

from app import board as BD
from app import ctx_lists as CL
from app import profile as PF
from app import rest_turn as RT
from app import search_line as SL
from app import turn_layer as TL
from app import worker_turn as WT
from app.room import identity as RID
from app.room import schema as RS


def _make_account_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    RS.ensure(conn)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS event_metadata (
            event_id TEXT PRIMARY KEY,
            time_str TEXT,
            essence TEXT,
            raw_dialogue TEXT,
            topics_json TEXT DEFAULT '[]',
            kind TEXT DEFAULT 'dialogue',
            source TEXT DEFAULT '',
            project TEXT DEFAULT '',
            turn_mode TEXT DEFAULT '',
            actor_agent_id TEXT DEFAULT '',
            chain_id TEXT DEFAULT '',
            msg_ref TEXT DEFAULT '',
            status TEXT DEFAULT '',
            gist TEXT DEFAULT '',
            important INTEGER DEFAULT 0
        )"""
    )
    conn.commit()
    return conn


class TestWorkerAuthAndRegistry(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.td.name, "u1.db")
        self.conn = _make_account_db(self.db_path)

    def tearDown(self):
        self.conn.close()
        self.td.cleanup()

    def test_anti_spoofing_and_token_rotation(self):
        # 1. Self-declared role="coder" does NOT enable worker mode.
        coder = RID.identify(
            self.conn, "k1", "ch1", "grok-build", role="coder", session_id="mcp"
        )
        info = {"user_id": "u1", "key_id": "k1", "chain_id": "ch1"}
        res = WT.resolve_worker(agent_token=coder["agent_token"], info=info, conn=self.conn)
        self.assertFalse(res["is_worker"])
        self.assertEqual(res["turn_mode"], "full")

        # 2. Owner flips grok-build to worker.
        upd = WT.set_agent_turn_mode(
            self.conn, "grok-build", "worker", key_id="k1", chain_id="ch1"
        )
        self.assertTrue(upd["ok"])
        self.assertEqual(upd["turn_mode"], "worker")

        res_w = WT.resolve_worker(agent_token=coder["agent_token"], info=info, conn=self.conn)
        self.assertTrue(res_w["is_worker"])
        self.assertEqual(res_w["actor_id"], "grok-build")
        self.assertEqual(res_w["turn_mode"], "worker")

        # 3. Missing agent_token on same session_id="mcp" within 30 min MUST stay 'full'.
        res_empty = WT.resolve_worker(agent_token="", info=info, conn=self.conn)
        self.assertFalse(res_empty["is_worker"])
        self.assertEqual(res_empty["turn_mode"], "full")

        # 4. Invalid agent_token MUST stay 'full'.
        res_bad = WT.resolve_worker(agent_token="bad-token-xyz", info=info, conn=self.conn)
        self.assertFalse(res_bad["is_worker"])

        # 5. Token rotation via identify() preserves owner-set turn_mode='worker'.
        rot = RID.identify(
            self.conn,
            "k1",
            "ch1",
            "grok-build",
            role="assistant",
            session_id="mcp2",
            agent_token=coder["agent_token"],
        )
        res_rot = WT.resolve_worker(agent_token=rot["agent_token"], info=info, conn=self.conn)
        self.assertTrue(res_rot["is_worker"])
        self.assertEqual(res_rot["turn_mode"], "worker")

        # 6. SKV_WORKER_AGENTS bootstrap env works for a valid agent_token.
        other = RID.identify(self.conn, "k1", "ch1", "gemini", role="assistant", session_id="s2")
        self.assertFalse(
            WT.resolve_worker(agent_token=other["agent_token"], info=info, conn=self.conn)["is_worker"]
        )
        with patch.dict(os.environ, {"SKV_WORKER_AGENTS": "u1:gemini"}):
            res_env = WT.resolve_worker(agent_token=other["agent_token"], info=info, conn=self.conn)
            self.assertTrue(res_env["is_worker"])
            self.assertEqual(res_env["actor_id"], "gemini")

        # 7. Read-only SQLite connection (e.g. MCP _udb() fallback) still resolves worker mode.
        ro_conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            res_ro = WT.resolve_worker(agent_token=rot["agent_token"], info=info, conn=ro_conn)
            self.assertTrue(res_ro["is_worker"])
            self.assertEqual(res_ro["actor_id"], "grok-build")
        finally:
            ro_conn.close()

    def test_owner_only_mode_endpoint_blocks_agent_keys(self):
        coder = RID.identify(self.conn, "k1", "ch1", "gemini", role="coder", session_id="mcp")
        self.assertTrue(coder["agent_token"])

        fake_info = {"user_id": "u1", "key_id": "k1", "chain_id": "ch1"}

        def _open(_info):
            return sqlite3.connect(self.db_path)

        # Load room_http either with real FastAPI or minimal stdlib stubs when host Python lacks FastAPI.
        stubs = {}
        try:
            from fastapi import HTTPException as _HTTPExc
            from app.routers import room_http as RHTTP
            has_fastapi = True
        except ModuleNotFoundError:
            has_fastapi = False

            class _HTTPExc(Exception):
                def __init__(self, status_code, detail=""):
                    super().__init__(detail)
                    self.status_code = status_code
                    self.detail = detail

            class _Router:
                def __init__(self, *a, **kw):
                    pass
                def post(self, *a, **kw):
                    return lambda fn: fn
                def get(self, *a, **kw):
                    return lambda fn: fn
                def delete(self, *a, **kw):
                    return lambda fn: fn
                def put(self, *a, **kw):
                    return lambda fn: fn
                def patch(self, *a, **kw):
                    return lambda fn: fn

            class _BaseModel:
                def __init__(self, **kw):
                    for k, v in kw.items():
                        setattr(self, k, v)

            fa_mod = types.ModuleType("fastapi")
            fa_mod.APIRouter = _Router
            fa_mod.Header = lambda default=None: default
            fa_mod.HTTPException = _HTTPExc
            fa_mod.Request = object
            fa_resp = types.ModuleType("fastapi.responses")
            fa_resp.HTMLResponse = object
            fa_resp.JSONResponse = object
            pyd_mod = types.ModuleType("pydantic")
            pyd_mod.BaseModel = _BaseModel
            stubs = {"fastapi": fa_mod, "fastapi.responses": fa_resp, "pydantic": pyd_mod}

        with patch.dict(sys.modules, stubs):
            from app.routers import room_http as RHTTP
            from app.routers import vault_router as VROUTER

            req_agent = types.SimpleNamespace(headers={"authorization": "Bearer sk_agent_123"})
            req_owner = types.SimpleNamespace(headers={"authorization": "Bearer sess_owner_123"})
            body = RHTTP.AgentModeBody(turn_mode="worker")

            # Agent sk_* key -> HTTP 403.
            with patch("app.room.bridge.lookup_key", return_value=fake_info), \
                 patch("app.room.bridge.open_account", side_effect=_open), \
                 patch.object(VROUTER, "_key_kind", return_value="agent"):
                with self.assertRaises(_HTTPExc) as ctx:
                    RHTTP.http_set_agent_mode("gemini", body, req_agent, authorization="Bearer sk_agent_123")
                self.assertEqual(ctx.exception.status_code, 403)

            # Owner session key -> succeeds and persists turn_mode='worker'.
            with patch("app.room.bridge.lookup_key", return_value=fake_info), \
                 patch("app.room.bridge.open_account", side_effect=_open), \
                 patch.object(VROUTER, "_key_kind", return_value="session"):
                res = RHTTP.http_set_agent_mode("gemini", body, req_owner, authorization="Bearer sess_owner_123")
                self.assertTrue(res.get("ok"))
                self.assertEqual(res.get("turn_mode"), "worker")

                # Read-only mode endpoint returns is_worker=True.
                m = RHTTP.http_get_agent_mode(agent_token=coder["agent_token"], authorization="Bearer sk_agent_123")
                self.assertTrue(m.get("is_worker"))
                self.assertEqual(m.get("actor_id"), "gemini")
                self.assertEqual(m.get("turn_mode"), "worker")

            # Clean up stubbed router modules if we injected stubs.
            if not has_fastapi:
                for mod_name in ("app.routers.room_http", "app.routers.vault_router"):
                    sys.modules.pop(mod_name, None)


class TestWorkerHitFilterAndAutoStamp(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.td.name, "u1.db")
        self.conn = _make_account_db(self.db_path)
        w = RID.identify(self.conn, "k1", "", "grok-build", role="coder", session_id="s1")
        WT.set_agent_turn_mode(self.conn, "grok-build", "worker", key_id="k1")
        self.worker_tok = w["agent_token"]

        rows = [
            # (a) personal chat stamped
            ("u1::ev_chat", "2027-01-01 10:00", "dinner plans", "User: what for dinner?\nAssistant: pasta", '["personal"]', "dialogue", "", "chat", "main"),
            # (b) unstamped casual chat
            ("u1::ev_casual", "2027-01-01 10:05", "good morning", "User: good morning!\nAssistant: morning, slept well?", "[]", "dialogue", "", "", "main"),
            # (c) unstamped main-assistant T145 / .py architectural decision
            ("u1::ev_arch", "2027-01-01 10:10", "T145 decision", "User: T145 keep rest_turn.py lean\nAssistant: agreed on rest_turn.py", "[]", "dialogue", "", "", "main"),
            # (d) worker turn
            ("u1::ev_work", "2027-01-01 10:15", "patched schema", "User: update schema\nAssistant: done", "[]", "dialogue", "skv", "work", "grok-build"),
            # (e) email / import excluded
            ("u1::ev_mail", "2027-01-01 10:20", "T145 invoice.py", "User: receipt\nAssistant: ok", '["skv"]', "email", "skv", "work", "main"),
            # (f) lightweight excluded
            ("u1::ev_light", "2027-01-01 10:25", "[lightweight] ok", "User: [lightweight] ok\nAssistant: ok", '["skv"]', "dialogue", "skv", "work", "grok-build"),
        ]
        self.conn.executemany(
            """INSERT INTO event_metadata
               (event_id, time_str, essence, raw_dialogue, topics_json, kind, project, turn_mode, actor_agent_id)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            rows,
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.td.cleanup()

    def test_pre_top_k_and_hit_filtering(self):
        allowed = WT.worker_visible_ids(self.conn, uid="u1", active_project="skv")
        self.assertIn("u1::ev_arch", allowed)
        self.assertIn("u1::ev_work", allowed)
        self.assertNotIn("u1::ev_chat", allowed)
        self.assertNotIn("u1::ev_casual", allowed)
        self.assertNotIn("u1::ev_mail", allowed)
        self.assertNotIn("u1::ev_light", allowed)

        # Pre-top-k SQL clause via search_line.attach_vis
        tok = WT.set_worker({"is_worker": True, "actor_id": "grok-build", "uid": "u1", "chain_id": "", "project": "skv"})
        try:
            clause = SL.attach_vis(self.conn)
            self.assertIn("_skv_worker", clause)
            got = {
                r[0] for r in self.conn.execute(
                    f"SELECT event_id FROM event_metadata WHERE 1=1 {clause}"
                ).fetchall()
            }
            self.assertEqual(got, {"u1::ev_arch", "u1::ev_work"})

            # SKV_CTX_STATUS_RECENT must NOT leak raw recent rows to worker.
            with patch.dict(os.environ, {"SKV_CTX_STATUS_RECENT": "1"}), \
                 patch.object(CL.ctx_label, "is_status", return_value=True), \
                 patch.object(CL.ctx_label, "recent_rows", side_effect=AssertionError("recent_rows must not be called for worker")):
                la, lb = CL.for_turn("u1", "status?", search_fn=lambda q: [])
                self.assertEqual(la, [])
                self.assertEqual(lb, [])
        finally:
            WT.reset_worker(tok)

    def test_auto_stamp_worker_turn(self):
        self.conn.execute(
            "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue, actor_agent_id) VALUES (?,?,?,?,?)",
            ("u1::ev_new", "2027-01-02 01:00", "implement worker mode", "User: task\nAssistant: done", "grok-build"),
        )
        self.conn.commit()
        tok = WT.set_worker({"is_worker": True, "actor_id": "grok-build", "uid": "u1", "chain_id": "", "project": "skv"})
        try:
            stamped = WT.auto_stamp_worker_turn(self.conn, "u1", "u1::ev_new", "grok-build", query="implement worker mode")
            self.assertTrue(stamped)
        finally:
            WT.reset_worker(tok)
        row = self.conn.execute(
            "SELECT turn_mode, project, topics_json FROM event_metadata WHERE event_id='u1::ev_new'"
        ).fetchone()
        self.assertEqual(row[0], "work")
        self.assertEqual(row[1], "skv")
        self.assertIn("skv", json.loads(row[2]))


class TestWorkerBoardAndCodeRules(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        from app import shelves as SH
        self.SH = SH
        self.old_store = SH.BASE_DIR
        SH.BASE_DIR = self.td.name

    def tearDown(self):
        self.SH.BASE_DIR = self.old_store
        self.td.cleanup()

    def test_worker_gets_board_task_map_project_rules_and_note_mutation(self):
        # Seed a project board task + map card + project-scoped profile rule + global profile rule.
        c = BD._conn("u1")
        try:
            c.execute(
                "INSERT INTO board_items (item_id, kind, title, body, status, updated_at, removed, important, project, claimed_by, lease_until) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("T999", "task", "T999: Implement worker turn", "worker turn spec", "doing", "2027-01-02T00:00:00Z", 0, 1, "skv", "gemini", "2099-01-01T00:00:00Z"),
            )
            c.commit()
        finally:
            c.close()
        BD.update_project_map("u1", "skv", "MAP_SKV_CODE: src/app/rest_turn.py, mcp/tools_turn.py")
        with patch.object(PF, "enabled", return_value=True):
            PF.apply("u1", "u1::e0", ops=[
                {"op": "add", "kind": "rule", "scope": "project:skv", "text": "Use Graphify code map first"},
                {"op": "add", "kind": "preference", "scope": "global", "text": "Personal coffee preference"},
            ])
            tok = WT.set_worker({"is_worker": True, "actor_id": "gemini", "uid": "u1", "chain_id": "", "project": "skv"})
            try:
                sl = BD.slice_for("u1", "s1", "skv")
                self.assertEqual(sl.get("active_project"), "skv")
                self.assertIn("MAP_SKV_CODE", str(sl.get("project_map_text") or ""))
                self.assertNotIn("board", sl)  # No full folder_view dump
                self.assertTrue(sl.get("project_profile"))
                joined_rules = "\n".join(sl.get("project_profile") or [])
                self.assertIn("Graphify", joined_rules)
                self.assertNotIn("coffee", joined_rules)
                self.assertTrue(sl.get("code_rules"))

                rel = WT.worker_board_relevant("u1", "work on T999 worker turn")
                self.assertTrue(rel.get("board_relevant"))
                self.assertTrue(any("T999" in str(x.get("title") or x.get("id") or "") for x in rel["board_relevant"]))

                # Note mutation: done T999 still updates the board.
                BD.apply_turn("u1", user_message="finish T999", note="done T999: implemented", draft="done", session_id="s1", actor_id="gemini")
                c2 = BD._conn("u1")
                try:
                    st = c2.execute("SELECT status FROM board_items WHERE item_id='T999'").fetchone()[0]
                finally:
                    c2.close()
                self.assertEqual(st, "done")
            finally:
                WT.reset_worker(tok)


class TestWorkerSealAndRestMcpParity(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.state_db = os.path.join(self.td.name, "rest_state.db")
        self.compact_db = os.path.join(self.td.name, "compact_state_rest.db")
        self.seal_ctr_db = os.path.join(self.td.name, "seal_counter.db")
        self.shown_db = os.path.join(self.td.name, "shown_recent.db")
        from app import shelves as SH
        self.SH = SH
        self.old_store = SH.BASE_DIR
        SH.BASE_DIR = self.td.name

    def tearDown(self):
        self.SH.BASE_DIR = self.old_store
        self.td.cleanup()

    def test_honest_worker_seal_and_skip_withholding(self):
        # Step 1 -> Step 2 with valid nonce, even with l1_pending=25 -> [WORKER] [2 STEPS ✓] [SAVED ✓], no L1/L2 badges.
        etok = TL.bind_echo(turn_nonce="abcd1234", used_ids="e1")
        try:
            judged = TL.judge_seal(
                step1=True, uid="u1", actor="tok", session="s1", issued="e1",
                user_message="fix bug", l1_pending=25, l2_pending=15, has_draft=True,
                worker=True, nonce_ok=True,
            )
            seal = TL.paint_seal(7, "a1b2", judged, half=False)
            self.assertEqual(seal, "🔐 SKV | #007·a1b2 | [WORKER] [2 STEPS ✓] [SAVED ✓]")

            # Missing/wrong nonce -> half seal ·!!!! and [2 STEPS ✗].
            judged_bad = TL.judge_seal(
                step1=True, uid="u1", actor="tok", session="s1", issued="e1",
                user_message="fix bug", l1_pending=25, has_draft=True,
                worker=True, nonce_ok=False,
            )
            seal_bad = TL.paint_seal(7, "a1b2", judged_bad, half=True)
            self.assertEqual(seal_bad, "🔐 SKV | #007·!!!! | [WORKER] [2 STEPS ✗] [SAVED ✓]")
        finally:
            TL.reset_echo(etok)

        # 3 skipped Step 1s withhold seal without attaching step1_recovery.
        wtok = WT.set_worker({"is_worker": True, "actor_id": "gemini", "uid": "u_skip", "chain_id": "", "project": "skv"})
        try:
            TL.reset_step1_skip_streak("tok_skip", "s_skip", uid="u_skip")
            for i in range(1, 4):
                p = {"saved": True, "seal": "🔐 SKV | #001·aaaa | [WORKER] [2 STEPS ✗] [SAVED ✓]"}
                TL.mark_skipped_step1(p, had_first=False, has_draft=True, agent="tok_skip", session="s_skip", uid="u_skip")
                if i < 3:
                    self.assertIsNotNone(p["seal"])
                else:
                    self.assertIsNone(p["seal"])
                    self.assertTrue(p.get("seal_withheld"))
                    self.assertEqual(p.get("step1_skipped"), TL.STEP1_SKIPPED)
                    self.assertNotIn("step1_recovery", p)
        finally:
            WT.reset_worker(wtok)

    def test_rest_worker_two_step_and_fake_cite_revise(self):
        uid = "u_worker_test"
        fake_w = {"is_worker": True, "actor_id": "gemini", "uid": uid, "chain_id": "", "key_id": "k1", "turn_mode": "worker", "project": "skv"}

        def _fake_req(key, method, path, body=None, params=None):
            if path == "/constitution/status":
                return {"installed": True, "installed_by": uid}
            if path == "/remember":
                return {
                    "ok": True,
                    "event_id": f"{uid}::ev_saved_1",
                    "summary_due": {"l1": True, "pending": 25},
                    "housekeeping": {"due": True},
                    "portfolio": {"items": [1, 2]},
                }
            if path == f"/event/{uid}::ev_arch":
                return {"ok": True, "event_id": f"{uid}::ev_arch"}
            if path.startswith("/event/"):
                return {"ok": False, "status": 404, "error": "not found"}
            return {}

        with patch.object(RT, "DB", self.state_db), \
             patch.object(RT, "COMPACT_DB", self.compact_db), \
             patch.object(RT, "SEAL_CTR_DB", self.seal_ctr_db), \
             patch.object(WT, "resolve_worker", return_value=fake_w), \
             patch.object(RT, "_req", side_effect=_fake_req), \
             patch.object(RT, "_lookup_ro", return_value={"user_id": uid, "chain_id": ""}), \
             patch.object(RT, "_board_gate", return_value=None), \
             patch.object(RT, "_turn_hits", return_value=("worker turn", [{"event_id": f"{uid}::ev_arch", "text": "T145 rest_turn.py decision"}])), \
             patch.object(RT, "_board_rel", return_value={"board_relevant": [{"id": "T999", "title": "Worker turn"}]}), \
             patch.object(RT, "_with_room", side_effect=lambda k, r, *a, **kw: r), \
             patch.object(RT, "_stamp_user", side_effect=lambda body, *a, **kw: body), \
             patch.dict(os.environ, {
                 "SKV_MEMORY_V2": "0",
                 "SKV_CTX_V2": "0",
                 "SKV_SHOWN_RECENT_DB": self.shown_db,
                 "SKV_METADATA_DIR": self.td.name,
             }):
            # Step 1
            s1 = RT.turn(
                "sk_test",
                "implement worker turn T999",
                draft="",
                agent_token="tok_gemini",
                msg_ref="m1",
            )
            self.assertEqual(s1.get("mode"), "context")
            self.assertTrue(s1.get("turn_nonce"))
            self.assertLess(len(json.dumps(s1)), 3000)
            for forbidden in (
                "step_one_context", "step_zero", "summary_due", "l1_material",
                "letter_from_past", "housekeeping", "profile", "profile_duties",
                "board", "ctx_tag", "portfolio", "cubes", "self_check",
            ):
                self.assertNotIn(forbidden, s1)

            # Fake citation -> verdict="revise"
            rev = RT.turn(
                "sk_test",
                "implement worker turn T999",
                draft="Done per [ev:fake_1]",
                agent_token="tok_gemini",
                msg_ref="m1-end",
                turn_nonce=s1["turn_nonce"],
            )
            self.assertEqual(rev.get("verdict"), "revise")

            # Valid Step 2 with turn_nonce -> honest [WORKER] seal, lean response.
            s2 = RT.turn(
                "sk_test",
                "implement worker turn T999",
                draft="Implemented worker turn per [ev:ev_arch]",
                agent_token="tok_gemini",
                msg_ref="m1-end",
                turn_nonce=s1["turn_nonce"],
                used_ids="ev_arch",
            )
            self.assertEqual(s2.get("verdict"), "pass")
            self.assertTrue(s2.get("saved"))
            self.assertIn("[WORKER] [2 STEPS ✓] [SAVED ✓]", s2.get("seal") or "")
            self.assertNotIn("[L1+LETTER", s2.get("seal") or "")
            for forbidden in ("summary_due", "housekeeping", "portfolio", "step_one_context", "ctx_tag"):
                self.assertNotIn(forbidden, s2)
        # shown_recent step context must be cleared on turn exit so later callers/tests do not leak state.
        from app import shown_recent as SR
        self.assertEqual(SR._STEP.get(), "")

    def test_mcp_and_rest_exit_shaper_parity(self):
        # Verify shape_worker_response strips identical forbidden keys on both dict (REST) and JSON str (MCP).
        bloated = {
            "mode": "context",
            "facts": [{"event_id": "u1::e1", "text": "T145 rest_turn.py"}],
            "turn_nonce": "abcd1234",
            "board_relevant": [{"id": "T999", "title": "Worker turn"}],
            "active_project": "skv",
            "project_map_text": "MAP_SKV_CODE",
            "project_profile": ["RULE: Use Graphify"],
            "code_rules": list(WT.WORKER_CODE_RULES),
            "step_one_context": {"raw_turns": ["x" * 5000]},
            "step_zero": {"text": "PAGE1"},
            "summary_due": {"l1": True},
            "l1_material": {"rows": [1, 2]},
            "letter_from_past": "hello",
            "housekeeping": {"due": True},
            "profile": "owner global profile",
            "board": {"lines": ["full dump"]},
            "ctx_tag": "9999",
            "cubes": [{"id": "c1"}],
            "self_check": ["check"],
        }
        tok = WT.set_worker({"is_worker": True, "actor_id": "gemini", "uid": "u1", "chain_id": "", "project": "skv"})
        try:
            rest_out = WT.shape_worker_response(dict(bloated))
            mcp_out = json.loads(WT.shape_worker_response(json.dumps(bloated)))
        finally:
            WT.reset_worker(tok)
        self.assertEqual(rest_out, mcp_out)
        self.assertLess(len(json.dumps(rest_out)), 2500)
        for forbidden in (
            "step_one_context", "step_zero", "summary_due", "l1_material",
            "letter_from_past", "housekeeping", "profile", "board",
            "ctx_tag", "cubes", "self_check",
        ):
            self.assertNotIn(forbidden, rest_out)

    def test_mcp_worker_resolution_uses_active_key_and_room_src(self):
        mcp_path = os.path.join(os.path.dirname(__file__), "..", "mcp", "tools_turn.py")
        if not os.path.isfile(mcp_path):
            self.skipTest("mcp/tools_turn.py is not present in this test environment")
        with open(mcp_path, encoding="utf-8") as fh:
            src = fh.read()
        idx_src = src.find('_room_src()')
        idx_imp = src.find('from app import worker_turn as _wt')
        self.assertGreater(idx_src, 0)
        self.assertGreater(idx_imp, 0)
        self.assertIn('globals().get("_active_key")', src)
        self.assertIn("from app.shown_recent import end_step as _end_shown", src)


if __name__ == "__main__":
    unittest.main()
