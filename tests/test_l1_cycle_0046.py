"""L1 cycle: raw window on the save, no Stage-1 echo, step-2 tag miss, skip escalation."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

from app import ctx_canary as CC
from app import duty_close as DC
from app import duty_now as DN
from app import summary_package as SP
from app.turn_layer import STEP1_SKIPPED, mark_skipped_step1, reset_step1_skip_streak


def _events(path, n, raw_for):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE event_metadata (event_id TEXT, time_str TEXT, essence TEXT, raw_dialogue TEXT)"
    )
    conn.execute(
        "CREATE TABLE summary_l1 (session_id TEXT, user_id TEXT, topic TEXT, summary_text TEXT, "
        "message_count INT, created_at TEXT, from_rowid INT, to_rowid INT)"
    )
    for i in range(1, n + 1):
        conn.execute(
            "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue) VALUES (?,?,?,?)",
            ("u::ev_%02d" % i, "2026-12-20 10:%02d" % i, "ess %d" % i, raw_for(i)),
        )
    conn.commit()
    return conn


class L1Material(unittest.TestCase):
    def test_settle_does_not_publish_the_stage_echo(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            resp = {"summary_due": {"l1": DC.l1_due_line(2), "l1_pending": 2}, "duties": []}
            DC.settle(resp, {"draft_summary": "Stage echo of this answer.", "recap": []}, path, "u", "s", 1)
            self.assertNotIn("l1_draft", resp)
        finally:
            os.remove(path)

    def test_save_keeps_raw_turns_prev_l1_and_letter(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        conn = _events(path, 12, lambda i: "User: Q%02d raw\nAssistant: A%02d raw" % (i, i))
        try:
            conn.execute(
                "INSERT INTO summary_l1 (session_id, topic, summary_text, created_at, from_rowid, to_rowid) "
                "VALUES (?,?,?,?,?,?)",
                ("s0", "prior", "Previous L1 said the port stays 8000.", "2026-12-19", 1, 2),
            )
            conn.commit()
            pkg = SP.build_l1_package(conn, user_id="u-l1")
            pkg["prev_letter"] = {"points": [{"text": "LETTER_KEEP", "status": "open"}]}
            due = {
                "l1": "L1 fresh",
                "l1_pending": pkg["pending_total"],
                "l1_source_event_ids": ",".join(pkg["source_event_ids"]),
                "l1_package": pkg,
            }
            state = {"miss": {}, "turn": 1, "urgent_turn": 0, "l1_backlog_at": 1}
            out = DN.apply(
                {"saved": True, "seal": "#1", "summary_due": due, "l1_draft": "Stage 1: not the window"},
                {"state": state, "second_turn": True, "message": "save"},
            )
            self.assertNotIn("l1_draft", out)
            self.assertNotIn("duty_now", out)
            mat = out.get("l1_material") or {}
            self.assertIn("Q03 raw", mat["turns"][0]["text"])
            self.assertIn("port stays 8000", str(mat.get("prev_l1")))
            self.assertEqual(mat["letter"]["points"][0]["text"], "LETTER_KEEP")
        finally:
            conn.close()
            os.remove(path)

    def test_debt_material_follows_the_five_turn_slot(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        conn = _events(path, 20, lambda i: "User: Q%02d whole\nAssistant: A%02d whole" % (i, i))
        try:
            pkg = SP.build_l1_package(conn, user_id="u-l1")
            due = {
                "l1": "L1 backlog",
                "l1_pending": pkg["pending_total"],
                "l1_source_event_ids": ",".join(pkg["source_event_ids"]),
                "l1_package": pkg,
            }
            state = {"miss": {}, "turn": 0, "urgent_turn": 0}
            seen = []
            for n in range(1, 7):
                out = DN.apply(
                    {"saved": True, "seal": "#1", "summary_due": __import__("json").loads(__import__("json").dumps(due))},
                    {"state": state, "message": "tick %d" % n},
                )
                mat = out.get("l1_material") or {}
                seen.append(bool(mat.get("turns")))
                if mat.get("turns"):
                    self.assertIn("Q01 whole", mat["turns"][0]["text"])
            self.assertEqual(seen, [True, False, False, False, False, True])
            held = DN.apply(
                {"saved": True, "seal": "#1", "summary_due": __import__("json").loads(__import__("json").dumps(due))},
                {"state": state, "second_turn": True, "message": "same slot"},
            )
            self.assertTrue((held.get("l1_material") or {}).get("turns"))
        finally:
            conn.close()
            os.remove(path)


class SkipAndTag(unittest.TestCase):
    def test_warned_skip_asks_for_a_pack(self):
        reset_step1_skip_streak("unit", "esc")
        for _ in range(2):
            row = {"saved": True, "seal": "#1"}
            mark_skipped_step1(row, had_first=False, has_draft=True, agent="unit", session="esc")
            self.assertNotIn("step1_recovery", row)
        third = {"saved": True, "seal": "#3"}
        mark_skipped_step1(third, had_first=False, has_draft=True, agent="unit", session="esc")
        self.assertEqual(third["step1_skipped"], STEP1_SKIPPED)
        self.assertEqual(third["step1_recovery"], "light")
        self.assertTrue(third["_no_step1"])
        for n in range(4, 6):
            row = {"saved": True, "seal": "#%d" % n}
            mark_skipped_step1(row, had_first=False, has_draft=True, agent="unit", session="esc")
            self.assertEqual(row["step1_recovery"], "light")
        sixth = {"saved": True, "seal": "#6"}
        mark_skipped_step1(sixth, had_first=False, has_draft=True, agent="unit", session="esc")
        self.assertEqual(sixth["step1_recovery"], "full")

    def test_audit_failure_recovery_attaches_step_one_and_preserves_seal(self):
        tmp = tempfile.mkdtemp()
        import app.shelves as shelves
        old = shelves.BASE_DIR
        shelves.BASE_DIR = tmp
        shelves._ready.clear()
        os.environ.pop("SKV_CTX_CANARY", None)
        try:
            shelves.connect("u-canary").close()
            resp = {"saved": True, "seal": "🔐 SKV | #1·ab12 | [2 STEPS ✓] [SAVED ✓]"}
            out = CC.apply_audit_failure(resp, "u-canary", "agent", "sess")
            self.assertTrue(out.get("step_one"))
            self.assertTrue(out.get("compaction_detected"))
            self.assertTrue(out.get("compaction_restart"))
            self.assertTrue(out.get("audit_failed"))
            self.assertEqual(out.get("seal"), "🔐 SKV | #1·ab12 | [2 STEPS ✓] [SAVED ✓]")
            self.assertIsInstance(out.get("step_one_context"), dict)
            shown = CC.finish(out, "u-canary", "agent", "sess", step1=False, detected=True, light=False)
            self.assertNotIn("ctx_tag", shown)
        finally:
            shelves.BASE_DIR = old
            shelves._ready.clear()


class L1PipelineIntegration(unittest.TestCase):
    """End-to-end turn_pack.finish -> duty_now.apply, heavy exclusivity, and multi-turn cadences."""

    def _l1_due(self, conn, user_id="u-pipe"):
        pkg = SP.build_l1_package(conn, user_id=user_id)
        return {
            "l1": "L1 due",
            "l1_pending": pkg["pending_total"],
            "l1_source_event_ids": ",".join(pkg["source_event_ids"]),
            "l1_package": pkg,
        }

    def _l2_due(self):
        pkg = {
            "source_l1_ids": ["l1:1", "l1:2"],
            "l1_summaries": [{"id": "l1:1", "text": "first L1"}, {"id": "l1:2", "text": "second L1"}],
            "prev_l2": {"id": "l2:0", "text": "earlier L2"},
            "instruction": "Write L2",
        }
        return {
            "l2": "L2 due",
            "l2_pending": 12,
            "l2_source_l1_ids": "l1:1,l1:2",
            "l2_package": pkg,
        }

    def test_finish_then_duty_apply_delivers_l1_and_l2_material_on_step2(self):
        from app.turn_pack import core as TPC

        fd_ev, ev_path = tempfile.mkstemp(suffix=".db")
        os.close(fd_ev)
        fd_tp, tp_path = tempfile.mkstemp(suffix=".db")
        os.close(fd_tp)
        conn = _events(ev_path, 12, lambda i: "User: Q%02d\nAssistant: A%02d" % (i, i))
        try:
            # Seed turn 1 (step 1) so turn 2 is a normal cycle slot (not heavy 8/9/10).
            r1 = {"mode": "context", "facts": [], "duties": []}
            TPC.finish(r1, {"db": tp_path, "user": "u-pipe", "session": "s-pipe", "message": "m1"})

            # Real step-2 save with L1 due: turn_pack.finish -> duty_now.apply(second_turn=True)
            due_l1 = self._l1_due(conn)
            r2 = {"saved": True, "seal": "#2", "summary_due": due_l1, "duties": []}
            TPC.finish(r2, {
                "db": tp_path, "user": "u-pipe", "session": "s-pipe",
                "message": "m1", "answer": "done", "second_turn": True,
            })
            state = {"miss": {}, "turn": 1, "urgent_turn": 0}
            out_l1 = DN.apply(r2, {"state": state, "pack_db": tp_path, "user": "u-pipe", "session": "s-pipe", "second_turn": True})
            self.assertNotIn("summary_due", out_l1)
            self.assertNotIn("duty_now", out_l1)
            self.assertIn("l1_material", out_l1)
            self.assertGreaterEqual(len(out_l1["l1_material"]["turns"]), 10)

            # Real step-2 save with L2 due: turn_pack.finish -> duty_now.apply(second_turn=True)
            r2_l2 = {"saved": True, "seal": "#3", "summary_due": self._l2_due(), "duties": []}
            TPC.finish(r2_l2, {
                "db": tp_path, "user": "u-pipe", "session": "s-pipe",
                "message": "m2", "answer": "done2", "second_turn": True,
            })
            out_l2 = DN.apply(r2_l2, {"state": state, "pack_db": tp_path, "user": "u-pipe", "session": "s-pipe", "second_turn": True})
            self.assertNotIn("summary_due", out_l2)
            self.assertNotIn("duty_now", out_l2)
            self.assertIn("l2_material", out_l2)
            self.assertEqual(out_l2["l2_material"]["l1_summaries"][0]["text"], "first L1")
        finally:
            conn.close()
            os.remove(ev_path)
            os.remove(tp_path)

    def test_accepted_l1_on_step2_does_not_reemit_backlog_same_turn(self):
        fd_ev, ev_path = tempfile.mkstemp(suffix=".db")
        os.close(fd_ev)
        conn = _events(ev_path, 25, lambda i: "User: B%02d\nAssistant: C%02d" % (i, i))
        try:
            due = self._l1_due(conn)
            state = {"miss": {"l1": 1}, "turn": 3, "urgent_turn": 0}
            resp = {"saved": True, "seal": "#3", "_summary_posted": True, "summary_due": due}
            tok = DN.set_request(l1_summary="Stage 1: summarized the oldest batch cleanly.")
            try:
                out = DN.apply(resp, {"state": state, "second_turn": True, "message": "save"})
            finally:
                DN.reset_request(tok)
            self.assertEqual((out.get("duty_result") or {}).get("status"), "ACCEPTED")
            self.assertNotIn("l1_material", out)
            self.assertEqual(state.get("l1_backlog_at"), 3)
        finally:
            conn.close()
            os.remove(ev_path)

    def test_no_duplicate_raw_material_in_duty_now_draft(self):
        fd_ev, ev_path = tempfile.mkstemp(suffix=".db")
        os.close(fd_ev)
        conn = _events(ev_path, 12, lambda i: "User: D%02d\nAssistant: E%02d" % (i, i))
        try:
            due_l1 = self._l1_due(conn)
            due_l1["l1_package"]["prev_l1"] = {"text": "old L1"}
            due_l1["l1_package"]["prev_letter"] = {"points": [{"text": "keep"}]}
            out1 = DN.apply({"mode": "context", "summary_due": due_l1}, {"state": {"miss": {}, "turn": 0, "urgent_turn": 0}})
            draft1 = (out1.get("duty_now") or {}).get("draft") or {}
            self.assertNotIn("turns", draft1)
            self.assertNotIn("prev_l1", draft1)
            self.assertNotIn("letter", draft1)
            self.assertIn("turns", out1.get("l1_material") or {})
            self.assertIn("prev_l1", out1.get("l1_material") or {})
            self.assertIn("letter", out1.get("l1_material") or {})

            out2 = DN.apply({"mode": "context", "summary_due": self._l2_due()}, {"state": {"miss": {}, "turn": 0, "urgent_turn": 0}})
            draft2 = (out2.get("duty_now") or {}).get("draft") or {}
            self.assertNotIn("l1_summaries", draft2)
            self.assertNotIn("prev_l2", draft2)
            self.assertIn("l1_summaries", out2.get("l2_material") or {})
            self.assertIn("prev_l2", out2.get("l2_material") or {})
        finally:
            conn.close()
            os.remove(ev_path)

    def test_heavy_item_mutual_exclusion_all_paths(self):
        fd_ev, ev_path = tempfile.mkstemp(suffix=".db")
        os.close(fd_ev)
        conn = _events(ev_path, 12, lambda i: "User: H%02d\nAssistant: I%02d" % (i, i))
        tmp = tempfile.mkdtemp()
        import app.shelves as shelves
        old_base = shelves.BASE_DIR
        shelves.BASE_DIR = tmp
        shelves._ready.clear()
        os.environ.pop("SKV_CTX_CANARY", None)
        try:
            shelves.connect("u-heavy").close()
            # 1) Both l1_package and l2_package on step 2 -> only one stays, other queued
            both_due = dict(self._l1_due(conn))
            both_due.update(self._l2_due())
            out_s2 = DN.apply(
                {"saved": True, "seal": "#1", "summary_due": both_due},
                {"state": {"miss": {}, "turn": 1, "urgent_turn": 0}, "second_turn": True},
            )
            self.assertIn("l1_material", out_s2)
            self.assertNotIn("l2_material", out_s2)
            self.assertIn("l2", out_s2.get("heavy_queued") or [])

            # 2) duty_now(profile) alongside l1_material -> profile owns turn, l1 queued
            prof_resp = {
                "mode": "context",
                "summary_due": self._l1_due(conn),
                "profile_duties": [{"id": "pd_1", "kind": "profile", "do": "confirm profile", "ids": ["prof:p_1"]}],
            }
            # Gate profile (miss=4) so pick() selects profile over L1
            out_prof = DN.apply(
                prof_resp,
                {"state": {"miss": {"profile": 4}, "turn": 5, "urgent_turn": 0, "gate_kind": "profile"}},
            )
            self.assertEqual((out_prof.get("duty_now") or {}).get("kind"), "profile")
            self.assertNotIn("l1_material", out_prof)
            self.assertIn("l1", out_prof.get("heavy_queued") or [])

            # 3) Light recovery_pack strips l1_material and l2_material and queues them (without dropping facts)
            light_in = {
                "saved": True,
                "seal": "#2",
                "facts": [{"ev": "e1", "fact": "keep me"}],
                "l1_material": {"turns": [{"text": "t1"}]},
                "l2_material": {"l1_summaries": [{"text": "s1"}]},
            }
            light_out = CC.finish(light_in, "u-heavy", "ag", "s1", step1=False, detected=True, light=True)
            self.assertEqual(light_out.get("recovery"), "light")
            self.assertNotIn("l1_material", light_out)
            self.assertNotIn("l2_material", light_out)
            self.assertIn("facts", light_out)
            self.assertIn("l1", light_out.get("heavy_queued") or [])
            self.assertIn("l2", light_out.get("heavy_queued") or [])

            # 4) Audit failure attaches full step_one_context without withholding seal
            full_in = {
                "saved": True,
                "seal": "#3",
            }
            full_out = CC.apply_audit_failure(full_in, "u-heavy", "ag", "s1")
            self.assertTrue(full_out.get("step_one"))
            self.assertIn("step_one_context", full_out)
            self.assertEqual(full_out.get("seal"), "#3")
        finally:
            conn.close()
            os.remove(ev_path)
            shelves.BASE_DIR = old_base
            shelves._ready.clear()

    def test_backlog_l1_material_does_not_repeat_every_turn_when_outranked(self):
        fd_ev, ev_path = tempfile.mkstemp(suffix=".db")
        os.close(fd_ev)
        conn = _events(ev_path, 20, lambda i: "User: O%02d\nAssistant: P%02d" % (i, i))
        try:
            due = self._l1_due(conn)
            state = {"miss": {"unsealed": 4}, "turn": 0, "urgent_turn": 0, "gate_kind": "unsealed"}
            seen = []
            for n in range(1, 7):
                out = DN.apply(
                    {
                        "mode": "context",
                        "summary_due": __import__("json").loads(__import__("json").dumps(due)),
                        "duties": [{"id": "missed_turns", "kind": "unsealed", "n": 2, "do": "recap missed turns"}],
                    },
                    {"state": state, "message": "tick %d" % n},
                )
                self.assertEqual((out.get("duty_now") or {}).get("kind"), "unsealed")
                seen.append(bool((out.get("l1_material") or {}).get("turns")))
            self.assertEqual(seen, [True, False, False, False, False, True])
        finally:
            conn.close()
            os.remove(ev_path)

    def test_multiturn_step1_audit_cadence_and_canary_off(self):
        tmp = tempfile.mkdtemp()
        import app.shelves as shelves
        old_base = shelves.BASE_DIR
        shelves.BASE_DIR = tmp
        shelves._ready.clear()
        os.environ.pop("SKV_CTX_CANARY", None)
        os.environ["SKV_CTX_AUDIT_EVERY"] = "3"
        try:
            shelves.connect("u-cad").close()
            # Commit 6 turns; audit fires on turns 3 and 6 (cadence=3), always picking 2+ replies back
            audits = []
            for i in range(1, 7):
                picked = CC.pick_audit("u-cad", "ag1", "s1")
                audits.append(bool(picked))
                if picked:
                    self.assertLessEqual(picked["seq"], i - 2)
                CC.record_commit(
                    "u-cad", "ag1", "s1", seal_n=100 + i, base_ref="m%d" % i,
                    preview="turn %d" % i, nonce="%08x" % i, audited=bool(picked),
                )
            self.assertEqual(audits, [False, False, True, False, False, True])

            # SKV_CTX_CANARY=0 disables audit and never emits ctx_tag
            os.environ["SKV_CTX_CANARY"] = "0"
            self.assertIsNone(CC.pick_audit("u-cad", "ag1", "s1"))
            fin_off = CC.finish({"saved": True}, "u-cad", "ag1", "s1", step1=False, detected=False, light=False)
            self.assertNotIn("ctx_tag", fin_off)
        finally:
            os.environ.pop("SKV_CTX_CANARY", None)
            os.environ.pop("SKV_CTX_AUDIT_EVERY", None)
            shelves.BASE_DIR = old_base
            shelves._ready.clear()


if __name__ == "__main__":
    unittest.main()
