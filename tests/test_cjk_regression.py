"""Non-CJK byte-for-byte snapshot. If this fails, fix the code, never the JSON."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest

from tests.cjk_harness import UID, QUERIES, build_db, capture, cjk_tables, search_env

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SNAP = os.path.join(ROOT, "tests", "fixtures", "cjk_regression_baseline.json")


class CjkRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(SNAP, encoding="utf-8") as f:
            cls.gold = json.load(f)
        cls.assertEqual = unittest.TestCase.assertEqual

    def _run(self, cjk):
        tmp = tempfile.mkdtemp(prefix="cjk_reg_")
        try:
            db = os.path.join(tmp, UID + ".db")
            build_db(db)
            with search_env(tmp, cjk=cjk) as (v2, st):
                from app.search_v2 import has_cjk
                for q in QUERIES:
                    self.assertFalse(has_cjk(q), q)
                got = capture(v2, st)
                tables = cjk_tables(db)
            return got, tables
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_snapshot_with_cjk_disabled(self):
        got, tables = self._run(cjk="0")
        self.assertEqual(tables, [])
        self.assertEqual(got, self.gold["rows"])

    def test_snapshot_with_cjk_enabled_default(self):
        got, tables = self._run(cjk=None)
        self.assertEqual(tables, [])
        self.assertEqual(got, self.gold["rows"])

    def test_non_cjk_never_creates_cjk_tables(self):
        _, tables = self._run(cjk="1")
        self.assertEqual(tables, [])
        self.assertEqual(self.gold["n_queries"], len(QUERIES))
        self.assertGreaterEqual(len(QUERIES), 30)
