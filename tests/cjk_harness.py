"""Shared fixture + capture for the CJK non-regression snapshot. No CJK logic here."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from unittest.mock import patch

UID = "u_cjk_reg"
FROZEN_TS = 1766832000.0  # 2026-12-27 12:00:00 UTC

EVENTS = [
    ("e01", "2026-11-01 10:00", "dialogue",
     "Обсуждали серверы и настройки поиска. Проверили фильтры шума на русском тексте."),
    ("e02", "2026-11-01 11:00", "dialogue",
     "Нужно сделать резервное копирование базы данных вечером перед выкаткой."),
    ("e03", "2026-11-02 09:15", "dialogue",
     "Q: How do we fuse vector and FTS?\nA: Weighted RRF with COS_BEFORE_FUSION at 0.35."),
    ("e04", "2026-11-02 12:00", "dialogue",
     "FastAPI worker timeout fix landed in main after the launch meeting."),
    ("e05", "2026-11-03 08:00", "dialogue",
     "Настроили FastAPI и SQLite на сервере. Проверили поиск."),
    ("e06", "2026-11-03 09:00", "dialogue",
     "Enabled SKV_CORE_RRF2 and w_words_latin for COS_BEFORE_FUSION."),
    ("e07", "2026-11-02 18:30", "dialogue",
     "Meeting on 2026-11-02 about the launch window and rollout."),
    ("e08", "2026-11-04 07:00", "dialogue",
     "【важно】 проверить сервер перед выкаткой и не трогать events_fts_stem."),
    ("e09", "2026-11-04 08:00", "dialogue",
     "def fts_ranked(uid, query, limit=30): uses events_fts_stem and bm25."),
    ("e10", "2026-11-05 10:00", "dialogue",
     "Когда мы говорили про память агентов и критические факты на линии?"),
    ("e11", "2026-11-05 11:00", "dialogue",
     "Q: What is rare_df?\nA: Document frequency threshold 0.02 for rare terms."),
    ("e12", "2026-11-06 12:00", "dialogue",
     "Письмо серверу: сервера сервером серверу — одна тема про железо."),
    ("e13", "2026-11-06 13:00", "dialogue",
     "Please check the фильтр after restart of the worker process."),
    ("e14", "2026-11-07 09:00", "dialogue",
     "см. (важно) и [critical] в профиле пользователя, не в коде."),
    ("e15", "2026-11-07 10:00", "dialogue",
     "ok, next we ship the hybrid() path and grouped() parents."),
    ("e16", "2026-11-08 10:00", "dialogue",
     "Long note: COS_BEFORE_FUSION stays 0.35 while поиск и фильтры шума stay Russian-first."),
    ("e17", "2026-11-08 11:00", "decision",
     "Решение: не менять events_fts и Drive index. Только отдельная таблица если понадобится."),
    ("e18", "2026-11-09 09:00", "dialogue",
     "snake_case identifiers: search_v2, fts_ranked, query_terms, text_search."),
    ("e19", "2026-11-09 10:00", "dialogue",
     "English Q/A: the worker uses unicode61 tokenchars '_' for FTS5."),
    ("e20", "2026-11-10 10:00", "dialogue",
     "Смешанный запрос: check фильтры and the server before 2026-11-02."),
]

QUERIES = [
    "сервер",
    "сервера",
    "поиска",
    "фильтры шума",
    "резервное копирование",
    "How do we fuse vector",
    "COS_BEFORE_FUSION",
    "FastAPI worker timeout",
    "FastAPI и SQLite",
    "SKV_CORE_RRF2",
    "w_words_latin",
    "2026-11-02",
    "【важно】",
    "проверить сервер",
    "events_fts_stem",
    "память агентов",
    "rare_df",
    "Document frequency",
    "серверу",
    "фильтр after restart",
    "(важно)",
    "critical",
    "fts_ranked",
    "выкаткой",
    "launch",
    "weighted RRF",
    "0.35",
    "настройки поиска",
    "FastAPI",
    "SQLite",
    "что мы обсуждали",
    "when did the meeting",
]


def eid(i):
    return "%s::%s" % (UID, i)


def build_db(path):
    c = sqlite3.connect(path)
    c.execute(
        "CREATE TABLE event_metadata ("
        "event_id TEXT PRIMARY KEY, time_str TEXT, kind TEXT, source TEXT, "
        "raw_dialogue TEXT, essence TEXT, status TEXT)"
    )
    c.execute(
        "CREATE TABLE summary_l1 ("
        "session_id TEXT, topic TEXT, summary_text TEXT, created_at TEXT, "
        "from_rowid INTEGER, to_rowid INTEGER)"
    )
    c.execute(
        "CREATE TABLE summary_l2_blocks ("
        "id INTEGER PRIMARY KEY, period_key TEXT, period_from TEXT, period_to TEXT, "
        "from_rowid INTEGER, to_rowid INTEGER, text TEXT)"
    )
    for i, ts, kind, raw in EVENTS:
        c.execute(
            "INSERT INTO event_metadata(event_id, time_str, kind, source, raw_dialogue, essence, status) "
            "VALUES (?,?,?,?,?,?,?)",
            (eid(i), ts, kind, "personal", raw, raw[:80], "active"),
        )
    c.commit()
    c.close()


@contextmanager
def search_env(db_dir, cjk=None):
    from app import semantic as sem
    from app import search_v2 as v2
    from app import search_text as st
    env = {}
    if cjk is None:
        env["pop"] = "SKV_CJK"
    else:
        env["SKV_CJK"] = str(cjk)
    extra = {"SKV_CORE_FTSQA": "0", "SKV_CORE_RRF2": "0", "SKV_PASSAGE_RR": "0", "SKV_SIGNAL_LOG": "0"}
    with patch.object(sem, "BASE_DIR", db_dir), \
         patch.object(v2, "cfg", lambda: {
             "search_v2": True, "vec_k": 50, "w_vec": 1.0, "w_words": 0.5,
             "w_words_rare": 1.0, "w_words_latin": 2.0, "rare_df": 0.02,
             "min_cos": 0.40, "weak_cos": 0.50, "common_df": 0.25, "fts_limit": 30,
             "chunks": False, "l1_v2": False, "cjk_search": True,
         }), \
         patch.dict(os.environ, extra, clear=False), \
         patch("time.time", return_value=FROZEN_TS):
        if cjk is None:
            os.environ.pop("SKV_CJK", None)
        else:
            os.environ["SKV_CJK"] = str(cjk)
        yield v2, st


def _round_pairs(pairs):
    return [[e, round(float(s), 8)] for e, s in (pairs or [])]


def capture(v2, st, uid=UID):
    rows = []
    for q in QUERIES:
        qt = v2.query_terms(q)
        fts, rare = v2.fts_ranked(uid, q, limit=30)
        hyb, hrare = v2.hybrid(uid, q, top_k=20)
        grp = v2.grouped(uid, q, top_k=8)
        txt = st.text_search(uid, q, top_k=8)
        rows.append({
            "q": q,
            "query_terms": [list(x) for x in qt],
            "fts_ranked": {"hits": _round_pairs(fts), "rare": rare},
            "hybrid": {"hits": _round_pairs(hyb), "rare": hrare},
            "grouped": json.loads(json.dumps(grp, ensure_ascii=False, default=str)),
            "text_search": json.loads(json.dumps(txt, ensure_ascii=False, default=str)),
        })
    return rows


def cjk_tables(db_path):
    c = sqlite3.connect(db_path)
    names = [r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE name LIKE 'events_fts_cjk%'"
    )]
    c.close()
    return names
