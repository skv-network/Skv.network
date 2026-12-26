"""Targeted regression tests for the 5 SKV UX/ergonomics polish fixes."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (os.path.join(ROOT, "src"), os.path.join(ROOT, "mcp")):
    if p not in sys.path:
        sys.path.insert(0, p)

from app import board as BD
from app import housekeeping as HK
from app import profile as PF
from app import turn_context as TC
from app import turn_layer as TL
from app.mcp_public_tools import VISIBLE as PUBLIC_VISIBLE
from app.routers.v7.models import SearchRequest
from app.turn_pack import steps as TP_STEPS


class TestFix1MemorySearchEventId(unittest.TestCase):
    def test_public_mcp_tool_count_stays_16(self):
        self.assertEqual(len(PUBLIC_VISIBLE), 16)
        self.assertIn("memory_search", PUBLIC_VISIBLE)
        self.assertNotIn("memory_get", PUBLIC_VISIBLE)

    def test_rest_search_request_accepts_event_id_and_radius(self):
        req = SearchRequest(user_id="u@example.com", event_id="ev:remember_12345", radius=1)
        self.assertEqual(req.event_id, "ev:remember_12345")
        self.assertEqual(req.radius, 1)
        # Verify memory_search_ep handles event_id -> get_event_detail with radius
        ep_src = open(os.path.join(ROOT, "src/app/routers/v7/memory_search_ep.py"), encoding="utf-8").read()
        self.assertIn('getattr(req, "event_id", None)', ep_src)
        self.assertIn("get_event_detail", ep_src)
        self.assertIn('"mode": "event_lookup"', ep_src)

    def test_mcp_memory_search_event_id_returns_untrimmed_text(self):
        import tools_memory as TM

        long_text = "MCP FULL EVENT " + ("word " * 250) + "END_SENTINEL"
        captured = {}

        def fake_req(method, path, body=None, params=None):
            captured["method"] = method
            captured["path"] = path
            captured["body"] = body
            return {
                "ok": True,
                "mode": "event_lookup",
                "event_id": "u@example.com::remember_777",
                "ev": "remember_777",
                "time": "2026-12-26 15:00:00",
                "full_text": long_text,
                "results": [{"event_id": "u@example.com::remember_777", "summary": long_text, "full_text": long_text}],
                "neighbours": [{"ev": "remember_776", "text": "before"}],
            }

        with (
            mock.patch.object(TM, "_agent_choice", lambda *a, **kw: None, create=True),
            mock.patch.object(TM, "_room_local", lambda: False, create=True),
            mock.patch.object(TM, "_room_block", lambda *a, **kw: None, create=True),
            mock.patch.object(TM, "_full_eid", lambda eid: "u@example.com::" + eid.replace("ev:", ""), create=True),
            mock.patch.object(TM, "_uid_body", lambda d: dict(d, user_id="u@example.com"), create=True),
            mock.patch.object(TM, "_req", fake_req, create=True),
            mock.patch.object(TM, "_dumps", json.dumps, create=True),
            mock.patch.object(TM, "_sid", lambda eid: eid.split("::")[-1], create=True),
        ):
            raw = TM.memory_search(event_id="ev:remember_777", radius=1)
        out = json.loads(raw)
        self.assertEqual(captured["path"], "/search")
        self.assertEqual(captured["body"]["event_id"], "u@example.com::remember_777")
        self.assertEqual(captured["body"]["radius"], 1)
        self.assertEqual(out["full_text"], long_text)
        self.assertIn("END_SENTINEL", out["full_text"])
        self.assertEqual(len(out["neighbours"]), 1)

    def test_self_check_prompts_use_memory_search_not_memory_get(self):
        for rel in ("mcp/tools_turn.py", "src/app/skv_protocol.py"):
            text = open(os.path.join(ROOT, rel), encoding="utf-8").read()
            self.assertNotIn("memory_get(", text, f"{rel} still mentions memory_get(")
            self.assertIn("memory_search(event_id=", text, f"{rel} should suggest memory_search(event_id=...)")


class TestFix2ProfileCandidateHardening(unittest.TestCase):
    def test_skips_role_and_system_prompts(self):
        prompts = [
            "You are a senior distributed-systems architect. Always prefer deterministic state machines and never skip invariant checks.",
            "Act as a Rust compiler engineer. Never allocate in the hot path.",
            "MANDATORY FIRST STEP: call turn() and always follow the protocol.",
            "=== BLOCK 1 ===\nNever push to main without approval.",
            "You are working on /root/skv-core. Always run targeted pytest only.",
        ]
        for p in prompts:
            self.assertTrue(PF.is_system_or_brief_prompt(p), f"Should detect system/brief prompt: {p[:60]}")
            self.assertTrue(PF.agent_authored_message(p))
            self.assertEqual(PF.detect_signal(p), "")

    def test_skips_multi_paragraph_technical_brief_over_300_chars(self):
        brief = (
            "Goal: harden the sync pipeline in /root/skv-core/src/app/sync.py.\n\n"
            "1. Always validate payload schemas before persistence.\n"
            "2. Never run full-repo pytest on this host; run targeted pytest only.\n"
            "3. Ensure the endpoint returns deterministic JSON with no duplicate keys.\n\n"
            "Deliverables: update implementation and add unit tests covering edge cases."
        )
        self.assertGreater(len(brief), 300)
        self.assertTrue(PF.is_system_or_brief_prompt(brief))
        self.assertEqual(PF.detect_signal(brief), "")

    def test_keeps_real_user_rule_signal(self):
        real_rule = "Всегда отвечай мне коротко по-русски и никогда не пушь в прод без моего OK."
        self.assertFalse(PF.is_system_or_brief_prompt(real_rule))
        self.assertFalse(PF.agent_authored_message(real_rule))
        self.assertTrue(bool(PF.detect_signal(real_rule)))


class TestFix3BoardUnchangedDedup(unittest.TestCase):
    def test_normal_mode_drops_project_view_and_board_dict_when_unchanged(self):
        resp = {
            "layer_mode": "normal",
            "board_unchanged": True,
            "board_version": "abc12345",
            "active_project": "skv",
            "project_folder": "skv (SKV Network) | open:5 tasks, 2 notes",
            "board": {"project": "skv", "lines": ["[task T1] doing: work"]},
            "project_view": {"project": "skv", "lines": ["[task T1] doing: work"]},
        }
        TL.polish_json(resp)
        self.assertNotIn("board", resp)
        self.assertNotIn("project_view", resp)
        self.assertEqual(resp["board_version"], "abc12345")
        self.assertEqual(resp["project_folder"], "skv (SKV Network) | open:5 tasks, 2 notes")
        self.assertTrue(resp["board_unchanged"])

    def test_step_one_keeps_board_and_project_view_even_if_unchanged(self):
        resp = {
            "step_one": True,
            "layer_mode": "step_one",
            "board_unchanged": True,
            "board": {"project": "skv", "lines": ["[task T1] doing: work"]},
            "project_view": {"project": "skv", "lines": ["[task T1] doing: work"]},
        }
        TL.polish_json(resp)
        self.assertIn("board", resp)
        self.assertIn("project_view", resp)


class TestFix4ActionableHousekeepingPrompt(unittest.TestCase):
    def test_housekeeping_includes_stale_notes_open_count_and_exact_ops(self):
        from app import shelves as SH

        with tempfile.TemporaryDirectory() as td:
            uid = "hk_polish@example.com"
            old_base = SH.BASE_DIR
            SH.BASE_DIR = td
            try:
                BD.act(uid, action="add", kind="folder", project="skv", title="SKV")
                titles = [
                    "Nginx reverse proxy timeout tuning",
                    "Docker volume backup rotation policy",
                    "Postgres index vacuum schedule",
                    "Telegram webhook retry queue limits",
                    "Graphify nightly rebuild cron job",
                    "Vault rotation audit log retention",
                    "Redis cache eviction metrics check",
                    "SSH bastion firewall rules review",
                ]
                note_ids = []
                for title in titles:
                    r = BD.act(uid, action="add", kind="note", project="skv", title=title)
                    note_ids.append(r["id"])
                # Backdate notes to 10+ days ago (> 7d)
                db_p = os.path.join(td, uid.replace("@", "").replace(".", "") + ".db")
                conn = sqlite3.connect(db_p)
                try:
                    conn.execute(
                        "UPDATE board_items SET created_at='2026-12-10 10:00:00', updated_at='2026-12-10 10:00:00' WHERE kind='note'"
                    )
                    conn.commit()
                finally:
                    conn.close()

                duty = HK.evaluate(uid, active_project="skv", now="2026-12-27 00:00:00")
                self.assertIsNotNone(duty)
                self.assertEqual(duty["open_notes_active"], 8)
                self.assertIn("open_notes=8/10", duty["summary"])
                self.assertTrue(any(nid in duty["summary"] for nid in note_ids))
                self.assertIn('board(action="cleanup", ops=[{"op":"done|cancel|park|remove|merge|move"', duty["do"])

                # Also verify steps.py formats actionable guidance line (not bare ops=[...])
                gline = TP_STEPS._step_close_action("housekeeping", "housekeeping", duty, 0, {"duties": [duty]})
                self.assertIn("open_notes=8/10", gline)
                self.assertIn("stale:", gline)
                self.assertIn('"op":"done|cancel|park|remove"', gline)
                self.assertNotIn("ops=[...]", gline)
            finally:
                SH.BASE_DIR = old_base


class TestFix5CriticalRelevanceFloor(unittest.TestCase):
    def test_unrelated_old_critical_vpn_does_not_hit_m1_on_skv_ux_query(self):
        hits = [
            {
                "event_id": "u::remember_vpn",
                "layer": "critical",
                "source": "critical",
                "score": 0.55,
                "summary": "[critical] VPN link https://vpn.old.example/client config for router",
                "time": "2026-08-01 10:00:00",
            },
            {
                "event_id": "u::remember_ux",
                "layer": "event",
                "source": "personal",
                "score": 0.62,
                "summary": "Discussed SKV UX rough edges: memory_search, housekeeping, board dedup",
                "time": "2026-12-26 20:00:00",
            },
        ]
        # Short acronym query ("SKV UX?") previously had empty content_words()!
        ranked = TC.rank(hits, "SKV UX?", echo_ids=set(), multi=False, limit=5)
        self.assertEqual(ranked[0]["event_id"], "u::remember_ux")
        self.assertEqual(ranked[1]["event_id"], "u::remember_vpn")
        self.assertNotEqual(ranked[1]["layer"], "critical")

    def test_relevant_critical_still_boosts_on_matching_query(self):
        hits = [
            {
                "event_id": "u::remember_vpn",
                "layer": "critical",
                "source": "critical",
                "score": 0.55,
                "summary": "[critical] VPN link https://vpn.old.example/client config for router",
                "time": "2026-08-01 10:00:00",
            },
            {
                "event_id": "u::remember_other",
                "layer": "event",
                "source": "personal",
                "score": 0.50,
                "summary": "Random note about coffee machine",
                "time": "2026-12-26 20:00:00",
            },
        ]
        ranked = TC.rank(hits, "VPN router link?", echo_ids=set(), multi=False, limit=5)
        self.assertEqual(ranked[0]["event_id"], "u::remember_vpn")
        self.assertEqual(ranked[0]["layer"], "critical")


class TestB1EventIdCrossTenantAndWildcard(unittest.TestCase):
    def test_event_id_guard_rejects_foreign_403_and_wildcard_422(self):
        from pathlib import Path
        from app.event_id_guard import validate_event_id

        # Foreign event_id with wildcard -> PermissionError (mapped to HTTP 403)
        with self.assertRaises(PermissionError):
            validate_event_id("victim@x.com::%", "attacker@x.com")

        # Foreign event_id without wildcard -> PermissionError (HTTP 403)
        with self.assertRaises(PermissionError):
            validate_event_id("victim@x.com::remember_123", "attacker@x.com")

        # Bare wildcard '%' -> ValueError (mapped to HTTP 422)
        with self.assertRaises(ValueError):
            validate_event_id("%", "attacker@x.com")

        # Own prefix with wildcard '%' -> ValueError (HTTP 422)
        with self.assertRaises(ValueError):
            validate_event_id("attacker@x.com::%", "attacker@x.com")

        # Valid own event_id (bare or prefixed or ev:-prefixed) -> canonical owner::tail
        self.assertEqual(validate_event_id("remember_123", "u@x.com"), "u@x.com::remember_123")
        self.assertEqual(validate_event_id("ev:remember_123", "u@x.com"), "u@x.com::remember_123")
        self.assertEqual(validate_event_id("u@x.com::remember_123", "u@x.com"), "u@x.com::remember_123")

        # Verify both memory_search_ep.py and v7_memory.py wire validate_event_id -> 403 / 422
        root = Path(__file__).resolve().parents[1]
        for rel in ("src/app/routers/v7/memory_search_ep.py", "src/app/routers/v7_memory.py"):
            src = (root / rel).read_text(encoding="utf-8")
            self.assertIn("validate_event_id", src, f"{rel} missing validate_event_id")
            self.assertIn("status_code=403", src, f"{rel} missing 403 mapping")
            self.assertIn("status_code=422", src, f"{rel} missing 422 mapping")


if __name__ == "__main__":
    unittest.main()
