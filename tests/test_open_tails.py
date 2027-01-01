"""Comprehensive unit tests for Phase 1 MVP of open_tails ("Second Look")."""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))

from app import board, open_tails as ot, shelves, summary_package as sp, turn_layer as tl, turn_pack as tp


class TestOpenTails(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig_base = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp
        shelves._ready.clear()
        self.uid = "u_ot_test"
        self.tp_db = os.path.join(self.tmp, "tp.db")
        self._env_backup = os.environ.get("SKV_OPEN_TAILS")
        os.environ["SKV_OPEN_TAILS"] = "1"
        self.t0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)

    def tearDown(self):
        shelves.BASE_DIR = self._orig_base
        shelves._ready.clear()
        if self._env_backup is None:
            os.environ.pop("SKV_OPEN_TAILS", None)
        else:
            os.environ["SKV_OPEN_TAILS"] = self._env_backup
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _all_rows(self):
        c = ot._conn(self.uid)
        try:
            return c.execute(
                "SELECT id, project, chain_id, text, status, promoted_to, l1_cycles_age, shown_count, task_refs "
                "FROM open_tails ORDER BY rowid ASC"
            ).fetchall()
        finally:
            c.close()

    # 1. Kill-switch
    def test_kill_switch(self):
        self.assertTrue(ot.enabled())
        os.environ["SKV_OPEN_TAILS"] = "0"
        self.assertFalse(ot.enabled())
        tid, act = ot.add_tail(self.uid, "улучшить фильтры шума", now=self.t0)
        self.assertEqual((tid, act), ("", "skipped"))
        res = ot.ingest_from_summary(self.uid, "OPEN_TAILS: улучшить фильтры шума", now=self.t0)
        self.assertEqual(res["added"], [])

    # 2. L1/L2 instructions (Amendment 1) & omit-when-empty in packages
    def test_l1_l2_instructions_and_packages(self):
        l1_inst = sp.l1_instruction(10, "e1,e2")
        self.assertNotIn("ONLY if there is an explicit", l1_inst)
        self.assertIn("CLOSED_TAILS:", l1_inst)
        self.assertIn("OPEN_TAILS:", sp.OPEN_TAILS_HOW)
        self.assertIn("letter", sp.OPEN_TAILS_HOW.lower())
        self.assertIn("T-id", sp.OPEN_TAILS_HOW)
        for phrase in ("logic errors", "unfinished work", "forgotten items", "next steps"):
            self.assertIn(phrase, sp.OPEN_TAILS_HOW)
            self.assertIn(phrase, sp.l1_instruction(10, "e1,e2"))

        l2_inst = sp.l2_instruction(10, "l1:1,l1:2")
        self.assertIn("CLOSED_TAILS:", l2_inst)
        self.assertNotIn("ONLY if there is an explicit", l2_inst)

        # Build a minimal event DB to test build_l1_package with and without active_open_tails
        c = shelves.connect(self.uid)
        c.execute(
            "CREATE TABLE IF NOT EXISTS event_metadata ("
            "event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, raw_dialogue TEXT, status TEXT)"
        )
        c.execute(
            "CREATE TABLE IF NOT EXISTS summary_l1 ("
            "session_id TEXT, user_id TEXT, topic TEXT, summary_text TEXT, message_count INTEGER, "
            "created_at TEXT, from_rowid INTEGER, to_rowid INTEGER)"
        )
        for i in range(1, 12):
            c.execute(
                "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue, status) VALUES (?,?,?,?,?)",
                (f"{self.uid}::e{i}", "2026-12-20 12:00", f"essence {i}", f"User: msg {i}\nAssistant: ans {i}", "active"),
            )
        c.commit()

        # When no open tails exist, active_open_tails is omitted (0 tokens)
        pkg_empty = sp.build_l1_package(c, min_turns=10, max_turns=15, user_id=self.uid)
        self.assertIsNotNone(pkg_empty)
        self.assertNotIn("active_open_tails", pkg_empty)

        # After adding an open tail, active_open_tails is present and compact
        tid, _ = ot.add_tail(self.uid, "проверить лимит capture_hints на русском", now=self.t0)
        pkg_with = sp.build_l1_package(c, min_turns=10, max_turns=15, user_id=self.uid)
        self.assertIn("active_open_tails", pkg_with)
        self.assertEqual(len(pkg_with["active_open_tails"]), 1)
        self.assertEqual(pkg_with["active_open_tails"][0]["id"], tid)
        c.close()

    # 3. L1/L2 OPEN_TAILS & CLOSED_TAILS parsing + omit-when-empty
    def test_ingest_open_and_closed_tails(self):
        summary_empty = "Обсудили архитектуру, все задачи выполнены."
        r0 = ot.ingest_from_summary(self.uid, summary_empty, source_ref="l1:s0", now=self.t0)
        self.assertEqual(r0["added"], [])
        self.assertEqual(self._all_rows(), [])

        summary_1 = (
            "Сделали рефакторинг роутера.\n"
            "OPEN_TAILS: улучшить critical_auto фильтры | проверить кэш после рестарта | none"
        )
        r1 = ot.ingest_from_summary(self.uid, summary_1, source_ref="l1:s1", now=self.t0)
        self.assertEqual(len(r1["added"]), 2)
        t1, t2 = r1["added"]

        # Re-mentioning t2 first raises mention_count to 2; next L1 closes t1 and leaves t2 untouched -> t2 stays open at age=1
        r_ref = ot.ingest_from_summary(self.uid, "OPEN_TAILS: проверить кэш после рестарта", source_ref="l1:s1b", now=self.t0 + timedelta(minutes=30))
        self.assertEqual(r_ref["refreshed"], [t2])

        summary_2 = f"Закрыли первый хвост.\nCLOSED_TAILS: {t1}"
        r2 = ot.ingest_from_summary(self.uid, summary_2, source_ref="l1:s2", now=self.t0 + timedelta(hours=1))
        self.assertEqual(r2["closed"], [t1])
        rows = {r[0]: r for r in self._all_rows()}
        self.assertEqual(rows[t1][4], "done")
        self.assertEqual(rows[t2][4], "open")
        self.assertEqual(rows[t2][6], 1)  # l1_cycles_age incremented, stays open since mention_count>=2

        # Re-mentioning t2 refreshes it and resets l1_cycles_age to 0
        summary_3 = "OPEN_TAILS: проверить кэш после рестарта"
        r3 = ot.ingest_from_summary(self.uid, summary_3, source_ref="l1:s3", now=self.t0 + timedelta(hours=2))
        self.assertEqual(r3["refreshed"], [t2])
        rows = {r[0]: r for r in self._all_rows()}
        self.assertEqual(rows[t2][6], 0)

    # 4. Secret scrubbing & length cap
    def test_secret_scrubbing_and_length_cap(self):
        bad_cases = [
            "обновить sk_live_1234567890abcdef на проде",
            "проверить Bearer eyJhbGciOiJIUzI1NiJ9 токен",
            "сохранить api_key=abcd12345678 в конфиг",
            "написать на admin@example.com завтра",
            "проверить https://internal.example.com/admin",
            "починить сервер 192.168.1.42",
            "пароль = MySecret998877 поменять",
        ]
        for txt in bad_cases:
            tid, act = ot.add_tail(self.uid, txt, now=self.t0)
            self.assertEqual((tid, act), ("", "skipped"), f"Should have rejected secret/PII: {txt}")

        long_txt = "проверить " + ("длинный текст обсуждения " * 8)
        tid, act = ot.add_tail(self.uid, long_txt, now=self.t0)
        self.assertEqual(act, "added")
        row = self._all_rows()[0]
        self.assertLessEqual(len(row[3]), ot.MAX_TAIL_CHARS)

    # 5. Dedup vs board_items (including explicit "close T184" exception)
    def test_dedup_against_board_items(self):
        board.act(self.uid, item_id="T184", action="add", kind="task", title="Проверить деплой роутера на сервере", project="skv")
        board.act(self.uid, item_id="T185", action="add", kind="task", title="Старая задача", project="skv")
        board.act(self.uid, item_id="T185", action="done", result="Выполнено полностью")

        # Duplicate of open board task -> skipped
        tid_dup, act_dup = ot.add_tail(self.uid, "Проверить деплой роутера на сервере", project="skv", now=self.t0)
        self.assertEqual((tid_dup, act_dup), ("", "skipped"))

        # Tail referencing already closed T185 -> skipped
        tid_closed, act_closed = ot.add_tail(self.uid, "закрыть T185 после проверки", project="skv", now=self.t0)
        self.assertEqual((tid_closed, act_closed), ("", "skipped"))

        # Explicit "close T184" tail while T184 is STILL OPEN -> ALLOWED!
        tid_ok, act_ok = ot.add_tail(self.uid, "закрыть T184 после проверки деплоя", project="skv", now=self.t0)
        self.assertEqual(act_ok, "added")
        self.assertTrue(tid_ok.startswith("tl_"))

        # Drifted open board work cited by T-id is allowed.
        tid_drift, act_drift = ot.add_tail(self.uid, "T184 drifted after the deploy check", project="skv", now=self.t0)
        self.assertEqual(act_drift, "added")
        self.assertTrue(tid_drift.startswith("tl_"))

        # Title overlap with an explicit T-id must not Jaccard-drop the tail.
        tid_ov, act_ov = ot.add_tail(
            self.uid, "T184: Проверить деплой роутера на сервере", project="skv", now=self.t0
        )
        self.assertIn(act_ov, ("added", "refreshed"))
        self.assertTrue(tid_ov.startswith("tl_"))

    # 6. Auto-close on board done/cancel & auto-promote on board add
    def test_board_act_hooks_auto_close_and_promote(self):
        board.act(self.uid, item_id="T200", action="add", kind="task", title="Отдельный таск", project="skv")
        t_close, _ = ot.add_tail(self.uid, "закрыть T200 после релиза", project="skv", now=self.t0)
        t_prom, _ = ot.add_tail(self.uid, "добавить метрики задержки очередей", project="skv", now=self.t0)

        # Closing T200 on board auto-closes t_close
        board.act(self.uid, item_id="T200", action="done", result="Релиз прошёл успешно")
        rows = {r[0]: r for r in self._all_rows()}
        self.assertEqual(rows[t_close][4], "done")
        self.assertEqual(rows[t_prom][4], "open")

        # Adding matching task on board auto-promotes t_prom
        added = board.act(self.uid, action="add", kind="task", title="добавить метрики задержки очередей", project="skv")
        rows = {r[0]: r for r in self._all_rows()}
        self.assertEqual(rows[t_prom][4], "promoted")
        self.assertEqual(rows[t_prom][5], added["id"])

        # Cancel hook also auto-closes
        board.act(self.uid, item_id="T201", action="add", kind="task", title="Другой таск", project="skv")
        t_canc, _ = ot.add_tail(self.uid, "close T201 after testing", project="skv", now=self.t0)
        board.act(self.uid, item_id="T201", action="cancel", result="Не актуально")
        rows = {r[0]: r for r in self._all_rows()}
        self.assertEqual(rows[t_canc][4], "done")

    # 7. chain_id isolation
    def test_chain_id_isolation(self):
        ta, _ = ot.add_tail(self.uid, "хвост в ветке альфа", chain_id="chain_a", now=self.t0)
        tb, _ = ot.add_tail(self.uid, "хвост в ветке бета", chain_id="chain_b", now=self.t0)

        rev_a = ot.active_for_review(self.uid, chain_id="chain_a", now=self.t0)
        rev_b = ot.active_for_review(self.uid, chain_id="chain_b", now=self.t0)
        self.assertEqual([x["id"] for x in rev_a], [ta])
        self.assertEqual([x["id"] for x in rev_b], [tb])

        # Closing ta from chain_b must NOT touch ta
        resp = {"verdict": "pass", "saved": True}
        ot.apply(resp, self.uid, ctx={"chain": "chain_b", "note": f"tail done {ta}"}, st={}, turn_no=1, now=self.t0)
        self.assertFalse(resp["tail_result"]["ok"])
        self.assertEqual(len(ot.active_for_review(self.uid, chain_id="chain_a", now=self.t0)), 1)

    # 8. Note shortcuts & board.parse_note noop
    def test_note_shortcuts_and_board_noop(self):
        for n in ("tail: проверить логи", "tail done tl_123456", "tail drop tl_123456", "tail promote tl_123456"):
            self.assertEqual(board.parse_note(n), {"op": "noop"})

        st = {}
        # tail: <text>
        r_add = {"verdict": "pass", "saved": True}
        ot.apply(r_add, self.uid, ctx={"note": "tail: проверить кэш индексации", "active_project": "skv"}, st=st, turn_no=1, now=self.t0)
        self.assertTrue(r_add["tail_result"]["ok"])
        tid1 = r_add["tail_result"]["id"]

        # tail done <id>
        r_done = {"verdict": "pass", "saved": True}
        ot.apply(r_done, self.uid, ctx={"note": f"tail done {tid1}"}, st=st, turn_no=2, now=self.t0)
        self.assertEqual(r_done["tail_result"], {"op": "done", "id": tid1, "ok": True})

        # tail drop <id>
        tid2, _ = ot.add_tail(self.uid, "мелкий отбрасываемый хвост", project="skv", now=self.t0)
        r_drop = {"verdict": "pass", "saved": True}
        ot.apply(r_drop, self.uid, ctx={"note": f"tail drop {tid2}"}, st=st, turn_no=3, now=self.t0)
        self.assertEqual(r_drop["tail_result"], {"op": "drop", "id": tid2, "ok": True})

        # tail promote <id>
        tid3, _ = ot.add_tail(self.uid, "сделать миграцию схемы таблицы", project="skv", now=self.t0)
        r_prom = {"verdict": "pass", "saved": True}
        ot.apply(r_prom, self.uid, ctx={"note": f"tail promote {tid3}", "active_project": "skv"}, st=st, turn_no=4, now=self.t0)
        self.assertTrue(r_prom["tail_result"]["ok"])
        self.assertTrue(r_prom["tail_result"]["board_item_id"])
        rows = {r[0]: r for r in self._all_rows()}
        self.assertEqual(rows[tid1][4], "done")
        self.assertEqual(rows[tid2][4], "dismissed")
        self.assertEqual(rows[tid3][4], "promoted")
        self.assertEqual(rows[tid3][5], r_prom["tail_result"]["board_item_id"])

    # 9. Caps (5 active / 3 shown) & TTL/decay (7d, 3 L1 cycles, 3 shows)
    def test_caps_and_ttl_decay(self):
        # Adding 6 distinct tails -> oldest fades, only 5 remain open
        distinct_texts = [
            "настроить резервное копирование базы данных",
            "обновить сертификат домена перед продлением",
            "проверить скорость индексации поиска документов",
            "добавить ограничение частоты запросов шлюза",
            "починить форматирование экспорта отчётов csv",
            "разобрать предупреждения линтера в роутере",
        ]
        ids = []
        for i, txt in enumerate(distinct_texts):
            tid, act = ot.add_tail(
                self.uid,
                txt,
                now=self.t0 + timedelta(minutes=i),
            )
            self.assertEqual(act, "added")
            ids.append(tid)
        rows = {r[0]: r for r in self._all_rows()}
        self.assertEqual(rows[ids[0]][4], "faded")
        self.assertEqual(sum(1 for r in rows.values() if r[4] == "open"), ot.MAX_ACTIVE_TAILS)

        # Surfacing shows max 3 items
        st = {}
        resp = {"verdict": "pass", "saved": True}
        ot.apply(resp, self.uid, ctx={"message": "продолжим"}, st=st, turn_no=1, step_one=True, now=self.t0 + timedelta(minutes=10))
        self.assertIn("open_tails", resp)
        self.assertEqual(len(resp["open_tails"]["items"]), ot.MAX_SHOWN_TAILS)
        self.assertIn("hint", resp["open_tails"])

        # After TAIL_MAX_SHOWS=2 shows -> those 3 tails auto-fade on next expire
        r = {"verdict": "pass", "saved": True}
        ot.apply(r, self.uid, ctx={"message": "продолжим"}, st=st, turn_no=2, step_one=True, now=self.t0 + timedelta(minutes=12))
        self.assertNotIn("hint", r["open_tails"])  # hint sent only once per session
        faded_n = ot.expire_stale(self.uid, now=self.t0 + timedelta(minutes=20))
        self.assertEqual(faded_n, 3)

        # Remaining 2 single-mention open tails were never shown: they stay open.
        ot.ingest_from_summary(self.uid, "Обычный L1 номер 0", is_l1=True, now=self.t0 + timedelta(hours=1))
        leftover = ot.active_for_review(self.uid, now=self.t0 + timedelta(hours=5))
        self.assertEqual(len(leftover), 2)

        # 7-day TTL does not fade a tail that was never shown.
        tid_old, _ = ot.add_tail(self.uid, "старый хвост недельной давности", now=self.t0)
        self.assertGreaterEqual(len(ot.active_for_review(self.uid, now=self.t0 + timedelta(days=6))), 1)
        still = {r["id"] for r in ot.active_for_review(self.uid, now=self.t0 + timedelta(days=7, seconds=1))}
        self.assertIn(tid_old, still)
        rows = {r[0]: r for r in self._all_rows()}
        self.assertEqual(rows[tid_old][4], "open")
        self.assertEqual(rows[tid_old][7], 0)

    # 10. 0 tokens on normal mid-task turns & Step 2; surfacing on 4 boundary triggers + cooldown/fatigue
    def test_boundary_triggers_zero_noise_and_fatigue(self):
        ot.add_tail(self.uid, "проверить таймауты в воркере", now=self.t0)
        st = {}

        # Normal mid-task turn -> 0 tokens (no open_tails key)
        r_mid = {"verdict": "pass", "saved": True}
        ot.apply(r_mid, self.uid, ctx={"message": "исправь строку 42 в парсере"}, st=st, turn_no=5, now=self.t0)
        self.assertNotIn("open_tails", r_mid)

        # Step 2 -> 0 tokens even on a trigger
        r_s2 = {"verdict": "pass", "saved": True}
        ot.apply(r_s2, self.uid, ctx={"message": "что дальше?"}, st=st, turn_no=6, step_one=True, is_second_turn=True, now=self.t0)
        self.assertNotIn("open_tails", r_s2)

        # shape_second_turn strips open_tails; _TRIM_KEYS contains open_tails; PROTECTED does NOT
        self.assertIn("open_tails", tl.SECOND_TURN_STRIP_KEYS)
        self.assertIn("open_tails", tl._TRIM_KEYS)
        self.assertNotIn("open_tails", tl.PROTECTED)
        shaped = tl.shape_second_turn(
            {"open_tails": {"trigger": "step_one", "items": ["x"]}, "seal": "S"},
            answer="готово",
            strip_context=True,
        )
        self.assertNotIn("open_tails", shaped)

        # Trigger 1: task_close at turn 10 -> surfaces
        r_tc1 = {"verdict": "pass", "saved": True}
        ot.apply(r_tc1, self.uid, ctx={"message": "готово", "task_done": True}, st=st, turn_no=10, now=self.t0)
        self.assertEqual(r_tc1["open_tails"]["trigger"], "task_close")

        # Within normal cooldown (turn 15, diff=5 < 10) -> suppressed
        r_cool = {"verdict": "pass", "saved": True}
        ot.apply(r_cool, self.uid, ctx={"message": "готово", "task_done": True}, st=st, turn_no=15, now=self.t0)
        self.assertNotIn("open_tails", r_cool)

        # Trigger 2: idle_delta at turn 20 (diff=10 >= 10) -> surfaces (ignore streak becomes 1)
        r_idle = {"verdict": "pass", "saved": True}
        ot.apply(r_idle, self.uid, ctx={"message": "привет"}, st=st, turn_no=20, idle_due=True, now=self.t0)
        self.assertEqual(r_idle["open_tails"]["trigger"], "idle_delta")

        # Add a fresh tail so the first one doesn't fade on 3rd show before we test fatigue
        ot.add_tail(self.uid, "обновить конфиг кэширования", now=self.t0 + timedelta(minutes=1))

        # Turn 30 (diff=10): ignore streak becomes 2 -> fatigue cooldown = 25 -> SUPPRESSED!
        r_fat = {"verdict": "pass", "saved": True}
        ot.apply(r_fat, self.uid, ctx={"message": "готово", "task_done": True}, st=st, turn_no=30, now=self.t0)
        self.assertNotIn("open_tails", r_fat)
        self.assertGreaterEqual(st.get("tail_ignore_streak", 0), ot.TAIL_FATIGUE_THRESHOLD)

        # Trigger 3: explicit next_intent ("что дальше?") bypasses cooldown
        r_next = {"verdict": "pass", "saved": True}
        ot.apply(r_next, self.uid, ctx={"message": "что дальше делаем?"}, st=st, turn_no=31, now=self.t0)
        self.assertEqual(r_next["open_tails"]["trigger"], "next_intent")

        # Trigger 4: step_one resets fatigue streak and surfaces
        r_s1 = {"verdict": "pass", "saved": True}
        ot.apply(r_s1, self.uid, ctx={"message": "поехали"}, st=st, turn_no=32, step_one=True, now=self.t0)
        self.assertEqual(r_s1["open_tails"]["trigger"], "step_one")
        self.assertEqual(st.get("tail_ignore_streak"), 0)

    # 11. Hard suppression guards (verdict=revise, topic_mode=chat, mandatory>=2, heavy slot)
    def test_hard_suppression_guards(self):
        ot.add_tail(self.uid, "проверить алерты мониторинга", now=self.t0)
        for label, kwargs, ctx in [
            ("revise", {"step_one": True}, {"message": "что дальше?"}),
            ("chat", {"step_one": True}, {"message": "что дальше?", "topic_mode": "chat"}),
            ("mandatory>=2", {"step_one": True, "mandatory_count": 2}, {"message": "что дальше?"}),
            ("heavy_slot", {"step_one": False, "is_heavy_slot": True}, {"message": "что дальше?"}),
        ]:
            resp = {"verdict": "revise" if label == "revise" else "pass", "saved": True}
            ot.apply(resp, self.uid, ctx=ctx, st={}, turn_no=50, now=self.t0, **kwargs)
            self.assertNotIn("open_tails", resp, f"Should be suppressed for {label}")


if __name__ == "__main__":
    unittest.main()
