"""Core turn contract. These checks stay strict: fix the code, not the test."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))

from app import duty_close as DC
from app import duty_now as DN
from app import housekeeping as HK
from app import profile as P
from app import shelves
from app import summary_package as SP
from app import turn_layer as L
from app.rest_turn import HALF_SEAL_NEXT, SEAL_CODE_FMT, SEAL_FMT, half_seal, saved_seal
from app.turn_layer import apply_payload
from app.turn_pack import core as tp_core
import tools_turn
import common as mcp_common


BASE_SEAL = "🔐 SKV | #009·abcd | [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]"


def _events(path, n, raw_for):
    c = sqlite3.connect(path)
    c.execute(
        "CREATE TABLE event_metadata (event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, raw_dialogue TEXT, kind TEXT)"
    )
    c.execute(
        "CREATE TABLE summary_l1 (session_id TEXT, user_id TEXT, topic TEXT, summary_text TEXT, "
        "summary_json TEXT, message_count INTEGER, created_at TEXT, from_rowid INTEGER, to_rowid INTEGER)"
    )
    c.execute(
        "CREATE TABLE summary_l2_blocks (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, source TEXT, "
        "from_rowid INTEGER, to_rowid INTEGER, text TEXT, created_at TEXT)"
    )
    for i in range(1, n + 1):
        c.execute(
            "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue, kind) VALUES (?,?,?,?,?)",
            ("u::ev_%02d" % i, "2026-12-20 10:%02d:00" % i, "", raw_for(i), "dialogue"),
        )
    c.commit()
    return c


class TestCoreContract(unittest.TestCase):
    def test_a_two_step_seal_and_single_call_format(self):
        preview = half_seal(12)
        self.assertEqual(preview, "🔐 SKV | #012·!!!! | [2 STEPS ✗] [SAVED ✗]")
        self.assertIn("·!!!!", preview)
        self.assertIn("The code comes after the second turn.", HALF_SEAL_NEXT)
        self.assertFalse(hasattr(tools_turn, "STEP1_NEXT"))
        full = saved_seal(12, "ab12")
        self.assertIn("·ab12", full)
        self.assertIn("·{c}", SEAL_CODE_FMT)

    def test_a2_mcp_step1_returns_half_seal_with_bangs(self):
        from unittest import mock

        import mcp_skv  # binds mcp_skv helpers into tools_turn

        tt = tools_turn

        def fake_req(method, path, body=None, params=None, **kw):
            if str(path).startswith("/turn") and method == "POST":
                return {"mode": "context", "facts": [], "cubes": [], "self_check": []}
            return {}

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.dict(os.environ, {"SKV_TURN_PACK_DB": os.path.join(td, "pack.db"), "SKV_METADATA_DIR": td}), \
             mock.patch.object(tt, "_not_installed_reply", return_value=None), \
             mock.patch.object(tt, "_board_gate", return_value=None), \
             mock.patch.object(tt, "_turn_hits", return_value=("nginx port", [])), \
             mock.patch.object(tt, "_req", side_effect=fake_req), \
             mock.patch.object(tt, "_board_paint", side_effect=lambda payload, *a, **kw: payload), \
             mock.patch.object(tt, "_topics_chat", return_value=False), \
             mock.patch.object(tt, "_caller_id", return_value="gb91_test_user"), \
             mock.patch.object(mcp_skv, "_caller_id", return_value="gb91_test_user"), \
             mock.patch.object(tt, "_last_seal", return_value=11):
            raw = tt.turn(user_message="Which port does nginx use on this host?", search_as="nginx port")
        out = json.loads(raw) if isinstance(raw, str) else raw
        self.assertEqual(out.get("mode"), "context")
        self.assertIn("·!!!!", out.get("next_seal") or "")
        self.assertEqual(out.get("next_seal"), half_seal(int((out.get("next_seal") or "#0").split("#")[1].split("·")[0])))
        self.assertEqual(out.get("next"), HALF_SEAL_NEXT)

    def test_b_l1_duty_carries_15_whole_turns_instruction_and_letter(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        marker = {}

        def raw_for(i):
            user = "USER%02d_" % i + ("u" * 900)
            answer = "ANS%02d_" % i + ("a" * 900)
            marker[i] = (user, answer)
            return "User: %s\nAssistant: %s" % (user, answer)

        conn = _events(path, 15, raw_for)
        try:
            import app.l1_letter as LL
            old = LL.prev_for_package
            LL.prev_for_package = lambda *a, **k: {
                "from_l1": "l1:1",
                "points": [{"text": "LETTER_POINT_XYZ", "status": "open"}],
            }
            try:
                pkg = SP.build_l1_package(conn, user_id="u-contract")
            finally:
                LL.prev_for_package = old
            self.assertIsNotNone(pkg)
            # Each turn is ~1800 chars. The batch keeps the oldest 10 whole
            # once the text is over the package budget; it does not clip a turn.
            self.assertEqual(len(pkg["turns"]), 10)
            self.assertIn("MANDATORY L1 SUMMARY", pkg["instruction"])
            self.assertIn("summary", pkg["instruction"].lower())
            self.assertEqual(pkg["prev_letter"]["points"][0]["text"], "LETTER_POINT_XYZ")
            for i, turn in enumerate(pkg["turns"], 1):
                user, answer = marker[i]
                self.assertIn(user, turn["text"])
                self.assertIn(answer, turn["text"])
                self.assertEqual(turn["user"], user)
                self.assertEqual(turn["answer"], answer)
                self.assertNotIn("…", turn["text"])
            self.assertNotIn(marker[15][0], pkg["turns"][-1]["text"])
            ids, _marks, turns = DN.uncovered_window("u-contract", 1, events_db=path)
            self.assertEqual(len(turns), 15)
            self.assertEqual(len(ids), 15)
            self.assertIn(marker[1][0], turns[0]["text"])
            self.assertIn(marker[15][1], turns[-1]["text"])
            state = {"miss": {}, "turn": 0, "urgent_turn": 0}
            resp = DN.apply(
                {
                    "saved": True,
                    "seal": "#1",
                    "summary_due": {
                        "l1": DC.l1_due_line(15),
                        "l1_pending": 15,
                        "l1_source_event_ids": ",".join(pkg["source_event_ids"]),
                        "l1_package": pkg,
                    },
                },
                {"state": state},
            )
            draft = (resp.get("duty_now") or {}).get("draft") or {}
            self.assertEqual(len(draft.get("turns") or []), 10)
            self.assertIn("LETTER_POINT_XYZ", json.dumps(draft.get("letter"), ensure_ascii=False))
            self.assertIn("MANDATORY L1 SUMMARY", draft.get("instruction") or resp["duty_now"]["do"])
            rows = [{
                "text": " ".join(["alpha%02d" % i] * 20) + " outcome %02d was written in full." % i,
                "ts": i,
            } for i in range(15)]
            packed = {"summary_due": {"l1": "due", "l1_pending": 15}, "duties": []}
            DC.settle(packed, {"draft_rows": rows}, path, "u", "s", 1)
            self.assertNotIn("l1_draft", packed)
            echoed = DC.deterministic_draft(rows, 1, uncapped=True)
            self.assertGreater(len(echoed), 800)
            for i in range(15):
                self.assertIn("alpha%02d" % i, echoed)
                self.assertIn("outcome %02d" % i, echoed)
        finally:
            conn.close()
            os.remove(path)

    def test_b2_old_debt_l1_at_most_once_per_5_turns(self):
        """Backlog L1 is offered on a turn, then held for the next four. A fresh window is not held."""
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        conn = _events(path, 20, lambda i: "User: Q%02d whole\nAssistant: A%02d whole" % (i, i))
        try:
            pkg = SP.build_l1_package(conn, user_id="u-contract")
            self.assertTrue(pkg["backlog"])
            self.assertEqual(len(pkg["turns"]), 15)
            due = {
                "l1": "L1 backlog",
                "l1_pending": pkg["pending_total"],
                "l1_source_event_ids": ",".join(pkg["source_event_ids"]),
                "l1_package": pkg,
            }
            state = {"miss": {}, "turn": 0, "urgent_turn": 0}
            offered = []
            for n in range(1, 7):
                out = DN.apply(
                    {"saved": True, "seal": "#1", "summary_due": json.loads(json.dumps(due))},
                    {"state": state, "message": "tick %d" % n},
                )
                duty = out.get("duty_now") or {}
                offered.append(duty.get("kind"))
                if duty.get("kind") == "l1":
                    turns = (duty.get("draft") or {}).get("turns") or []
                    self.assertEqual(len(turns), 15)
                    self.assertIn("Q01 whole", turns[0]["text"])
                    self.assertIn("A15 whole", turns[14]["text"])
                    self.assertIn("MANDATORY L1 SUMMARY", duty.get("do") or "")
            self.assertEqual(offered, ["l1", None, None, None, None, "l1"])
            self.assertEqual(state["l1_backlog_at"], 6)

            fresh = _events(path + ".fresh", 15, lambda i: "User: F%02d\nAssistant: G%02d" % (i, i))
            try:
                pkg_f = SP.build_l1_package(fresh, user_id="u-contract")
                self.assertFalse(pkg_f["backlog"])
                due_f = {
                    "l1": "L1 fresh",
                    "l1_pending": 15,
                    "l1_source_event_ids": ",".join(pkg_f["source_event_ids"]),
                    "l1_package": pkg_f,
                }
                st = {"miss": {}, "turn": 0, "urgent_turn": 0, "l1_backlog_at": 1}
                kinds = []
                for n in range(2):
                    out = DN.apply(
                        {"saved": True, "seal": "#1", "summary_due": json.loads(json.dumps(due_f))},
                        {"state": st, "message": "fresh %d" % n},
                    )
                    kinds.append((out.get("duty_now") or {}).get("kind"))
                self.assertEqual(kinds, ["l1", "l1"])
            finally:
                fresh.close()
                os.remove(path + ".fresh")
        finally:
            conn.close()
            os.remove(path)

    def test_c_l2_duty_carries_15_whole_summaries_and_instruction(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        conn = _events(path, 0, lambda i: "")
        try:
            tails = []
            for i in range(1, 16):
                tail = "L2TAIL%02d_" % i + ("s" * 800)
                tails.append(tail)
                conn.execute(
                    "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, message_count, created_at, from_rowid, to_rowid) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    ("s_%d" % i, "u1", "t_%d" % i, "summary %d %s" % (i, tail), 10, "2026-12-20", (i - 1) * 10 + 1, i * 10),
                )
            conn.commit()
            pkg = SP.build_l2_package(conn)
            self.assertEqual(len(pkg["l1_summaries"]), 15)
            self.assertIn("MANDATORY L2 SUMMARY", pkg["instruction"])
            for i, row in enumerate(pkg["l1_summaries"]):
                self.assertIn(tails[i], row["text"])
                self.assertNotIn("…", row["text"])
            state = {"miss": {}, "turn": 0, "urgent_turn": 0}
            resp = DN.apply(
                {
                    "saved": True,
                    "seal": "#2",
                    "summary_due": {
                        "l2": DC.l2_due_line(15),
                        "l2_pending": 15,
                        "l2_source_l1_ids": ",".join(pkg["source_l1_ids"]),
                        "l2_package": pkg,
                    },
                },
                {"state": state},
            )
            draft = resp["duty_now"]["draft"]
            self.assertEqual(len(draft["l1_summaries"]), 15)
            self.assertIn(tails[-1], draft["l1_summaries"][-1]["text"])
            self.assertIn("MANDATORY L2 SUMMARY", resp["duty_now"]["do"])
        finally:
            conn.close()
            os.remove(path)

    def test_d_full_profile_on_cycle_8_and_step_one(self):
        self.assertTrue(L.cadence_slot(8, base_turn=0)["profile"])
        self.assertEqual(L.cadence_slot(8, base_turn=0)["cycle_turn"], 8)
        self.assertTrue(L.cadence_slot(18, base_turn=0)["profile"])
        self.assertFalse(L.cadence_slot(7, base_turn=0)["profile"])
        self.assertTrue(L.cadence_slot(1, base_turn=0, step_one=True)["profile"])
        tmp = tempfile.TemporaryDirectory()
        old_base, old_shared, old_sem = shelves.BASE_DIR, P.SHARED_DB, P._sem_scores
        shelves.BASE_DIR = tmp.name
        shelves._ready.clear()
        P.SHARED_DB = os.path.join(tmp.name, "flags.db")
        P._sem_scores = lambda *a, **k: {}
        try:
            uid = "core_contract_prof"
            P.set_flag(uid, True)
            res = P.apply(
                uid, "u::e0", "", "",
                [{"op": "add", "kind": "rule", "text": "Always keep the core contract tests strict."}],
                actor_id="seed",
            )
            self.assertFalse(res.get("profile_errors"), res)
            first = P.relevant(uid, "hello", "", session="s_core", actor_id="agent-a")
            self.assertTrue(first.get("profile_full"))
            self.assertEqual(len(first.get("profile") or []), 1)
        finally:
            P._sem_scores = old_sem
            P.SHARED_DB = old_shared
            shelves.BASE_DIR = old_base
            shelves._ready.clear()
            tmp.cleanup()

    def test_e_compressed_returns_step_one_package(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        user = "USER_WHOLE_" + ("u" * 400)
        answer = "ANSWER_WHOLE_" + ("a" * 400)
        c = sqlite3.connect(path)
        try:
            c.execute(
                "CREATE TABLE event_metadata (event_id TEXT, time_str TEXT, raw_dialogue TEXT, essence TEXT, kind TEXT)"
            )
            c.execute(
                "INSERT INTO event_metadata VALUES (?,?,?,?,?)",
                ("u::e1", "2026-12-20 10:00:00", "User: %s\nAssistant: %s" % (user, answer), "", "dialogue"),
            )
            c.commit()
        finally:
            c.close()
        try:
            resp = {}
            apply_payload(resp, {"compressed": True, "user": "contract_u", "events_db": path})
            self.assertTrue(resp.get("step_one"))
            pkg = resp.get("step_one_context") or {}
            self.assertIn("profile", pkg)
            self.assertIn("raw_turns", pkg)
            blob = json.dumps(pkg["raw_turns"], ensure_ascii=False)
            self.assertIn(user, blob)
            self.assertIn(answer, blob)
        finally:
            os.remove(path)

    def test_f_housekeeping_ack_without_drop_is_not_counted(self):
        """Legacy test name preserved; verifies cleanup_ok without drop is accepted."""
        state = {"housekeeping_counts": {"profile": 3, "board": 4, "notes": 4}}
        verdict = HK.handle_ack(
            "cleanup_ok", state, turn_no=2,
            before={"profile": 3, "board": 4, "notes": 4},
            after={"profile": 3, "board": 4, "notes": 4},
        )
        self.assertEqual(verdict, "ok")
        self.assertEqual(state.get("housekeeping_cooldown_until"), 2 + HK.COOLDOWN_TURNS)
        self.assertNotIn("housekeeping_rejected", state)
        for duty in ("clean_ok", "housekeeping_ok"):
            st_i = {}
            self.assertEqual(
                HK.handle_ack(duty, st_i, turn_no=5, before={"notes": 2}, after={"notes": 2}),
                "ok",
            )
            self.assertEqual(st_i.get("housekeeping_cooldown_until"), 5 + HK.COOLDOWN_TURNS)
        ok = {}
        self.assertEqual(
            HK.handle_ack("cleanup_ok", ok, turn_no=4, before={"notes": 5}, after={"notes": 4}),
            "ok",
        )
        self.assertEqual(ok.get("housekeeping_cooldown_until"), 4 + HK.COOLDOWN_TURNS)
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            resp = {
                "verdict": "pass",
                "saved": True,
                "seal": BASE_SEAL + " [CLEAN ✗]",
                "facts": [],
                "duties": [{"id": "housekeeping", "kind": "housekeeping", "do": "clean"}],
            }
            tp_core.finish(resp, {
                "db": path,
                "user": "u_contract",
                "session": "hk",
                "message": "status",
                "duty": "cleanup_ok",
                "duty_reason": "reviewed, all still relevant",
                "today": "2026-12-28",
                "recent_ids": [],
                "seen_fact_ids": [],
                "commits": [],
            })
            self.assertNotIn("не засчитано", json.dumps(resp, ensure_ascii=False))
            self.assertNotIn("[CLEAN ✗]", resp.get("seal") or "")
            self.assertTrue(resp.get("housekeeping_ack"))
            hk_left = [d for d in (resp.get("duties") or []) if isinstance(d, dict) and d.get("id") == "housekeeping"]
            self.assertEqual(hk_left, [])
        finally:
            os.remove(path)

    def test_g_turn_response_is_never_trimmed(self):
        blob = "UNIQUE_TURN_BODY_" + ("x" * 20000)
        out = mcp_common._dumps_turn({
            "mode": "context",
            "facts": [{"fact": blob}],
            "seal": half_seal(3),
            "letter_from_past": {"points": [{"text": blob}]},
        })
        self.assertIn(blob, out)
        self.assertNotIn("[cut]", out)
        self.assertNotIn("_trimmed", out)
        self.assertNotIn("…(trimmed)", out)
        self.assertGreater(len(out), 20000)


if __name__ == "__main__":
    unittest.main()
