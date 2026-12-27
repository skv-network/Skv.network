"""Purely additive CJK FTS5 path. Non-CJK queries never import-run this work:

has_cjk() is False -> fts_ranked / missing_terms keep the old bodies.
"""
from __future__ import annotations

import os
import re
import sqlite3
import unicodedata

from app.search_v2 import STOP, stem, cfg as _cfg, _db

_CJK_DETECT_RE = re.compile(
    r"["
    r"\u1100-\u11ff"
    r"\u3005\u3006"
    r"\u3041-\u3096\u309d-\u309f"
    r"\u30a1-\u30fa\u30fc-\u30ff\u31f0-\u31ff\uff66-\uff9f"
    r"\u3131-\u318e\ua960-\ua97f\uac00-\ud7a3\ud7b0-\ud7ff"
    r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    r"\U00020000-\U0002ee5f"
    r"]"
)

_CJK_SCAN_RE = re.compile(
    r"(?P<han>[\u3005\u3006\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002ee5f]+)"
    r"|(?P<kata>[\u30a1-\u30fa\u30fc-\u30ff\u31f0-\u31ff]+)"
    r"|(?P<hira>[\u3041-\u3096\u309d-\u309f]+)"
    r"|(?P<hang>[\uac00-\ud7a3\u3131-\u318e\u1100-\u11ff\ua960-\ua97f\ud7b0-\ud7ff]+)"
    r"|(?P<word>[A-Za-z0-9_]+|[А-Яа-яЁё]+|[^\W_]+)",
    re.UNICODE,
)

STOP_JA_HIRA = frozenset({
    "する", "した", "して", "され", "せず", "できる", "です", "ます", "まし", "でした",
    "ない", "なかっ", "ある", "あり", "いる", "いた", "いて", "なる", "なっ", "れる", "られる",
    "から", "まで", "より", "など", "という", "といった", "について", "として", "による", "ため",
    "こと", "もの", "ところ", "よう", "そう", "これ", "それ", "あれ", "この", "その", "あの",
    "った", "んだ", "ても", "でも", "けれど", "だけ", "ばかり",
})
STOP_KO = frozenset({
    "은", "는", "이", "가", "을", "를", "의", "에", "에서", "에게", "께", "로", "으로",
    "와", "과", "도", "만", "부터", "까지", "처럼", "보다", "하고", "이나", "나", "며", "고",
    "이다", "입니다", "하는", "했다", "합니다", "있는", "없는", "되는", "같은", "위한", "대한",
})
STOP_ZH = frozenset({"的", "了", "在", "是", "我", "有", "和", "就", "不", "都", "一", "个", "也", "很", "吗", "呢", "吧"})


def cjk_enabled():
    env = (os.environ.get("SKV_CJK") or "").strip().lower()
    if env in ("0", "false", "off", "no"):
        return False
    if env in ("1", "true", "on", "yes"):
        return True
    return bool(_cfg().get("cjk_search", True))


def has_cjk(text: str) -> bool:
    if not cjk_enabled():
        return False
    return bool(text and _CJK_DETECT_RE.search(text))


def _bigrams(s: str) -> list[str]:
    return [s[i:i + 2] for i in range(len(s) - 1)]


def cjk_index_text(text: str) -> str:
    norm = unicodedata.normalize("NFKC", text or "")
    out = []
    for m in _CJK_SCAN_RE.finditer(norm):
        kind = m.lastgroup
        s = m.group(0)
        if kind == "word":
            out.append(stem(s))
        elif kind == "hira":
            if len(s) >= 2 and s not in STOP_JA_HIRA:
                out.extend(_bigrams(s))
        elif kind == "hang":
            if s in STOP_KO:
                continue
            if len(s) >= 2:
                out.extend(b for b in _bigrams(s) if b not in STOP_KO)
            out.extend(ch for ch in dict.fromkeys(s) if ch not in STOP_KO)
        else:
            if len(s) >= 2:
                out.extend(_bigrams(s))
            out.extend(ch for ch in dict.fromkeys(s) if ch not in STOP_ZH)
    return " ".join(out)


