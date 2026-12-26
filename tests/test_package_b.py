"""Unit tests for SKV Core Package B:
1) open_tails L1 -> L2 -> board funnel
2) Multi-agent L1 / L2 coordination within one memory line (chain_id)
3) Closed-loop used_ev_log utility feedback
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))

from app import (
    board,
    context_assembler as ca,
    cube_suggest as cs,
    duty_now as dn,
    open_tails as ot,
    shelves,
    summary_package as sp,
    t89_rules as t89,
    turn_context as tc,
    turn_layer as tl,
    used_ev as ue,
)


class TestPart1OpenTailsFunnel(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig_base = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp
        shelves._ready.clear()
        self.uid = "u_pkg_b_p1"
        self._env_backup = os.environ.get("SKV_OPEN_TAILS")
        os.environ["SKV_OPEN_TAILS"] = "1"
        self.t0 = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)

    def tearDown(self):
        shelves.BASE_DIR = self._orig_base
        shelves._ready.clear()
        if self._env_backup is None:
            os.environ.pop("SKV_OPEN_TAILS", None)
        else:
            os.environ["SKV_OPEN_TAILS"] = self._env_backup
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _tail_map(self):
        c = ot._conn(self.uid)
        try:
            rows = c.execute(
                "SELECT id, status, promoted_to, l1_cycles_age, mention_count, shown_count, project "
                "FROM open_tails"
            ).fetchall()
            return {
                r[0]: {
                    "status": r[1],
                    "promoted_to": r[2],
                    "age": r[3],
                    "mentions": r[4],
                    "shown": r[5],
                    "project": r[6],
                }
                for r in rows
            }
        finally:
            c.close()

    def test_schema_migration_and_fast_fade_by_mention_count(self):
        # Simulate pre-existing open_tails table without mention_count column
        raw_c = shelves.connect(self.uid)
        raw_c.execute(
            "CREATE TABLE open_tails ("
            "id TEXT PRIMARY KEY, project TEXT NOT NULL DEFAULT 'inbox', chain_id TEXT NOT NULL DEFAULT '', "
            "text TEXT NOT NULL, norm_tokens TEXT NOT NULL DEFAULT '', task_refs TEXT NOT NULL DEFAULT '', "
            "source_ref TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open', "
            "promoted_to TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
            "created_turn INTEGER NOT NULL DEFAULT 0, l1_cycles_age INTEGER NOT NULL DEFAULT 0, "
            "shown_count INTEGER NOT NULL DEFAULT 0, last_shown_turn INTEGER NOT NULL DEFAULT 0)"
        )
        raw_c.commit()
        raw_c.close()

        # _conn() safely adds mention_count DEFAULT 1
        r1 = ot.ingest_from_summary(
            self.uid,
            "Stage 1: work.\nOPEN_TAILS: одноразовая мелкая идея | устойчивая архитектурная тема",
            project="skv",
            is_l1=True,
            now=self.t0,
        )
        t_once, t_twice = r1["added"]
        self.assertEqual(self._tail_map()[t_once]["mentions"], 1)
        self.assertEqual(self._tail_map()[t_twice]["mentions"], 1)

        # Next L1 repeats ONLY t_twice -> t_once (mention_count==1) fades after 1 L1 cycle;
        # t_twice refreshes to mention_count==2, age=0, status='open'.
        ot.ingest_from_summary(
            self.uid,
            "Stage 1: more work.\nOPEN_TAILS: устойчивая архитектурная тема",
            project="skv",
            is_l1=True,
            now=self.t0 + timedelta(hours=1),
        )
        m = self._tail_map()
        self.assertEqual(m[t_once]["status"], "faded")
        self.assertEqual(m[t_once]["mentions"], 1)
        self.assertEqual(m[t_twice]["status"], "open")
        self.assertEqual(m[t_twice]["mentions"], 2)
        self.assertEqual(m[t_twice]["age"], 0)

        # Untouched L1 #1 for mention_count>=2 -> still open (age==1 < 2)
        ot.ingest_from_summary(
            self.uid,
            "Stage 1: unrelated L1.",
            project="skv",
            is_l1=True,
            now=self.t0 + timedelta(hours=2),
        )
        m = self._tail_map()
        self.assertEqual(m[t_twice]["status"], "open")
        self.assertEqual(m[t_twice]["age"], 1)

        # Untouched L1 #2 for mention_count>=2 -> now fades (age==2 >= 2)
        ot.ingest_from_summary(
            self.uid,
            "Stage 1: second unrelated L1.",
            project="skv",
            is_l1=True,
            now=self.t0 + timedelta(hours=3),
        )
        m = self._tail_map()
        self.assertEqual(m[t_twice]["status"], "faded")
        self.assertEqual(m[t_twice]["age"], 2)

        # TAIL_MAX_SHOWS == 2
        self.assertEqual(ot.TAIL_MAX_SHOWS, 2)
        t_show, _ = ot.add_tail(self.uid, "проверить ротацию ключей хранилища", project="skv", now=self.t0)
        st = {}
        for turn_no in (1, 2):
            resp = {"verdict": "pass", "saved": True}
            ot.apply(resp, self.uid, ctx={"message": "что дальше?"}, st=st, turn_no=turn_no, now=self.t0)
            self.assertIn("open_tails", resp)
        ot.expire_stale(self.uid, now=self.t0 + timedelta(minutes=5))
        self.assertEqual(self._tail_map()[t_show]["status"], "faded")

    def test_l2_candidates_filtering_board_recheck_and_ranking(self):
        board.act(self.uid, item_id="T10", action="add", kind="task", title="Открытая задача релиза", project="skv")
        board.act(self.uid, item_id="T11", action="add", kind="task", title="Старый баг", project="skv")

        # 1. Expired (>14d) faded tail -> excluded
        t_too_old, _ = ot.add_tail(
            self.uid, "очень старый хвост трёхнедельный", project="skv", now=self.t0 - timedelta(days=15)
        )
        # 2. Ignored noise (faded + mention_count==1 + shown_count>=2) -> excluded
        t_noise, _ = ot.add_tail(
            self.uid, "дважды показанный мелкий шум", project="skv", now=self.t0 - timedelta(days=2)
        )
        c = ot._conn(self.uid)
        c.execute("UPDATE open_tails SET status='faded', shown_count=2, mention_count=1 WHERE id=?", (t_noise,))
        c.commit()
        c.close()

        # 3. Faded tail referencing T11, then T11 gets closed -> re-check marks done & excludes
        t_board_closed, _ = ot.add_tail(
            self.uid, "закрыть T11 после фикса", project="skv", now=self.t0 - timedelta(days=2)
        )
        c = ot._conn(self.uid)
        c.execute("UPDATE open_tails SET status='faded' WHERE id=?", (t_board_closed,))
        c.commit()
        c.close()
        # Close T11 directly in SQL to test l2_candidates on-the-fly _board_suppresses_tail recheck
        bc = ot._conn(self.uid)
        bc.execute("UPDATE board_items SET status='done' WHERE item_id='T11'")
        bc.commit()
        bc.close()

        # Ranking candidates (6 valid -> top 5 kept in exact priority order):
        # C_low_old: faded, mention=1, no task_ref, shown=1, older
        t_faded_shown1_old, _ = ot.add_tail(
            self.uid, "проверить старый лог сборщика", project="skv", now=self.t0 - timedelta(hours=10)
        )
        # C_low_new: faded, mention=1, no task_ref, shown=1, newer
        t_faded_shown1_new, _ = ot.add_tail(
            self.uid, "проверить новый лог воркера", project="skv", now=self.t0 - timedelta(hours=8)
        )
        # C_unseen: faded, mention=1, no task_ref, shown=0
        t_faded_unseen, _ = ot.add_tail(
            self.uid, "тихий хвост без единого показа", project="skv", now=self.t0 - timedelta(hours=9)
        )
        # C_taskref: faded, mention=1, task_refs='T10', shown=1
        t_faded_tref, _ = ot.add_tail(
            self.uid, "закрыть T10 после смоук теста", project="skv", now=self.t0 - timedelta(hours=11)
        )
        # C_multi: faded, mention=2, no task_ref, shown=1
        t_faded_multi, _ = ot.add_tail(
            self.uid, "повторяющийся архитектурный вопрос индекса", project="skv", now=self.t0 - timedelta(hours=12)
        )
        # C_open: open, mention=1
        t_open_live, _ = ot.add_tail(
            self.uid, "свежий живой хвост перед самым ревью", project="skv", now=self.t0 - timedelta(minutes=5)
        )

        c = ot._conn(self.uid)
        c.execute("UPDATE open_tails SET status='faded', shown_count=1 WHERE id IN (?, ?)", (t_faded_shown1_old, t_faded_shown1_new))
        c.execute("UPDATE open_tails SET status='faded', shown_count=0 WHERE id=?", (t_faded_unseen,))
        c.execute("UPDATE open_tails SET status='faded', shown_count=1 WHERE id=?", (t_faded_tref,))
        c.execute("UPDATE open_tails SET status='faded', mention_count=2, shown_count=1 WHERE id=?", (t_faded_multi,))
        c.commit()
        c.close()

        # Build L2 package and check l2_tail_candidates replaces active_open_tails
        uc = shelves.connect(self.uid)
        uc.execute(
            "CREATE TABLE IF NOT EXISTS summary_l2_blocks (id INTEGER PRIMARY KEY, period_key TEXT, summary_text TEXT, source TEXT, from_rowid INTEGER, to_rowid INTEGER, chain_id TEXT)"
        )
        uc.execute(
            "CREATE TABLE IF NOT EXISTS summary_l1 (session_id TEXT, user_id TEXT, topic TEXT, summary_text TEXT, message_count INTEGER, created_at TEXT, from_rowid INTEGER, to_rowid INTEGER, chain_id TEXT)"
        )
        for i in range(1, 12):
            uc.execute(
                "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, message_count, created_at, from_rowid, to_rowid, chain_id) VALUES (?,?,?,?,?,?,?,?,?)",
                (f"s{i}", self.uid, "skv", f"Stage 1: L1 summary {i}", 10, "2026-12-26 10:00:00", (i - 1) * 10 + 1, i * 10, ""),
            )
        uc.commit()

        pkg = sp.build_l2_package(uc, min_l1=10, max_l1=15, user_id=self.uid)
        uc.close()
        self.assertIsNotNone(pkg)
        self.assertNotIn("active_open_tails", pkg)
        self.assertIn("l2_tail_candidates", pkg)
        self.assertIn("PROMOTE_TAILS:", pkg["instruction"])

        cands = ot.l2_candidates(self.uid, now=self.t0)
        self.assertEqual(len(cands), ot.MAX_L2_CANDIDATES)
        expected_order = [
            t_open_live,         # 1. open
            t_faded_multi,       # 2. mention_count >= 2
            t_faded_tref,        # 3. task_refs != ''
            t_faded_unseen,      # 4. shown_count == 0
            t_faded_shown1_new,  # 5. newer updated_at DESC (t_faded_shown1_old dropped at #6)
        ]
        self.assertEqual([x["id"] for x in cands], expected_order)
        self.assertNotIn(t_too_old, [x["id"] for x in cands])
        self.assertNotIn(t_noise, [x["id"] for x in cands])
        self.assertEqual(self._tail_map()[t_board_closed]["status"], "done")

    def test_l2_silent_archive_only_shown_candidates(self):
        shown_ids = []
        for i in range(ot.MAX_L2_CANDIDATES):
            tid, _ = ot.add_tail(self.uid, ["настроить ротацию логов сервера","обновить зависимости клиента","переписать парсер конфигурации","добавить метрики очереди","мигрировать схему индексов"][i], project="skv", now=self.t0)
            shown_ids.append(tid)
        keep_id = shown_ids[0]
        c = ot._conn(self.uid)
        c.execute("UPDATE open_tails SET status='open', l1_cycles_age=1, mention_count=2")
        c.commit()
        c.close()
        cands = ot.l2_candidates(self.uid, project="skv", now=self.t0)
        self.assertEqual({x["id"] for x in cands}, set(shown_ids))
        # Unshown: added after candidates were built (aged open + faded).
        late_open, _ = ot.add_tail(self.uid, "поздний хвост после сборки кандидатов", project="skv", now=self.t0)
        late_faded, _ = ot.add_tail(self.uid, "поздний выцветший хвост совсем другой", project="skv", now=self.t0)
        c = ot._conn(self.uid)
        c.execute("UPDATE open_tails SET l1_cycles_age=1 WHERE id=?", (late_open,))
        c.execute("UPDATE open_tails SET status='faded' WHERE id=?", (late_faded,))
        c.commit()
        c.close()
        res = ot.ingest_from_summary(
            self.uid, f"L2 summary.\nCLOSED_TAILS: {keep_id}", project="skv", is_l1=False,
            now=self.t0 + timedelta(hours=1),
        )
        self.assertEqual(set(res["archived"]), set(shown_ids[1:]))
        m = self._tail_map()
        self.assertEqual(m[keep_id]["status"], "done")
        for tid in shown_ids[1:]:
            self.assertEqual(m[tid]["status"], "archived")
        self.assertNotEqual(m[late_open]["status"], "archived")
        self.assertNotEqual(m[late_faded]["status"], "archived")
        # State cleared after L2: a second L2 without new candidates archives nothing.
        res2 = ot.ingest_from_summary(self.uid, "L2 again.", project="skv", is_l1=False, now=self.t0 + timedelta(hours=2))
        self.assertEqual(res2["archived"], [])
        self.assertNotEqual(self._tail_map()[late_open]["status"], "archived")

    def test_l2_promote_cap_priority_soft_brake_and_silent_archive(self):
        # Extend auto_close_by_task and auto_promote_matching to faded tails
        board.act(self.uid, item_id="T50", action="add", kind="task", title="Фоновая миграция", project="skv")
        t_fc, _ = ot.add_tail(self.uid, "закрыть T50 после деплоя", project="skv", now=self.t0)
        t_fp, _ = ot.add_tail(self.uid, "внедрить пакетную очистку старых сессий", project="skv", now=self.t0)
        c = ot._conn(self.uid)
        c.execute("UPDATE open_tails SET status='faded' WHERE id IN (?, ?)", (t_fc, t_fp))
        c.commit()
        c.close()

        board.act(self.uid, item_id="T50", action="done", result="Миграция завершена")
        b_new = board.act(self.uid, action="add", kind="task", title="внедрить пакетную очистку старых сессий", project="skv")
        m0 = self._tail_map()
        self.assertEqual(m0[t_fc]["status"], "done")
        self.assertEqual(m0[t_fp]["status"], "promoted")
        self.assertEqual(m0[t_fp]["promoted_to"], b_new["id"])

        # Prepare 4 faded + 1 aged open (age>=1) + 1 brand-new open (age==0) for L2 review
        ids = []
        for idx, txt in enumerate([
            "вынести метрики латентности в отдельный эндпоинт",
            "добавить валидацию схемы манифеста плагинов",
            "перевести старые скрипты бэкапа на новый путь",
            "почистить устаревшие фикстуры интеграционных тестов",
        ]):
            tid, _ = ot.add_tail(self.uid, txt, project="skv", now=self.t0 + timedelta(minutes=idx))
            ids.append(tid)
        t_aged_open, _ = ot.add_tail(self.uid, "старый открытый хвост прошлого цикла", project="skv", now=self.t0)
        t_fresh_open, _ = ot.add_tail(self.uid, "совсем свежий открытый хвост", project="skv", now=self.t0)
        c = ot._conn(self.uid)
        c.execute("UPDATE open_tails SET status='faded' WHERE id IN (?,?,?,?)", tuple(ids))
        c.execute("UPDATE open_tails SET status='open', l1_cycles_age=1, mention_count=2 WHERE id=?", (t_aged_open,))
        c.execute("UPDATE open_tails SET status='open', l1_cycles_age=0 WHERE id=?", (t_fresh_open,))
        c.commit()
        c.close()

        # L2 promotes 3 IDs (capped at max 2!), closes ids[3], stays silent on ids[2] and t_aged_open
        l2_txt = (
            "Period summary covering milestones and architecture.\n"
            f"PROMOTE_TAILS: {ids[0]} | {ids[1]} | {ids[2]}\n"
            f"CLOSED_TAILS: {ids[3]}"
        )
        res = ot.ingest_from_summary(self.uid, l2_txt, project="skv", is_l1=False, shown_ids=ids + [t_aged_open, t_fresh_open], now=self.t0 + timedelta(hours=1))
        self.assertEqual(res["promoted"], [ids[0], ids[1]])
        self.assertEqual(res["closed"], [ids[3]])
        self.assertIn(ids[2], res["archived"])
        self.assertIn(t_aged_open, res["archived"])
        self.assertNotIn(t_fresh_open, res["archived"])

        m = self._tail_map()
        self.assertEqual(m[ids[0]]["status"], "promoted")
        self.assertEqual(m[ids[1]]["status"], "promoted")
        self.assertEqual(m[ids[2]]["status"], "archived")
        self.assertEqual(m[ids[3]]["status"], "done")
        self.assertEqual(m[t_aged_open]["status"], "archived")
        self.assertEqual(m[t_fresh_open]["status"], "open")

        # Verify promoted board items have kind='task' and priority=3
        bc = ot._conn(self.uid)
        b_row = bc.execute(
            "SELECT kind, priority, status FROM board_items WHERE item_id=?",
            (m[ids[0]]["promoted_to"],),
        ).fetchone()
        bc.close()
        self.assertEqual(b_row, ("task", 3, "todo"))

        # Test soft brake when project already has >=15 open todo tasks
        brake_proj = "overload"
        for i in range(15):
            board.act(self.uid, action="add", kind="task", title=f"Задача очереди номер {i}", project=brake_proj, override=True)
        t_blocked, _ = ot.add_tail(self.uid, "хвост при перегруженной доске задач", project=brake_proj, now=self.t0)
        c = ot._conn(self.uid)
        c.execute("UPDATE open_tails SET status='faded' WHERE id=?", (t_blocked,))
        c.commit()
        c.close()

        res_brake = ot.ingest_from_summary(
            self.uid,
            f"L2 summary with overloaded board.\nPROMOTE_TAILS: {t_blocked}",
            project=brake_proj,
            is_l1=False,
            now=self.t0 + timedelta(hours=2),
        )
        self.assertEqual(res_brake["promoted"], [])
        self.assertIn("warning", res_brake)
        self.assertIn("15", res_brake["warning"])


class TestPart2MultiAgentCoordination(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(
            "CREATE TABLE event_metadata ("
            "event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, raw_dialogue TEXT, "
            "status TEXT, chain_id TEXT DEFAULT '', actor_agent_id TEXT DEFAULT '')"
        )
        self.conn.execute(
            "CREATE TABLE summary_l1 ("
            "session_id TEXT PRIMARY KEY, user_id TEXT, topic TEXT, summary_text TEXT, "
            "message_count INTEGER, created_at TEXT, from_rowid INTEGER, to_rowid INTEGER, chain_id TEXT DEFAULT '')"
        )
        self.conn.execute(
            "CREATE TABLE summary_l2_blocks ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, period_key TEXT, summary_text TEXT, "
            "source TEXT, from_rowid INTEGER, to_rowid INTEGER, chain_id TEXT DEFAULT '')"
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def _insert_events(self, authors: list[str], chain_id: str = "line_main", start_idx: int = 1):
        for offset, aid in enumerate(authors):
            i = start_idx + offset
            self.conn.execute(
                "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue, status, chain_id, actor_agent_id) "
                "VALUES (?, ?, ?, ?, 'active', ?, ?)",
                (f"u::ev_{chain_id}_{i}", "2026-12-26 12:00", f"ess {i}", f"Q: question {i}\nA: answer {i}", chain_id, aid),
            )
        self.conn.commit()

    def test_l1_batch_owner_priority_and_stall_escape(self):
        # 8 events by agent_a, 2 events by agent_b -> agent_a owns 80% (>50%), total=10 (< 10+5)
        self._insert_events(["agent_a"] * 8 + ["agent_b"] * 2, chain_id="line_main", start_idx=1)

        # Agent B requests L1 at pending=10 -> deferred so owner agent_a gets priority (no lease taken)
        pkg_b_early = sp.build_l1_package(self.conn, chain_id="line_main", agent_id="agent_b", now=1000.0)
        self.assertIsNone(pkg_b_early)
        self.assertIsNone(sp.get_active_lease(self.conn, "line_main", "l1", now=1000.0))

        # Grow batch to threshold + 5 (15 events total: 8 agent_a, 7 agent_b -> agent_a still >50%, 8/15=53.3%)
        self._insert_events(["agent_b"] * 5, chain_id="line_main", start_idx=11)
        pkg_b_escape = sp.build_l1_package(self.conn, chain_id="line_main", agent_id="agent_b", now=1010.0)
        self.assertIsNotNone(pkg_b_escape, "At >= threshold + 5, any agent must be able to take L1 so memory never stalls")
        lease = sp.get_active_lease(self.conn, "line_main", "l1", now=1010.0)
        self.assertIsNotNone(lease)
        self.assertEqual(lease["agent_id"], "agent_b")
        self.assertAlmostEqual(lease["expires_at"], 1190.0)

    def test_l1_and_l2_soft_lease_180s_and_clear_on_save(self):
        # Balanced 50/50 batch (5 agent_a, 5 agent_b -> no >50% owner)
        self._insert_events(["agent_a"] * 5 + ["agent_b"] * 5, chain_id="line_main", start_idx=1)

        # Agent A receives L1 duty at t=2000 -> acquires 180s lease
        pkg_a = sp.build_l1_package(self.conn, chain_id="line_main", agent_id="agent_a", now=2000.0)
        self.assertIsNotNone(pkg_a)

        # Even if Turn 11 arrives, watermark (first uncovered rowid=1) is unchanged -> Agent B blocked at t=2050
        self._insert_events(["agent_b"], chain_id="line_main", start_idx=11)
        self.assertIsNone(sp.build_l1_package(self.conn, chain_id="line_main", agent_id="agent_b", now=2050.0))
        # Agent A still sees its own L1 duty within the lease
        self.assertIsNotNone(sp.build_l1_package(self.conn, chain_id="line_main", agent_id="agent_a", now=2050.0))

        # Different chain_id is completely independent
        self._insert_events(["agent_b"] * 10, chain_id="line_other", start_idx=100)
        self.assertIsNotNone(sp.build_l1_package(self.conn, chain_id="line_other", agent_id="agent_b", now=2050.0))

        # After 180s without saving (t=2181), lease expires and Agent B takes over!
        pkg_b_after_exp = sp.build_l1_package(self.conn, chain_id="line_main", agent_id="agent_b", now=2181.0)
        self.assertIsNotNone(pkg_b_after_exp)
        self.assertEqual(sp.get_active_lease(self.conn, "line_main", "l1", now=2181.0)["agent_id"], "agent_b")

        # Clearing lease on save immediately frees it
        sp.clear_summary_lease(self.conn, "line_main", "l1")
        self.assertIsNone(sp.get_active_lease(self.conn, "line_main", "l1", now=2182.0))

        # Test L2 180s soft lease as well
        for i in range(1, 11):
            self.conn.execute(
                "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, message_count, created_at, from_rowid, to_rowid, chain_id) "
                "VALUES (?, 'u', 'skv', ?, 10, '2026-12-26 12:00', ?, ?, 'line_main')",
                (f"s_{i}", f"Stage 1: L1 block {i}", (i - 1) * 10 + 1, i * 10),
            )
        self.conn.commit()

        l2_a = sp.build_l2_package(self.conn, chain_id="line_main", agent_id="agent_a", now=3000.0)
        self.assertIsNotNone(l2_a)
        self.assertIsNone(sp.build_l2_package(self.conn, chain_id="line_main", agent_id="agent_b", now=3100.0))
        self.assertIsNotNone(sp.build_l2_package(self.conn, chain_id="line_main", agent_id="agent_b", now=3181.0))
        sp.clear_summary_lease(self.conn, "line_main", "l2")
        self.assertIsNone(sp.get_active_lease(self.conn, "line_main", "l2", now=3182.0))

    def test_agent_tags_in_l1_draft_turns_and_stage_guidance(self):
        self._insert_events(["gemini", "grok-build", ""] + ["gemini"] * 7, chain_id="line_tag", start_idx=1)
        # Pre-prefix one row to verify no duplicate [<agent_id>] tag
        self.conn.execute(
            "UPDATE event_metadata SET raw_dialogue='[gemini] Q: already tagged' WHERE event_id='u::ev_line_tag_1'"
        )
        self.conn.commit()

        pkg = sp.build_l1_package(self.conn, chain_id="line_tag")
        self.assertIsNotNone(pkg)
        turns = pkg["turns"]
        self.assertTrue(turns[0]["text"].startswith("[gemini] Q: already tagged"))
        self.assertFalse(turns[0]["text"].startswith("[gemini] [gemini]"))
        self.assertTrue(turns[1]["text"].startswith("[grok-build] "))
        self.assertFalse(turns[2]["text"].startswith("["))

        # Check STAGE block separation guidance in both summary_steps(1) (used by duty_now 'how') and l1_instruction
        steps = t89.summary_steps(1)
        self.assertTrue(any("STAGE" in s and "agent" in s.lower() for s in steps))
        self.assertIn("STAGE", pkg["instruction"])

        rendered = dn.collect({"summary_due": {"l1": "due", "l1_package": pkg, "l1_pending": 10}}, {})
        self.assertEqual(len(rendered), 1)
        out = dn._render(rendered[0], {}, 0)
        self.assertTrue(any("STAGE" in s for s in out["draft"]["how"]))
        self.assertTrue(out["draft"]["turns"][1]["text"].startswith("[grok-build] "))


class TestPart3UsedEvUtilityFeedback(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp, "used_ev.db")
        self._old_env = os.environ.get("SKV_USED_EV_DB")
        os.environ["SKV_USED_EV_DB"] = self.db_path
        self.conn = sqlite3.connect(self.db_path)
        self.now_ts = 1798315000.0

    def tearDown(self):
        self.conn.close()
        if self._old_env is None:
            os.environ.pop("SKV_USED_EV_DB", None)
        else:
            os.environ["SKV_USED_EV_DB"] = self._old_env
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_bayesian_clamp_penalty_threshold_and_immunity(self):
        # Exact Bayesian smoothed rate u = (used + 1) / (delivered + 3)
        self.assertAlmostEqual(ue.bayesian_smoothed_rate(0, 0), 1.0 / 3.0)
        self.assertAlmostEqual(ue.bayesian_smoothed_rate(0, 6), 1.0 / 9.0)

        # Unseen & <6 deliveries with used==0 -> strictly 1.0 (NO penalty)
        self.assertEqual(ue.utility_factor(0, 0), 1.0)
        for d in range(1, 6):
            self.assertEqual(ue.utility_factor(0, d), 1.0, f"Must not penalize at delivered={d} < 6")

        # delivered >= 6 and used > 0 -> NO penalty (1.0)
        self.assertEqual(ue.utility_factor(1, 6), 1.0)
        self.assertEqual(ue.utility_factor(1, 10), 1.0)

        # delivered >= 6 and used == 0 -> penalized down to 0.75, strictly clamped at 0.75
        self.assertAlmostEqual(ue.utility_factor(0, 6), 0.75)
        self.assertAlmostEqual(ue.utility_factor(0, 25), 0.75)

        # Proven items -> mild boost > 1.0, strictly clamped to <= 1.20
        self.assertGreater(ue.utility_factor(2, 3), 1.10)
        self.assertLessEqual(ue.utility_factor(2, 3), 1.20)
        self.assertEqual(ue.utility_factor(5, 5), 1.20)
        self.assertEqual(ue.utility_factor(50, 50), 1.20)

        # Full immunity for critical, profile, and board items
        for immune_case in [
            {"ev": "remember_1", "kind": "critical", "text": "обычный текст"},
            {"ev": "remember_2", "text": ">>> никогда не удалять прод базу"},
            {"ev": "prof:p_abc123", "text": "предпочтение пользователя"},
            {"ev": "remember_3", "layer": "decision", "summary": "[decision] использовать SQLite WAL"},
            {"ev": "T184", "text": "задача на доске"},
            {"ev": "board:T184", "kind": "board", "text": "элемент доски"},
            {"cube_id": "cube_const_01", "is_constitutional": 1, "essence": "конституционный куб"},
        ]:
            self.assertTrue(ue.is_immune_item(immune_case), f"Expected immunity for {immune_case}")
            self.assertEqual(ue.utility_factor(0, 12, immune=ue.is_immune_item(immune_case)), 1.0)

    def test_200_turn_window_30d_decay_and_ranking_integration(self):
        # 1) Populate 10 deliveries BEYOND the 200-turn window for ev_outside_window -> must be ignored (factor=1.0)
        for i in range(10):
            ue.log_delivered(self.conn, f"old_win_{i}", [{"ev": "ev_outside_window", "text": "ancient noise"}], now=self.now_ts)

        # 2) Populate 6 deliveries 45 days ago for ev_decayed (0 uses) -> 30d half-life decays 6 * 0.5^1.5 = 2.12 < 6 -> no penalty!
        ts_45d_ago = self.now_ts - 45 * 86400
        for i in range(6):
            ue.log_delivered(self.conn, f"decay_{i}", [{"ev": "ev_decayed", "text": "old unused"}], now=ts_45d_ago)

        # 3) Populate recent (<200 window) logs:
        # - ev_noisy & cube_noisy: delivered 7 times recently, used 0 times -> factor 0.75
        # - ev_proven & cube_proven: delivered 4 times recently, used 4 times -> factor 1.20
        # - ev_crit (critical mark) & prof:p_111 & T205: delivered 8 times, used 0 -> IMMUNE (factor 1.0)
        # - filler turns to push old_win_* outside the 200-turn window
        for i in range(7):
            ue.log_delivered(
                self.conn,
                f"recent_noise_{i}",
                [
                    {"ev": "ev_noisy", "text": "noisy memory fact"},
                    {"ev": "cube_noisy", "text": "noisy deployment cube"},
                    {"ev": "ev_crit", "text": ">>> critical production port 8443"},
                    {"ev": "prof:p_111", "text": "profile rule"},
                    {"ev": "T205", "text": "board task"},
                ],
                now=self.now_ts - 60,
            )
        for i in range(4):
            ref = f"recent_proven_{i}"
            ue.log_delivered(
                self.conn,
                ref,
                [
                    {"ev": "ev_proven", "text": "sqlite wal checkpoint optimization"},
                    {"ev": "cube_proven", "text": "sqlite wal checkpoint deployment"},
                ],
                now=self.now_ts - 30,
            )
            ue.log_used(
                self.conn,
                ref,
                "Applied sqlite wal checkpoint optimization and deployment.",
                used_fact_ids=["ev_proven", "cube_proven"],
            )
        for i in range(185):
            ue.log_delivered(self.conn, f"filler_{i}", [{"ev": "ev_filler", "text": "filler"}], now=self.now_ts)

        stats = ue.load_utility_stats(conn=self.conn, now=self.now_ts)
        self.assertNotIn("ev_outside_window", stats)
        self.assertEqual(ue.item_utility_factor("ev_decayed", stats=stats), 1.0)
        self.assertAlmostEqual(ue.item_utility_factor("ev_noisy", stats=stats), 0.75)
        self.assertAlmostEqual(ue.item_utility_factor("ev_proven", stats=stats), 1.20)

        # Immunity check on delivered=7, used=0 items
        self.assertEqual(ue.item_utility_factor({"ev": "ev_crit", "text": ">>> critical production port 8443"}, stats=stats), 1.0)
        self.assertEqual(ue.item_utility_factor("prof:p_111", stats=stats), 1.0)
        self.assertEqual(ue.item_utility_factor("T205", stats=stats), 1.0)

        # Test context_assembler.utility_weight_fused: proven overtakes noisy with equal base RRF score
        fused = [("u::ev_noisy", 0.50), ("u::ev_proven", 0.45), ("prof:p_111", 0.50)]
        reranked_fused = ca.utility_weight_fused("u_nonexistent_db", fused, used_conn=self.conn, now=self.now_ts)
        # ev_proven: 0.45 * 1.20 = 0.54; prof:p_111 (immune): 0.50 * 1.0 = 0.50; ev_noisy: 0.50 * 0.75 = 0.375
        self.assertEqual([e for e, _ in reranked_fused], ["u::ev_proven", "prof:p_111", "u::ev_noisy"])

        # Test turn_context.rank: critical layer is immune while noisy event drops below proven event
        hits = [
            {"event_id": "u::ev_noisy", "score": 0.80, "layer": "event", "summary": "sqlite checkpoint note", "time": "2026-12-25"},
            {"event_id": "u::ev_proven", "score": 0.70, "layer": "event", "summary": "sqlite checkpoint guide", "time": "2026-12-25"},
            {"event_id": "u::ev_crit", "score": 0.55, "layer": "critical", "summary": "[critical] sqlite checkpoint rule", "time": "2026-12-25"},
        ]
        tc_ranked = tc.rank(hits, "sqlite checkpoint", echo_ids=set(), multi=False, limit=3)
        tc_ids = [h["event_id"] for h in tc_ranked]
        self.assertLess(tc_ids.index("u::ev_proven"), tc_ids.index("u::ev_noisy"))
        self.assertIn("u::ev_crit", tc_ids)

        # Test cube_suggest.filter_turn_cubes & turn_layer.pick_cubes: cube_proven beats cube_noisy
        raw_cubes = [
            {"cube_id": "cube_noisy", "topic": "sqlite checkpoint", "essence": "sqlite checkpoint tuning", "status": "community", "trust": "trusted"},
            {"cube_id": "cube_proven", "topic": "sqlite checkpoint", "essence": "sqlite checkpoint tuning", "status": "community", "trust": "trusted"},
        ]
        filtered_cubes = cs.filter_turn_cubes(raw_cubes, "sqlite checkpoint", limit=2)
        self.assertEqual([c["cube_id"] for c in filtered_cubes], ["cube_proven", "cube_noisy"])

        picked = tl.pick_cubes(
            [
                {"cube_id": "cube_noisy", "trust": "trusted", "shown": 7},
                {"cube_id": "cube_proven", "trust": "trusted", "shown": 4},
            ],
            proven_n=1,
            fresh_n=0,
            cap=1,
            used_conn=self.conn,
            now=self.now_ts,
        )
        self.assertEqual([c["cube_id"] for c in picked], ["cube_proven"])


if __name__ == "__main__":
    unittest.main()
