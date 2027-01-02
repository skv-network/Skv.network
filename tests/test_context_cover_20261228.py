"""Batch 2: context hits show the parent summary, forced search stays clipped."""
import copy
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from app import duty_now
from app import memory_merge
from app import search_pack
from app.cube_suggest import filter_turn_cubes
from app.search_v2 import _snippet
from app.server_time import format_event_time
from app.summary_package import _event_time


def _db(path):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE event_metadata (event_id TEXT, time_str TEXT, raw_dialogue TEXT)"
    )
    conn.execute(
        "CREATE TABLE summary_l1 (session_id TEXT, topic TEXT, summary_text TEXT, "
        "from_rowid INTEGER, to_rowid INTEGER)"
    )
    conn.execute(
        "CREATE TABLE summary_l2_blocks (id TEXT, text TEXT, from_rowid INTEGER, "
        "to_rowid INTEGER, source TEXT)"
    )
    return conn


def _event(conn, eid, raw):
    conn.execute(
        "INSERT INTO event_metadata (event_id, time_str, raw_dialogue) VALUES (?,?,?)",
        (eid, "2026-12-27 21:25:00", raw),
    )
    return conn.execute("SELECT last_insert_rowid()").fetchone()[0]


class ContextCoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "mem.db")
        self._orig = search_pack.db_path
        search_pack.db_path = lambda uid: self.path

    def tearDown(self):
        search_pack.db_path = self._orig
        self.tmp.cleanup()
        try:
            from app.shown_recent import end_step
            end_step()
        except Exception:
            pass

    def test_same_parent_collapses_to_full_l1_and_raw_citation(self):
        conn = _db(self.path)
        full = "PARENTMARK " + ("zeta " * 80) + "ENDMARK"
        r1 = _event(conn, "ch::ev_a", "raw a about tires")
        r2 = _event(conn, "ch::ev_b", "raw b about tires")
        conn.execute(
            "INSERT INTO summary_l1 (session_id, topic, summary_text, from_rowid, to_rowid) "
            "VALUES ('s1','tires',?,?,?)",
            (full, r1, r2),
        )
        conn.commit()
        conn.close()
        hits = [
            {"event_id": "ch::ev_b", "score": 0.2, "summary": "clipped centre …"},
            {"event_id": "ch::ev_a", "score": 0.9, "summary": "other centre …"},
        ]
        out = search_pack.present_context_hits("u", hits, query="tires")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["event_id"], "ch::ev_b")
        self.assertEqual(out[0]["score"], 0.2)
        self.assertIn("ENDMARK", out[0]["summary"])
        self.assertIn("PARENTMARK", out[0]["summary"])
        self.assertNotIn("[cut]", out[0]["summary"])
        self.assertNotIn("…", out[0]["summary"])
        self.assertNotIn("...", out[0]["summary"])

    def test_no_parent_is_three_sentences_around_the_center(self):
        raw = (
            "Alpha one stays here. "
            "Beta two is quiet. "
            "The proxy token lives in this center sentence. "
            "Gamma four follows the center. "
            "Delta five is the tail."
        )
        conn = _db(self.path)
        _event(conn, "ch::ev_raw", raw)
        conn.commit()
        conn.close()
        out = search_pack.present_context_hits(
            "u",
            [{"event_id": "ch::ev_raw", "score": 1, "summary": "short centre …"}],
            query="proxy token lives",
        )
        text = out[0]["summary"]
        self.assertEqual(out[0]["event_id"], "ch::ev_raw")
        self.assertIn("Beta two is quiet.", text)
        self.assertIn("proxy token lives", text)
        self.assertIn("Gamma four follows the center.", text)
        self.assertNotIn("Alpha one", text)
        self.assertNotIn("Delta five", text)
        self.assertNotIn("[cut]", text)
        self.assertNotIn("…", text)
        self.assertEqual(
            search_pack.sentence_window(raw, "alpha"),
            "Alpha one stays here. Beta two is quiet. The proxy token lives in this center sentence.",
        )
        self.assertEqual(
            search_pack.sentence_window(raw, "delta"),
            "The proxy token lives in this center sentence. Gamma four follows the center. Delta five is the tail.",
        )
        self.assertEqual(
            search_pack.sentence_window("Only one. Only two.", ""),
            "Only one. Only two.",
        )

    def test_l2_when_no_l1_and_cap_ten_parents(self):
        conn = _db(self.path)
        rid = _event(conn, "ch::ev_l2", "raw without a parent summary here.")
        l2 = "L2WHOLE " + ("omega " * 40) + "L2END"
        conn.execute(
            "INSERT INTO summary_l2_blocks (id, text, from_rowid, to_rowid, source) "
            "VALUES ('b1',?,?,?,'agent')",
            (l2, rid, rid),
        )
        hits = []
        for i in range(11):
            eid = "ch::ev_%02d" % i
            row = _event(conn, eid, "plain raw %d." % i)
            conn.execute(
                "INSERT INTO summary_l1 (session_id, topic, summary_text, from_rowid, to_rowid) "
                "VALUES (?,?,?,?,?)",
                ("s%02d" % i, "t", "SUM%02d END%02d" % (i, i), row, row),
            )
            hits.append({"event_id": eid, "score": 1 - i / 100.0, "summary": "c"})
        conn.commit()
        conn.close()
        parent = search_pack.present_context_hits(
            "u", [{"event_id": "ch::ev_l2", "score": 1, "summary": "c"}], query="raw"
        )
        self.assertIn("L2END", parent[0]["summary"])
        self.assertNotIn("…", parent[0]["summary"])
        capped = search_pack.present_context_hits("u", hits, query="plain")
        self.assertEqual(len(capped), 10)
        blob = " ".join(h["summary"] for h in capped)
        self.assertIn("END00", blob)
        self.assertNotIn("END10", blob)
        self.assertEqual(capped[0]["event_id"], "ch::ev_00")

    def test_forced_search_still_clips(self):
        conn = _db(self.path)
        full = "PARENTMARK " + ("zeta " * 400) + "ENDMARK"
        rid = _event(conn, "ch::ev_a", "centre text about tires and the road.")
        conn.execute(
            "INSERT INTO summary_l1 (session_id, topic, summary_text, from_rowid, to_rowid) "
            "VALUES ('s1','tires',?,?,?)",
            (full, rid, rid),
        )
        conn.commit()
        conn.close()
        packed = search_pack.package("u", [{"event_id": "ch::ev_a", "score": 0.5, "source": "search"}], "tires")
        l1 = packed["hits"][0]["l1"]
        self.assertIn("…", l1)
        self.assertNotIn("ENDMARK", l1)
        snip = _snippet("alpha " * 200, "alpha")
        self.assertTrue(snip.endswith("…"))
        self.assertLess(len(snip), 400)

    def test_seal_badge_only_with_the_open_packet(self):
        ids = ["e%d" % i for i in range(12)]
        pkg = {
            "backlog": True,
            "source_event_ids": ids,
            "instruction": "MANDATORY L1 SUMMARY",
            "turns": [{"id": "e0", "q": "status", "a": "ok"}],
        }
        due = {
            "l1": "write",
            "l1_pending": 24,
            "l1_source_event_ids": ",".join(ids),
            "l1_package": pkg,
        }
        base = {
            "saved": True,
            "verdict": "pass",
            "mode": "context",
            "seal": "🔐 SKV | #9 | [READ ✓] [L1 ✗] [L2 ✗] [CLEAN ✗]",
            "guidance": {
                "mandatory": [
                    "[L1 ✗] L1 summary overdue (4 turns): l1_summary=x",
                    "[L2 ✗] L2 summary overdue (6 turns): l2_summary=y",
                    "[CLEAN ✗] housekeeping overdue (3 turns): note the board",
                ],
                "optional": [],
            },
            "next_step": "close duty l1: l1_summary=x",
            "summary_due": due,
            "duties": [],
        }
        # Single linear seal-flag rule: a ✗ badge stays ONLY when that duty was actually
        # issued (with material) and is overdue. Unissued housekeeping must not leave [CLEAN ✗],
        # and an overdue housekeeping duty only carries [CLEAN ✗] when issued + overdue.
        quiet = duty_now.apply(
            copy.deepcopy(base),
            {"state": {"miss": {"l1": 3}, "turn": 4, "l1_backlog_at": 4}, "user": "u", "session": "s", "message": "status"},
        )
        self.assertNotIn("duty_now", quiet)
        self.assertNotIn("[L1 ✗]", quiet["seal"])
        self.assertNotIn("[L2 ✗]", quiet["seal"])
        self.assertNotIn("[CLEAN ✗]", quiet["seal"])
        mand = " ".join(quiet["guidance"]["mandatory"])
        self.assertNotIn("[L1 ✗]", mand)
        self.assertNotIn("[L2 ✗]", mand)
        self.assertEqual(quiet["next_step"], "answer")

        # 1st issuance of L1 (count=1 < OVERDUE_AT=2): no [L1 ✗] yet.
        first_l1_state = {"miss": {}, "turn": 0}
        first_shown = duty_now.apply(
            copy.deepcopy(base),
            {"state": first_l1_state, "user": "u", "session": "s", "message": "status"},
        )
        self.assertEqual(first_shown["duty_now"]["kind"], "l1")
        self.assertNotIn("[L1 ✗]", first_shown["seal"])
        self.assertNotIn("[L2 ✗]", first_shown["seal"])

        # 2nd issuance of L1 after quiet cycle (issued with material & count >= 2): [L1 ✗] appears.
        overdue_state = {
            "miss": {"l1": 1},
            "turn": 5,
            "issued": {"l1": {"issued_at": 1, "last_at": 1, "count": 1, "has_material": True, "sig": ""}},
        }
        shown = duty_now.apply(
            copy.deepcopy(base),
            {"state": overdue_state, "user": "u", "session": "s", "message": "status"},
        )
        self.assertEqual(shown["duty_now"]["kind"], "l1")
        self.assertIn("[L1 ✗]", shown["seal"])
        self.assertNotIn("[L2 ✗]", shown["seal"])
        self.assertNotIn("[CLEAN ✗]", shown["seal"])

        tok = duty_now.set_request(l2_summary="Stage map of the ten blocks, written in full and checked.")
        try:
            closed = duty_now.apply(
                {
                    "saved": True,
                    "verdict": "pass",
                    "mode": "context",
                    "_summary_posted": True,
                    "seal": "🔐 SKV | #10 | [READ ✓] [L2 ✗]",
                    "guidance": {"mandatory": ["[L2 ✗] L2 summary overdue (6 turns): l2_summary=y"], "optional": []},
                    "next_step": "close duty l2: l2_summary=y",
                    "summary_due": {"l2": "write", "l2_pending": 10, "l2_source_event_ids": "a,b"},
                    "duties": [],
                },
                {"state": {"miss": {"l2": 4}, "turn": 2}, "user": "u", "session": "s", "message": "status"},
            )
        finally:
            duty_now.reset_request(tok)
        self.assertEqual(closed["duty_result"]["status"], "ACCEPTED")
        self.assertNotIn("[L2 ✗]", closed["seal"])
        self.assertNotIn("[L2 ✗]", " ".join(closed.get("guidance", {}).get("mandatory") or []))

    def test_l1_five_percent_and_accepted_clean_badge(self):
        from unittest import mock
        from app.duty_rules import rule_text
        from app.housekeeping import strip_accepted_badge
        from app.t89_rules import summary_check, summary_steps
        from app.turn_pack import core as tp_core

        rule = rule_text("l1")
        self.assertIn("<=5%", rule)
        self.assertIn(
            "Do not copy code into L1: write what changed + file/function + commit hash; code lives in git.",
            rule,
        )
        self.assertNotIn("5-8%", rule)
        steps = " ".join(summary_steps(1))
        self.assertIn("at most 5%", steps)
        self.assertIn("code lives in git.", steps)
        fence = "```\n" + ("code line\n" * 200) + "```\n"
        long_raw = ("alpha sentence. " * 80) + fence
        over = summary_check(1, "y" * 200, material=long_raw)
        self.assertTrue(any("5%" in item for item in over["missing"]))
        under = summary_check(1, "y" * 50, material=long_raw)
        self.assertFalse(any("longer than 5%" in item for item in under["missing"]))
        seal = "🔐 SKV | #1 | [READ ✓] [CLEAN ✗]"
        accepted = strip_accepted_badge({
            "housekeeping_ack": True,
            "seal": seal,
            "guidance": {"mandatory": ["[CLEAN ✗] housekeeping overdue (3 turns): x"], "optional": []},
            "next_step": "close duty housekeeping: cleanup",
        })
        self.assertNotIn("[CLEAN ✗]", accepted["seal"])
        self.assertNotIn("housekeeping overdue", " ".join(accepted["guidance"]["mandatory"]))
        self.assertIn("accepted", accepted["next_step"].lower())
        rejected = strip_accepted_badge({
            "housekeeping_ack": False,
            "housekeeping_note": "не засчитано",
            "seal": seal,
        })
        self.assertIn("[CLEAN ✗]", rejected["seal"])

        base_seal = "🔐 SKV | #042·a1b2 | [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]"
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)

        def _eval(*_a, **k):
            st = k.get("state")
            if isinstance(st, dict):
                st["housekeeping_counts"] = {"profile": 1, "board": 1, "notes": 5}
            return {"id": "housekeeping", "kind": "housekeeping", "do": "clean the board"}

        ctx = {
            "db": path,
            "user": "u_l1rule",
            "session": "hk5",
            "message": "status",
            "today": "2026-12-28",
            "recent_ids": [],
            "seen_fact_ids": [],
            "commits": [],
        }
        try:
            with mock.patch("app.housekeeping.evaluate", side_effect=_eval):
                for _ in range(2):
                    row = {"verdict": "pass", "seal": base_seal, "facts": [], "duties": []}
                    tp_core.finish(row, dict(ctx))
            self.assertIn("[CLEAN ✗]", row["seal"])
            with mock.patch(
                "app.housekeeping.measure_counts",
                return_value={"profile": 1, "board": 1, "notes": 4},
            ):
                done = {
                    "verdict": "pass",
                    "seal": base_seal,
                    "facts": [],
                    "duties": [{"id": "housekeeping", "kind": "housekeeping", "do": "clean the board"}],
                }
                tp_core.finish(done, dict(ctx, duty="cleanup_ok", duty_reason="reviewed, counts dropped"))
            self.assertTrue(done.get("housekeeping_ack"))
            self.assertNotEqual(done.get("housekeeping_note"), "не засчитано")
            self.assertNotIn("[CLEAN ✗]", done.get("seal") or "")
        finally:
            os.remove(path)

    def test_event_time_uses_the_account_zone(self):
        shown = format_event_time("", "2026-12-27 21:25:00")
        self.assertTrue(shown.startswith("2026-12-28 00:25:00"), shown)
        self.assertEqual(_event_time("", "2026-12-27 21:25:00"), shown)
        self.assertEqual(format_event_time("", "not-a-date"), "not-a-date")
        src = (SRC / "app" / "server_time.py").read_text(encoding="utf-8")
        self.assertNotIn("+3", src)
        self.assertNotIn("hours=3", src)
        from unittest import mock
        with mock.patch("app.profile.stored_tz", return_value="UTC"):
            utc = format_event_time("acct", "2026-12-27 21:25:00")
        self.assertTrue(utc.startswith("2026-12-27 21:25:00"), utc)

    def test_turn_memory_hits_keep_parent_and_sentences_whole(self):
        parent = "L2 27.12 " + ("сниппеты блока. " * 80)
        self.assertGreater(len(parent), 1000)
        mem, _, alias = memory_merge.build_memory(
            facts=[{"event_id": "ch::remember_1798411040404702539", "time": "2026-12-27", "score": 0.8, "fact": parent}],
            query="сниппеты",
        )
        line = mem["hits"][0]
        self.assertIn("remember_1798411040404702539", line)
        self.assertTrue(line.endswith(parent.strip()[-20:]))
        self.assertNotIn("…", line)
        self.assertNotIn("[cut]", line)
        self.assertNotIn("...", line)
        self.assertEqual(alias[0]["fact"], parent.strip())
        sentences = "Alpha one stays here. Beta two is quiet. The proxy token lives in this center sentence."
        mem2, _, _ = memory_merge.build_memory(
            facts=[{"event_id": "ch::ev_raw", "time": "2026-12-27", "score": 0.4, "fact": sentences}],
        )
        self.assertTrue(mem2["hits"][0].endswith(sentences))
        budgeted, _, _ = memory_merge.build_memory(
            facts=[{"event_id": "ch::ev_raw", "time": "2026-12-27", "score": 0.4, "fact": parent}],
            line_chars=130,
        )
        self.assertLessEqual(len(budgeted["hits"][0]), 130)
        self.assertTrue(budgeted["hits"][0].endswith("…"))

    def test_recent_auto_hits_drop_without_backfill(self):
        from app import shown_recent
        from app import turn_context
        db = os.path.join(self.tmp.name, "shown.db")
        old = os.environ.get("SKV_SHOWN_RECENT_DB")
        os.environ["SKV_SHOWN_RECENT_DB"] = db
        try:
            turn_context.set_agent("agent-recent-test")
            turn_context.set_chain("chain-recent")

            def facts(ids):
                return [
                    {"event_id": "ch::" + name, "fact": "WHOLE " + name + " " + ("word " * 20), "score": 1}
                    for name in ids
                ]

            shown_recent.begin_step()
            first, _, _ = memory_merge.build_memory(facts=facts(["a"]), max_hits=2)
            self.assertEqual(len(first["hits"]), 1)
            self.assertIn("WHOLE a", first["hits"][0])
            self.assertNotIn("…", first["hits"][0])

            shown_recent.begin_step()
            second, _, _ = memory_merge.build_memory(facts=facts(["a", "b", "c"]), max_hits=2)
            blob = " ".join(second["hits"])
            self.assertEqual(len(second["hits"]), 1)
            self.assertIn("WHOLE b", blob)
            self.assertNotIn("WHOLE a", blob)
            self.assertNotIn("WHOLE c", blob)
            self.assertNotIn("…", blob)
            line = shown_recent.current_line()
            self.assertTrue(line.startswith("already shown recently: "), line)
            self.assertEqual(line.split(": ", 1)[1], "a")
            stamped = shown_recent.stamp({})
            self.assertEqual(stamped["shown_recent"], line)

            shown_recent.begin_step()
            third, _, _ = memory_merge.build_memory(facts=facts(["a", "b", "c"]), max_hits=2)
            self.assertEqual(third["hits"], [])

            shown_recent.begin_step()
            shown_recent.filter_shown(
                [{"event_id": "ch::a", "summary": "WHOLE a"}],
                agent="ag-chain",
                chain="one",
            )
            shown_recent.begin_step()
            kept = shown_recent.filter_shown(
                [{"event_id": "ch::a", "summary": "WHOLE a"}],
                agent="ag-chain",
                chain="other",
            )
            self.assertEqual(len(kept), 1)
            self.assertEqual(kept[0]["summary"], "WHOLE a")
            self.assertEqual(shown_recent.current_line(), "")

            shown_recent.begin_step()
            shown_recent.filter_shown(
                [{"event_id": "ch::ev_a", "summary": "PARENT WHOLE", "context_id": "l1:s1"}],
                agent="ag-sum",
                chain="c1",
            )
            shown_recent.begin_step()
            nxt = shown_recent.filter_shown(
                [
                    {"event_id": "ch::ev_z", "summary": "PARENT WHOLE", "context_id": "l1:s1"},
                    {"event_id": "ch::ev_new", "summary": "OTHER WHOLE", "context_id": "raw:ev_new"},
                ],
                agent="ag-sum",
                chain="c1",
            )
            self.assertEqual([h["event_id"] for h in nxt], ["ch::ev_new"])
            self.assertEqual(nxt[0]["summary"], "OTHER WHOLE")
            self.assertIn("l1:s1", shown_recent.current_line())

            names = ["w%d" % i for i in range(1, 12)]
            for name in names:
                shown_recent.begin_step()
                shown_recent.filter_shown(
                    [{"event_id": "ch::" + name, "summary": name}],
                    agent="ag-win",
                    chain="c1",
                )
            shown_recent.begin_step()
            window = shown_recent.filter_shown(
                [
                    {"event_id": "ch::w1", "summary": "w1"},
                    {"event_id": "ch::w11", "summary": "w11"},
                ],
                agent="ag-win",
                chain="c1",
            )
            self.assertEqual([h["event_id"] for h in window], ["ch::w1"])
            self.assertIn("w11", shown_recent.current_line())

            conn = _db(self.path)
            _event(conn, "ch::ev_a", "centre text about tires and the road.")
            conn.commit()
            conn.close()
            packed = search_pack.package(
                "u", [{"event_id": "ch::ev_a", "score": 0.5, "source": "search"}], "tires"
            )
            self.assertEqual(packed["hits"][0]["event_id"], "ch::ev_a")
        finally:
            shown_recent.end_step()
            turn_context.set_chain("")
            if old is None:
                os.environ.pop("SKV_SHOWN_RECENT_DB", None)
            else:
                os.environ["SKV_SHOWN_RECENT_DB"] = old

    def test_ten_chosen_minus_two_repeats_shows_eight(self):
        from app import shown_recent
        from app import turn_context
        db = os.path.join(self.tmp.name, "shown10.db")
        old = os.environ.get("SKV_SHOWN_RECENT_DB")
        os.environ["SKV_SHOWN_RECENT_DB"] = db
        try:
            turn_context.set_agent("agent-ten-eight")
            turn_context.set_chain("chain-ten")
            names = ["p%02d" % i for i in range(12)]

            def facts(ids):
                return [{"event_id": "ch::" + n, "fact": "MARK " + n, "score": 1} for n in ids]

            shown_recent.begin_step()
            memory_merge.build_memory(facts=facts(names[:2]), max_hits=10)
            shown_recent.begin_step()
            mem, _, _ = memory_merge.build_memory(facts=facts(names), max_hits=10)
            shown = []
            for line in mem["hits"]:
                for name in names:
                    if ("MARK " + name) in line:
                        shown.append(name)
            self.assertEqual(len(mem["hits"]), 8)
            self.assertEqual(shown, names[2:10])

            conn = _db(self.path)
            hits = []
            for i in range(12):
                eid = "ch::ev_%02d" % i
                row = _event(conn, eid, "plain raw %d." % i)
                conn.execute(
                    "INSERT INTO summary_l1 (session_id, topic, summary_text, from_rowid, to_rowid) "
                    "VALUES (?,?,?,?,?)",
                    ("s%02d" % i, "t", "SUM%02d END%02d" % (i, i), row, row),
                )
                hits.append({"event_id": eid, "score": 1 - i / 100.0, "summary": "c"})
            conn.commit()
            conn.close()
            capped = search_pack.present_context_hits("u", hits, query="plain", limit=10)
            self.assertEqual(len(capped), 10)
            self.assertNotIn("END10", " ".join(h["summary"] for h in capped))
            shown_recent.begin_step()
            shown_recent.filter_shown(capped[:2], agent="ag-parent", chain="c10")
            shown_recent.begin_step()
            kept = shown_recent.filter_shown(capped, agent="ag-parent", chain="c10")
            blob = " ".join(h["summary"] for h in kept)
            self.assertEqual(len(kept), 8)
            self.assertNotIn("END00", blob)
            self.assertNotIn("END01", blob)
            self.assertIn("END02", blob)
            self.assertIn("END09", blob)
            self.assertNotIn("END10", blob)
            self.assertNotIn("END11", blob)
            line = shown_recent.current_line()
            self.assertTrue(line.startswith("already shown recently: "), line)
        finally:
            shown_recent.end_step()
            turn_context.set_chain("")
            if old is None:
                os.environ.pop("SKV_SHOWN_RECENT_DB", None)
            else:
                os.environ["SKV_SHOWN_RECENT_DB"] = old

    def test_long_turn_query_can_still_match_a_cube(self):
        pool = [
            {
                "cube_id": "cube_df289d7bc5f5",
                "kind": "moment",
                "status": "community",
                "topic": "t_hypothesis_compton_proton_structure",
                "essence": "Протон состоит из частиц.",
                "content": "proton",
                "score": 1,
            },
            {
                "cube_id": "cube_e1fea799c21d",
                "kind": "lifehack",
                "status": "community",
                "topic": "align proxy upstream idle below the app keep-alive",
                "essence": "Intermittent hangs on reused connections happen when the app closes idle keep-alive sockets before the proxy reuses them.",
                "content": "Set upstream keepalive timeout lower than app server keep-alive timeout.",
                "score": 4,
            },
        ]
        filler = " ".join("alpha%d" % i for i in range(40))
        hits = filter_turn_cubes(pool, "proxy upstream keep-alive idle hangs " + filler)
        self.assertEqual([h["cube_id"] for h in hits], ["cube_e1fea799c21d"])
        self.assertEqual(
            filter_turn_cubes(pool, "how to configure stripe webhook signature verification"),
            [],
        )


if __name__ == "__main__":
    unittest.main()
