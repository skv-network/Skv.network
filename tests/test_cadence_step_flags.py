import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "src"))

from app import board, profile as P, project_map as PM, shelves, turn_layer as L


class TestCadenceStepFlags(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_base = shelves.BASE_DIR
        self._old_shared = P.SHARED_DB
        shelves.BASE_DIR = self._tmp.name
        P.SHARED_DB = os.path.join(self._tmp.name, "shared.db")

    def tearDown(self):
        shelves.BASE_DIR = self._old_base
        P.SHARED_DB = self._old_shared
        self._tmp.cleanup()

    def test_cadence_slot_step_zero_vs_restart_vs_cycle(self):
        # step zero (first unseen session) sends all layers
        self.assertEqual(
            L.cadence_slot(1, base_turn=1, step_zero=True, restart=False),
            {"profile": True, "board": True, "project": True, "cycle_turn": 0},
        )
        # step one (compaction restart) resets cycle to 0 without dumping layers
        self.assertEqual(
            L.cadence_slot(5, base_turn=5, step_zero=False, restart=True),
            {"profile": False, "board": False, "project": False, "cycle_turn": 0},
        )
        # even if legacy step_one=True is passed together with restart=True, restart wins
        self.assertEqual(
            L.cadence_slot(5, base_turn=5, step_one=True, restart=True),
            {"profile": False, "board": False, "project": False, "cycle_turn": 0},
        )
        # 10-step cycle after base=5: steps 6..12 lean, 13=profile(8), 14=board(9), 15=project(10)
        for n in range(6, 13):
            sl = L.cadence_slot(n, base_turn=5)
            self.assertFalse(sl["profile"])
            self.assertFalse(sl["board"])
            self.assertFalse(sl["project"])
        self.assertTrue(L.cadence_slot(13, base_turn=5)["profile"])
        self.assertFalse(L.cadence_slot(13, base_turn=5)["board"])
        self.assertTrue(L.cadence_slot(14, base_turn=5)["board"])
        self.assertFalse(L.cadence_slot(14, base_turn=5)["project"])
        self.assertTrue(L.cadence_slot(15, base_turn=5)["project"])
        self.assertFalse(L.cadence_slot(15, base_turn=5)["profile"])

    def test_profile_relevant_turn1_turn2_no_double_count_or_consecutive_full(self):
        uid = "cad_prof_u1"
        P.set_flag(uid, True)
        for i in range(6):
            P.apply(
                uid, f"u::e{i}", "", "",
                [{"op": "add", "kind": "rule", "scope": "global", "text": f"Rule number {i} for cadence testing"}],
                actor_id="agent_a",
            )

        # Step 1 (step zero): Turn 1 sends full profile, Turn 2 does not count or emit profile_full
        r1_t1 = P.relevant(uid, "hello", "", session="s1", actor_id="agent_a", count_turn=True)
        self.assertTrue(r1_t1.get("profile_full"))
        r1_t2 = P.relevant(uid, "hello", "draft reply", session="s1", actor_id="agent_a", count_turn=False)
        self.assertNotIn("profile_full", r1_t2)

        # Steps 2..8 (cycle steps 1..7): neither Turn 1 nor Turn 2 emits profile_full
        for step in range(2, 9):
            rt1 = P.relevant(uid, f"q{step}", "", session="s1", actor_id="agent_a", count_turn=True)
            self.assertNotIn("profile_full", rt1, f"step {step} turn 1 must not emit profile_full")
            rt2 = P.relevant(uid, f"q{step}", f"a{step}", session="s1", actor_id="agent_a", count_turn=False)
            self.assertNotIn("profile_full", rt2, f"step {step} turn 2 must not emit profile_full")

        # Step 9 (cycle step 8): Turn 1 emits profile_full once; Turn 2 does not
        r9_t1 = P.relevant(uid, "q9", "", session="s1", actor_id="agent_a", count_turn=True)
        self.assertTrue(r9_t1.get("profile_full"))
        r9_t2 = P.relevant(uid, "q9", "a9", session="s1", actor_id="agent_a", count_turn=False)
        self.assertNotIn("profile_full", r9_t2)

        # Step 10 (cycle step 9): NOT consecutive profile_full
        r10_t1 = P.relevant(uid, "q10", "", session="s1", actor_id="agent_a", count_turn=True)
        self.assertNotIn("profile_full", r10_t1)

        # Compaction (step one) restarts the 10-step cycle without emitting profile_full
        rc = P.relevant(uid, "after compact", "", session="s1", actor_id="agent_a", compressed=True, count_turn=True)
        self.assertNotIn("profile_full", rc)
        for step in range(1, 8):
            rt1 = P.relevant(uid, f"post{step}", "", session="s1", actor_id="agent_a", count_turn=True)
            self.assertNotIn("profile_full", rt1, f"post-compaction cycle step {step} must be lean")
            P.relevant(uid, f"post{step}", "ans", session="s1", actor_id="agent_a", count_turn=False)
        r_post8 = P.relevant(uid, "post8", "", session="s1", actor_id="agent_a", count_turn=True)
        self.assertTrue(r_post8.get("profile_full"))

    def test_profile_hold_full_not_consumed_by_turn2(self):
        uid = "cad_prof_hold"
        P.set_flag(uid, True)
        P.apply(uid, "u::e1", "", "", [{"op": "add", "kind": "rule", "scope": "global", "text": "Keep hold_full across turn 2"}], actor_id="agent_a")
        P.relevant(uid, "init", "", session="s_hold", actor_id="agent_a", count_turn=True)
        P.mark_hold_full(uid, session="s_hold")

        # Turn 2 must NOT consume hold_full
        r_t2 = P.relevant(uid, "init", "ans", session="s_hold", actor_id="agent_a", count_turn=False)
        self.assertNotIn("profile_full", r_t2)

        # Next Turn 1 delivers the held full profile once
        r_next = P.relevant(uid, "next", "", session="s_hold", actor_id="agent_a", count_turn=True)
        self.assertTrue(r_next.get("profile_full"))

        # Following Turn 1 is lean again
        r_after = P.relevant(uid, "after", "", session="s_hold", actor_id="agent_a", count_turn=True)
        self.assertNotIn("profile_full", r_after)

    def test_board_project_map_text_and_folder_routed_through_cadence_and_on_change(self):
        uid = "cad_board_u1"
        P.set_flag(uid, True)
        board.act(uid, "N1", "add", "Open note", "note", "Body", project="skv", actor_id="agent_a")
        board.update_project_map(uid, "skv", "MAP_SKV_CODE: src/app/board.py", actor_id="agent_a")
        PM.apply_uid(uid, {"cmd": "+node", "kind": "area", "slug": "board", "title": "Board", "summary": "Board layer"}, "skv", actor_id="agent_a")

        # Step zero: attaches board + project_folder + project_map + project_map_text + project_map_skeleton
        s0 = board.slice_for(uid, "sess1", "skv", actor_id="agent_a", count_turn=True)
        self.assertFalse(s0["board_unchanged"])
        self.assertIn("board", s0)
        self.assertIn("project_folder", s0)
        self.assertIn("project_map", s0)
        self.assertIn("project_map_text", s0)
        self.assertIn("project_map_skeleton", s0)

        # Steps 2..9 (cycle steps 1..8): lean, NO project_folder / project_map / project_map_text / project_map_skeleton
        for step in range(2, 10):
            sl = board.slice_for(uid, "sess1", "skv", actor_id="agent_a", count_turn=True)
            self.assertTrue(sl["board_unchanged"])
            for k in ("board", "project_view", "project_folder", "project_map", "project_map_text", "project_map_skeleton"):
                self.assertNotIn(k, sl, f"step {step} must not include {k}")

        # Step 10 (cycle step 9): full board ONLY
        s9 = board.slice_for(uid, "sess1", "skv", actor_id="agent_a", count_turn=True)
        self.assertFalse(s9["board_unchanged"])
        self.assertIn("board", s9)
        for k in ("project_folder", "project_map", "project_map_text", "project_map_skeleton"):
            self.assertNotIn(k, s9)

        # Step 11 (cycle step 10): full project folder + map + map_text + skeleton
        s10 = board.slice_for(uid, "sess1", "skv", actor_id="agent_a", count_turn=True)
        self.assertTrue(s10["board_unchanged"])
        self.assertNotIn("board", s10)
        self.assertIn("project_view", s10)
        self.assertIn("project_folder", s10)
        self.assertIn("project_map", s10)
        self.assertIn("project_map_text", s10)
        self.assertIn("project_map_skeleton", s10)

        # External actor updates project map -> out-of-turn push on next lean step
        board.update_project_map(uid, "skv", "MAP_SKV_CODE: updated by agent_b", actor_id="agent_b")
        s_ext = board.slice_for(uid, "sess1", "skv", actor_id="agent_a", count_turn=True)
        self.assertIn("project_map_text", s_ext)
        self.assertIn("updated by agent_b", s_ext["project_map_text"]["text"])
        self.assertIn("project_folder", s_ext)
        self.assertEqual(s_ext.get("project_changed_by"), "agent_b")

        # Next lean step is lean again
        s_lean = board.slice_for(uid, "sess1", "skv", actor_id="agent_a", count_turn=True)
        self.assertNotIn("project_map_text", s_lean)
        self.assertNotIn("project_folder", s_lean)

    def test_apply_payload_gates_project_map_on_cadence(self):
        uid = "cad_apply_pm"
        PM.apply_uid(uid, {"cmd": "+node", "kind": "area", "slug": "core", "title": "Core", "summary": "Core"}, "skv", actor_id="a")

        # Normal lean turn: project_map and project_map_skeleton are NOT attached
        resp_lean = {"active_project": "skv", "facts": []}
        L.apply_payload(resp_lean, {"user": uid, "first": False, "project_due": False, "cadence_restart": False})
        self.assertNotIn("project_map", resp_lean)
        self.assertNotIn("project_map_skeleton", resp_lean)

        # Cycle step 10 (project_due=True): both attached
        resp_p10 = {"active_project": "skv", "facts": []}
        L.apply_payload(resp_p10, {"user": uid, "first": False, "project_due": True, "cadence_restart": False})
        self.assertIn("project_map", resp_p10)
        self.assertIn("project_map_skeleton", resp_p10)

        # Compaction restart (step one): top-level project_map/skeleton not duplicated outside step_one_context
        resp_comp = {"active_project": "skv", "facts": []}
        L.apply_payload(resp_comp, {"user": uid, "first": False, "step_one": True, "project_due": False, "cadence_restart": True})
        self.assertNotIn("project_map", resp_comp)
        self.assertNotIn("project_map_skeleton", resp_comp)

    def test_second_turn_strip_keys_include_profile_full_and_project_fields(self):
        for k in ("profile_full", "project_folder", "project_view", "project_map", "project_map_text", "project_map_skeleton"):
            self.assertIn(k, L.SECOND_TURN_STRIP_KEYS)


if __name__ == "__main__":
    unittest.main()