def query_terms_cjk(q: str):
    """[(orig_run, token, is_latin_term, is_cjk_tok, unit_id)] unique by token."""
    norm = unicodedata.normalize("NFKC", q or "")
    out, seen = [], set()
    unit_id = 0
    for m in _CJK_SCAN_RE.finditer(norm):
        kind, t = m.lastgroup, m.group(0)
        if kind == "word":
            lo = t.lower()
            if lo in STOP or (len(lo) < 3 and not any(ch.isdigit() for ch in lo)):
                continue
            s = stem(t)
            if s in seen:
                continue
            seen.add(s)
            latin = bool(re.fullmatch(r"[A-Za-z0-9_]+", t)) and (
                "_" in t or t.isupper() or any(c.isdigit() for c in t) or t[:1].isupper()
            )
            unit_id += 1
            out.append((t, s, latin, False, unit_id))
        elif kind == "hira":
            if len(t) < 2 or t in STOP_JA_HIRA:
                continue
            toks = [b for b in _bigrams(t) if b not in STOP_JA_HIRA and b not in seen]
            if toks:
                unit_id += 1
                for b in toks:
                    seen.add(b)
                    out.append((t, b, False, True, unit_id))
        elif kind == "hang":
            if t in STOP_KO:
                continue
            raw_toks = [t] if len(t) == 1 else [b for b in _bigrams(t) if b not in STOP_KO]
            toks = [b for b in raw_toks if b not in seen]
            if toks:
                unit_id += 1
                for b in toks:
                    seen.add(b)
                    out.append((t, b, False, True, unit_id))
        else:
            if len(t) == 1 and t in STOP_ZH:
                continue
            raw_toks = [t] if len(t) == 1 else _bigrams(t)
            toks = [b for b in raw_toks if b not in seen]
            if toks:
                unit_id += 1
                for b in toks:
                    seen.add(b)
                    out.append((t, b, False, True, unit_id))
    return out


def _state_int(conn, k, default=0):
    row = conn.execute("SELECT v FROM events_fts_cjk_state WHERE k=?", (k,)).fetchone()
    return int(row[0]) if row else int(default)


