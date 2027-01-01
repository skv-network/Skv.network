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

    def test_straight_save_counts_a_missing_tag(self):
        tmp = tempfile.mkdtemp()
        import app.shelves as shelves
        old = shelves.BASE_DIR
        shelves.BASE_DIR = tmp
        shelves._ready.clear()
        os.environ.pop("SKV_CTX_CANARY", None)
        try:
            shelves.connect("u-canary").close()
            CC.issue("u-canary", "agent", "sess")
            first = {"saved": True, "seal": "#1", "_no_step1": True}
            out, detected, light = CC.note_straight_save(first, "u-canary", "agent", "sess", "")
            self.assertTrue(light)
            self.assertTrue(detected)
            self.assertNotIn("_no_step1", out)
            shown = CC.finish(out, "u-canary", "agent", "sess", step1=False, detected=detected, light=light)
            self.assertEqual(shown.get("recovery"), "light")
            self.assertIn("turns", shown.get("recovery_pack") or {})
            second = {"saved": True, "seal": "#2", "_no_step1": True}
            out2, det2, light2 = CC.note_straight_save(second, "u-canary", "agent", "sess", "")
            self.assertTrue(det2)
            self.assertFalse(light2)
            self.assertTrue(out2.get("step_one"))
            matched = {"saved": True, "_no_step1": True}
            tag = CC.issue("u-canary", "agent", "sess")
            out3, det3, light3 = CC.note_straight_save(matched, "u-canary", "agent", "sess", tag)
            self.assertFalse(det3)
            self.assertFalse(light3)
            self.assertNotIn("step_one", out3)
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

            # 3) Light recovery_pack strips l1_material and l2_material and queues them
            CC.issue("u-heavy", "ag", "s1")
            light_in = {
                "saved": True,
                "seal": "#2",
                "l1_material": {"turns": [{"text": "t1"}]},
                "l2_material": {"l1_summaries": [{"text": "s1"}]},
            }
            light_out = CC.finish(light_in, "u-heavy", "ag", "s1", step1=False, detected=True, light=True)
            self.assertEqual(light_out.get("recovery"), "light")
            self.assertNotIn("l1_material", light_out)
            self.assertNotIn("l2_material", light_out)
            self.assertIn("l1", light_out.get("heavy_queued") or [])
            self.assertIn("l2", light_out.get("heavy_queued") or [])

            # 4) Straight-save full step_one_context strips l1/l2_material, duty_now, facts, memory, cubes
            CC.observe("u-heavy", "ag", "s1", "")  # miss 1
            full_in = {
                "saved": True,
                "seal": "#3",
                "_no_step1": True,
                "l1_material": {"turns": [{"text": "t1"}]},
                "l2_material": {"l1_summaries": [{"text": "s1"}]},
                "duty_now": {"kind": "l1", "do": "write L1"},
                "facts": [{"ev": "e1", "fact": "f1"}],
                "memory": {"hits": [{"id": "e1"}]},
                "cubes": [{"id": "c1"}],
            }
            full_out, det, light = CC.note_straight_save(full_in, "u-heavy", "ag", "s1", "")
            self.assertTrue(det)
            self.assertFalse(light)
            self.assertIn("step_one_context", full_out)
            for forbidden in ("l1_material", "l2_material", "duty_now", "facts", "memory", "cubes", "profile", "board"):
                self.assertNotIn(forbidden, full_out)
            self.assertIn("l1", full_out.get("heavy_queued") or [])
            self.assertIn("l2", full_out.get("heavy_queued") or [])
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

    def test_multiturn_step1_tag_miss_and_combined_skip_cadence(self):
        tmp = tempfile.mkdtemp()
        import app.shelves as shelves
        old_base = shelves.BASE_DIR
        shelves.BASE_DIR = tmp
        shelves._ready.clear()
        os.environ.pop("SKV_CTX_CANARY", None)
        try:
            shelves.connect("u-cad").close()
            # 1) Step-1 ctx_tag misses 1..12: full only on 2, 7, 12 (never every turn)
            CC.issue("u-cad", "ag1", "s1")
            kinds = []
            for _ in range(12):
                k = CC.observe_pack("u-cad", "ag1", "s1", "")
                kinds.append(k)
                # Simulated step-1 finish with restart=False (tag-miss, not explicit compaction)
                CC.finish({"mode": "context", "step_one": k == "full"}, "u-cad", "ag1", "s1",
                          step1=True, detected=True, light=(k == "light"), restart=False)
            self.assertEqual(
                kinds,
                ["light", "full", "light", "light", "light", "light", "full", "light", "light", "light", "light", "full"],
            )

            # 2) Combined skip-streak + ctx_tag-miss across 12 straight saves: no back-to-back fulls
            reset_step1_skip_streak("ag2", "s2", uid="u-cad")
            CC.issue("u-cad", "ag2", "s2")
            combo = []
            for i in range(1, 13):
                row = {"saved": True, "seal": "#%d" % i}
                mark_skipped_step1(row, had_first=False, has_draft=True, agent="ag2", session="s2", uid="u-cad")
                out, det, light = CC.note_straight_save(row, "u-cad", "ag2", "s2", "")
                combo.append("full" if out.get("step_one") else ("light" if light else ""))
            self.assertEqual(
                combo,
                ["light", "full", "light", "light", "light", "light", "full", "light", "light", "light", "light", "full"],
            )
            for a, b in zip(combo, combo[1:]):
                self.assertFalse(a == "full" and b == "full", "back-to-back full packs: %r" % (combo,))

            # 3) SKV_CTX_CANARY=0 still attaches light recovery_pack when skip streak >= 3 withholds seal
            os.environ["SKV_CTX_CANARY"] = "0"
            reset_step1_skip_streak("ag3", "s3", uid="u-cad")
            for i in range(1, 4):
                row = {"saved": True, "seal": "#%d" % i}
                mark_skipped_step1(row, had_first=False, has_draft=True, agent="ag3", session="s3", uid="u-cad")
            out_off, det_off, light_off = CC.note_straight_save(row, "u-cad", "ag3", "s3", "")
            self.assertTrue(out_off.get("seal_withheld"))
            self.assertTrue(light_off)
            fin_off = CC.finish(out_off, "u-cad", "ag3", "s3", step1=False, detected=det_off, light=light_off)
            self.assertEqual(fin_off.get("recovery"), "light")
            self.assertIn("turns", fin_off.get("recovery_pack") or {})
            self.assertNotIn("ctx_tag", fin_off)
        finally:
            os.environ.pop("SKV_CTX_CANARY", None)
            shelves.BASE_DIR = old_base
            shelves._ready.clear()


if __name__ == "__main__":
    unittest.main()
