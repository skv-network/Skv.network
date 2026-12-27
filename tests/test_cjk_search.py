"""Section 5B: Japanese, Korean, Chinese, mixed CJK keyword search."""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unicodedata
import unittest
from unittest.mock import patch

from tests.cjk_harness import FROZEN_TS, search_env


def _eid(uid, i):
    return "%s::%s" % (uid, i)


class CjkSearch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cjk_s_")
        self.uid = "u_cjk_s"
        self.db = os.path.join(self.tmp, self.uid + ".db")
        c = sqlite3.connect(self.db)
        c.execute(
            "CREATE TABLE event_metadata ("
            "event_id TEXT PRIMARY KEY, time_str TEXT, kind TEXT, source TEXT, "
            "raw_dialogue TEXT, essence TEXT, status TEXT)"
        )
        c.execute(
            "CREATE TABLE summary_l1 (session_id TEXT, topic TEXT, summary_text TEXT, "
            "created_at TEXT, from_rowid INTEGER, to_rowid INTEGER)"
        )
        c.execute(
            "CREATE TABLE summary_l2_blocks (id INTEGER PRIMARY KEY, period_key TEXT, "
            "period_from TEXT, period_to TEXT, from_rowid INTEGER, to_rowid INTEGER, text TEXT)"
        )
        rows = [
            ("e01", "Q: 何を作った？\nA: 記憶を共有するサーバーを作った。"),
            ("e02", "本を読んだ。ｻｰﾊﾞｰの設定を変えた。"),
            ("e03", "コンテキストを共有するサーバーを作った。人々と時々話す。クライアント・サーバー。"),
            ("e04", "컨텍스트를 공유하는 서버를 만들었다. 웹을 배포하고 키가 만료됐다."),
            ("e05", "FastAPIとSQLiteでSKVの記憶サーバーを実装した"),
            ("e06", "SQLite를 사용해서 컨텍스트를 저장했다"),
            ("e07", "FastAPI worker timeout fix"),
            ("e08", "сервер памяти и 記憶 в одном отчёте"),
            ("e09", "我做了一个共享记忆的服务器"),
        ]
        for i, raw in rows:
            c.execute(
                "INSERT INTO event_metadata VALUES (?,?,?,?,?,?,?)",
                (_eid(self.uid, i), "2026-11-01 10:00", "dialogue", "personal", raw, raw[:60], "active"),
            )
        c.commit()
        c.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _rank(self, q):
        with search_env(self.tmp, cjk="1") as (v2, _st):
            hits, rare = v2.fts_ranked(self.uid, q, limit=10)
            hyb, hr = v2.hybrid(self.uid, q, top_k=10)
        return hits, rare, hyb

    def _ids(self, q, n=5):
        hits, _r, hyb = self._rank(q)
        self.assertTrue(hits, q)
        return [e for e, _s in hits[:n]], [e for e, _s in (hyb or [])[:n]]

    def _top(self, q):
        fts_ids, hyb_ids = self._ids(q)
        return fts_ids[0], hyb_ids[0] if hyb_ids else None

    def test_detect_excludes_cjk_punctuation(self):
        from app.search_v2 import has_cjk
        self.assertFalse(has_cjk("【важно】 проверить сервер"))
        self.assertFalse(has_cjk("FastAPI worker"))
        self.assertTrue(has_cjk("記憶"))
        self.assertTrue(has_cjk("컨텍스트"))
        self.assertTrue(has_cjk("ｻｰﾊﾞｰ"))
        self.assertTrue(has_cjk(unicodedata.normalize("NFD", "컨텍스트")))

    def test_japanese_compounds_and_katakana(self):
        e1 = _eid(self.uid, "e01")
        for q in ("記憶", "共有", "サーバー", "記憶共有", "記憶の共有"):
            fts_ids, hyb_ids = self._ids(q)
            self.assertIn(e1, fts_ids, q)
            self.assertIn(e1, hyb_ids, q)

    def test_iteration_marks_and_middle_dot(self):
        from app.search_cjk import cjk_index_text, query_terms_cjk
        idx = cjk_index_text("人々と時々。クライアント・サーバー")
        self.assertIn("人々", idx)
        self.assertIn("時々", idx)
        toks = {t for _o, t, *_r in query_terms_cjk("サーバー")}
        self.assertIn("サー", toks)
        self.assertNotIn("ト・", idx)

    def test_one_kanji_and_halfwidth_katakana(self):
        e2 = _eid(self.uid, "e02")
        for q in ("本", "読む", "サーバー"):
            top, _h = self._top(q)
            self.assertEqual(top, e2, q)

    def test_korean_particles_and_nfd(self):
        e4 = _eid(self.uid, "e04")
        for q in ("컨텍스트", "공유", "서버", "만들다", "웹", "키", unicodedata.normalize("NFD", "컨텍스트")):
            fts_ids, _h = self._ids(q)
            self.assertIn(e4, fts_ids, q)

    def test_mixed_latin_cjk(self):
        e5, e6, e7, e8 = (_eid(self.uid, x) for x in ("e05", "e06", "e07", "e08"))
        hits, rare, _h = self._rank("FastAPIとSQLite")
        self.assertEqual(hits[0][0], e5)
        self.assertEqual(rare, 2)
        hits, _r, _h = self._rank("SKVの記憶")
        self.assertEqual(hits[0][0], e5)
        hits, rare, _h = self._rank("SQLite 컨텍스트")
        self.assertEqual(hits[0][0], e6)
        self.assertEqual(rare, 2)
        hits, _r, _h = self._rank("FastAPIのタイムアウト")
        self.assertEqual(hits[0][0], e7)
        hits, _r, _h = self._rank("сервер 記憶")
        ids = [e for e, _s in hits]
        self.assertTrue(e5 in ids or e8 in ids)

    def test_chinese_side_benefit(self):
        e9 = _eid(self.uid, "e09")
        for q in ("共享", "记忆", "服务器"):
            top, _h = self._top(q)
            self.assertEqual(top, e9, q)

    def test_downstream_missing_terms_and_cover(self):
        from app.search_text import topic_cover
        from app import search_v2 as v2mod
        with search_env(self.tmp, cjk="1") as (v2, _st):
            self.assertEqual(v2.missing_terms(self.uid, "컨텍스트 공유"), [])
            cover = topic_cover("컨텍스트 공유", "컨텍스트를 공유하는 서버")
            self.assertEqual(cover, 1.0)

            def fake_hybrid(uid, query, top_k=20, vec_k=None, with_cos=False):
                words, rare = v2.fts_ranked(uid, query, limit=30)
                if with_cos:
                    return words[:top_k], rare, 0.45, bool(words)
                return words[:top_k], rare

            with patch.object(v2mod, "hybrid", fake_hybrid):
                grp = v2mod.grouped(self.uid, "컨텍스트 공유", top_k=5)
        self.assertFalse(grp.get("no_confident_match"))
        ids = [r.get("event_id") for r in grp.get("results") or []]
        self.assertIn(_eid(self.uid, "e04"), ids)

    def test_kill_switch(self):
        from app.search_v2 import has_cjk
        with patch.dict(os.environ, {"SKV_CJK": "0"}):
            self.assertFalse(has_cjk("記憶"))
        with search_env(self.tmp, cjk="0") as (v2, _st):
            hits, _r = v2.fts_ranked(self.uid, "記憶", limit=5)
            self.assertEqual(hits, [])
        c = sqlite3.connect(self.db)
        names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE name LIKE 'events_fts_cjk%'")]
        c.close()
        self.assertEqual(names, [])