def sync_cjk(conn):
    conn.execute(
        'CREATE VIRTUAL TABLE IF NOT EXISTS events_fts_cjk '
        "USING fts5(event_id UNINDEXED, body, tokenize=\"unicode61 tokenchars '_'\")"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS events_fts_cjk_state (k TEXT PRIMARY KEY, v INTEGER)")
    last = _state_int(conn, "rowid")
    try:
        rows = conn.execute(
            "SELECT rowid, event_id, raw_dialogue, coalesce(essence,'') FROM event_metadata WHERE rowid > ? ORDER BY rowid",
            (last,),
        ).fetchall()
        wide = True
    except sqlite3.OperationalError:
        rows = conn.execute(
            "SELECT rowid, event_id, raw_dialogue FROM event_metadata WHERE rowid > ? ORDER BY rowid",
            (last,),
        ).fetchall()
        wide = False
    rows_all = rows
    fresh = [r for r in rows if not (r[2] or "").startswith("[archived]")]
    have = set()
    eids = [r[1] for r in fresh if r[1]]
    if eids:
        try:
            marks = ",".join("?" * len(eids))
            have = {r[0] for r in conn.execute(
                "SELECT event_id FROM events_fts_cjk WHERE event_id IN (%s)" % marks, eids
            )}
        except sqlite3.Error:
            have = set()
    rows = [r for r in fresh if r[1] not in have]
    cjk_docs = _state_int(conn, "cjk_docs")
    if rows:
        def _body(r):
            raw = r[2] or ""
            try:
                from app.ctx_v2 import index_text
                raw = index_text(raw)
            except Exception:
                pass
            src = raw
            if wide:
                try:
                    from app.gloss_note import fts_body
                    src = fts_body(r[3], raw)
                except Exception:
                    src = raw
            return src, cjk_index_text(src)

        payload = []
        extra_cjk = 0
        for r in rows:
            src, body = _body(r)
            payload.append((r[1], body))
            if has_cjk(src):
                extra_cjk += 1
        conn.executemany("INSERT INTO events_fts_cjk(event_id, body) VALUES (?,?)", payload)
        if extra_cjk:
            cjk_docs += extra_cjk
            conn.execute("INSERT OR REPLACE INTO events_fts_cjk_state VALUES ('cjk_docs', ?)", (cjk_docs,))
    if rows_all:
        conn.execute("INSERT OR REPLACE INTO events_fts_cjk_state VALUES ('rowid', ?)", (rows_all[-1][0],))
        conn.commit()


def build_fts_cjk(db_path):
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        sync_cjk(conn)
        n = conn.execute("SELECT count(*) FROM events_fts_cjk").fetchone()[0]
        conn.execute("INSERT INTO events_fts_cjk(events_fts_cjk) VALUES('integrity-check')")
        return n
    finally:
        conn.close()


def _df_den(is_cjk, n_cjk, n_all):
    return max(int(n_cjk if is_cjk else n_all), 20)


def fts_ranked_cjk(uid, query, limit=30):
    c = _cfg()
    terms = query_terms_cjk(query)
    if not terms:
        return [], False
    try:
        conn = sqlite3.connect(_db(uid), timeout=10)
    except Exception:
        return [], False
    try:
        sync_cjk(conn)
        n_all = conn.execute("SELECT count(*) FROM events_fts_cjk").fetchone()[0] or 1
        n_cjk = _state_int(conn, "cjk_docs") or 0
        scored = []
        for orig, tok, latin, is_cjk, uidn in terms:
            df = conn.execute(
                "SELECT count(*) FROM events_fts_cjk WHERE events_fts_cjk MATCH ?",
                ('"' + tok.replace('"', "") + '"',),
            ).fetchone()[0]
            den = _df_den(is_cjk, n_cjk, n_all)
            scored.append((orig, tok, latin, is_cjk, uidn, df, df / den))
        cjk_sc = [x for x in scored if x[3]]
        non_sc = [x for x in scored if not x[3]]

        def _filter(xs):
            use = [x for x in xs if x[5] > 0 and x[6] <= c["common_df"]]
            if use:
                return use
            nz = [x for x in xs if x[5] > 0]
            if not nz:
                return []
            nz.sort(key=lambda x: x[5])
            rarest_u = nz[0][4]
            keep = [x for x in nz if x[4] == rarest_u][:4]
            return keep or nz[:1]

        use_cjk = _filter(cjk_sc)
        use_non = _filter(non_sc)
        use = use_cjk + use_non
        if not use:
            return [], False
        rare_cjk = [x for x in use_cjk if x[6] <= c["rare_df"]]
        rare_non = [x for x in use_non if x[2] or x[6] <= c["rare_df"]]
        n_units = len({x[4] for x in use})
        rare = 2 if any(x[2] for x in use) else (1 if (rare_cjk or rare_non or n_units <= 2) else 0)
        picked_cjk = rare_cjk or use_cjk
        picked_non = rare_non or use_non
        if rare_cjk or rare_non:
            use = picked_cjk + picked_non
        expr = " OR ".join('"' + x[1].replace('"', "") + '"' for x in use[:24])
        from app import search_line as _ln
        line_sql = _ln.attach_vis(conn)
        rows = conn.execute(
            "SELECT event_id, bm25(events_fts_cjk) FROM events_fts_cjk WHERE events_fts_cjk MATCH ? "
            "AND event_id IN (SELECT event_id FROM event_metadata) %s "
            "ORDER BY bm25(events_fts_cjk) LIMIT ?" % line_sql,
            (expr, limit),
        ).fetchall()
    except Exception as e:
        print(f"[search_v2] fts_cjk failed: {e}", flush=True)
        return [], False
    finally:
        conn.close()
    out, seen = [], set()
    for eid, sc in rows:
        if eid not in seen:
            seen.add(eid)
            out.append((eid, float(-sc)))
    return out, rare


def missing_terms_cjk(uid, query):
    terms = query_terms_cjk(query)
    if not terms:
        return []
    try:
        conn = sqlite3.connect(_db(uid), timeout=10)
    except Exception:
        return []
    try:
        sync_cjk(conn)
        by_unit = {}
        for orig, tok, _lat, _cjk, uidn in terms:
            by_unit.setdefault(uidn, {"orig": orig, "toks": []})
            by_unit[uidn]["toks"].append(tok)
        miss = []
        for uidn, rec in by_unit.items():
            hit = False
            for tok in rec["toks"]:
                if conn.execute(
                    "SELECT 1 FROM events_fts_cjk WHERE events_fts_cjk MATCH ? LIMIT 1",
                    ('"' + tok.replace('"', "") + '"',),
                ).fetchone():
                    hit = True
                    break
            if not hit and rec["orig"] not in miss:
                miss.append(rec["orig"])
        return miss
    except Exception:
        return []
    finally:
        conn.close()


def snippet_cjk(raw, q, chars=380):
    from app.recall_polish import clean
    t = unicodedata.normalize("NFKC", clean(raw or "") or "")
    lo = t.lower()
    pos = 0
    best = None
    for orig, tok, *_rest in query_terms_cjk(q):
        for needle in (orig, tok):
            n = unicodedata.normalize("NFKC", needle or "").lower()
            if not n:
                continue
            i = lo.find(n)
            if i >= 0 and (best is None or i < best):
                best = i
    if best is not None:
        pos = max(0, best - 60)
    s = t[pos:pos + chars].replace("\n", " ")
    return ("…" if pos else "") + s + ("…" if pos + chars < len(t) else "")


def cjk_table_exists(conn) -> bool:
    try:
        return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name='events_fts_cjk'").fetchone())
    except Exception:
        return False
