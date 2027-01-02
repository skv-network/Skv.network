"""Regression tests ensuring /api/cubes/search and turn cube delivery have no legacy fallback.

When pool-wide IDF ranking (search_deliverable_cubes) finds nothing, /api/cubes/search,
REST turn(), and MCP turn() must return zero cubes rather than falling back to the legacy
in-memory cubes_library keyword search or Qdrant vector search.

All tests run strictly against temporary SQLite databases and never touch /data/skv.
"""
import asyncio
import contextlib
import importlib
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(REPO_ROOT, "src")
MCP_DIR = os.path.join(REPO_ROOT, "mcp")
for _p in (SRC_DIR, MCP_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)


UNRELATED_QUERIES = [
    "what is the weather tomorrow in Saint Petersburg, will it rain",
    "cook dinner with potatoes and chicken for the family tonight",
]

RELEVANT_QUERY = (
    "nginx reverse proxy reload upstream timeout errors after certificate update"
)


class _FakeCache:
    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, ttl=300):
        self.store[key] = value


class _FakeResponse:
    def __init__(self):
        self.headers = {}


def _import_entries():
    """Import app.routers.entries even in host venvs without fastapi/psycopg2 installed."""
    if "app.routers.entries" in sys.modules:
        return sys.modules["app.routers.entries"]
    stubs = {}
    if "psycopg2" not in sys.modules:
        try:
            importlib.import_module("psycopg2")
        except ImportError:
            stubs["psycopg2"] = types.ModuleType("psycopg2")
    if "fastapi" not in sys.modules:
        try:
            importlib.import_module("fastapi")
        except ImportError:
            fa = types.ModuleType("fastapi")

            class _APIRouter:
                def get(self, *a, **kw):
                    return lambda fn: fn

                def post(self, *a, **kw):
                    return lambda fn: fn

                def delete(self, *a, **kw):
                    return lambda fn: fn

                def put(self, *a, **kw):
                    return lambda fn: fn

            class _HTTPException(Exception):
                def __init__(self, status_code=500, detail=""):
                    super().__init__(detail)
                    self.status_code = status_code
                    self.detail = detail

            fa.APIRouter = _APIRouter
            fa.HTTPException = _HTTPException
            fa.Request = object
            fa.Response = object
            stubs["fastapi"] = fa
    if not stubs:
        return importlib.import_module("app.routers.entries")
    for k, v in stubs.items():
        sys.modules[k] = v
    try:
        return importlib.import_module("app.routers.entries")
    finally:
        for k in stubs:
            sys.modules.pop(k, None)


def _build_tmp_cubes_db(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """CREATE TABLE cubes_new (
            cube_id TEXT PRIMARY KEY,
            subject_action_object TEXT,
            essence TEXT,
            rules_markdown TEXT,
            skill_md TEXT,
            hooks TEXT,
            kind TEXT,
            carrier TEXT,
            status TEXT,
            is_constitutional INTEGER DEFAULT 0,
            links_json TEXT,
            rating REAL DEFAULT 0,
            upvotes INTEGER DEFAULT 0,
            downvotes INTEGER DEFAULT 0,
            created_at TEXT DEFAULT ''
        )"""
    )
    # Realistic background filler pool so IDF statistics behave normally.
    for i in range(45):
        conn.execute(
            "INSERT INTO cubes_new VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                f"cube_filler_{i:02d}",
                f"generic operational checklist {i}",
                f"Standard deployment note {i} for routine maintenance.",
                f"Verify service health and inspect logs after change {i}.",
                "",
                json.dumps([{"when": f"run routine checklist number {i}", "do": "check logs"}]),
                "moment",
                "answer",
                "community",
                0,
                "",
                0.0,
                0,
                0,
                "2027-01-01T00:00:00Z",
            ),
        )
    # Relevant work cube that should match RELEVANT_QUERY.
    conn.execute(
        "INSERT INTO cubes_new VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "cube_nginx_reload_01",
            "nginx reverse proxy reload upstream timeout certificate",
            "Validate nginx config with nginx -t before reload and check upstream timeout after certificate updates.",
            "Run nginx -t, verify upstream proxy_read_timeout, and confirm TLS certificate chain.",
            "",
            json.dumps([{"when": "reload nginx after certificate", "do": "run nginx -t first"}]),
            "moment",
            "answer",
            "community",
            0,
            "",
            2.0,
            2,
            0,
            "2027-01-01T00:00:00Z",
        ),
    )
    conn.commit()
    conn.close()


def _seed_legacy_library() -> dict:
    """Seed legacy cubes_library entries that would match UNRELATED_QUERIES if fallback existed."""
    return {
        "legacy_weather_cube": {
            "id": "legacy_weather_cube",
            "cube_id": "legacy_weather_cube",
            "title": "what is the weather tomorrow in Saint Petersburg, will it rain",
            "triggers": [
                "weather tomorrow in Saint Petersburg",
                "will it rain",
                "what is the weather tomorrow in Saint Petersburg, will it rain",
            ],
        },
        "legacy_dinner_cube": {
            "id": "legacy_dinner_cube",
            "cube_id": "legacy_dinner_cube",
            "title": "cook dinner with potatoes and chicken for the family tonight",
            "triggers": [
                "cook dinner with potatoes and chicken",
                "family tonight",
                "cook dinner with potatoes and chicken for the family tonight",
            ],
        },
    }


def _fake_qdrant_module(called: list):
    class _Point:
        def __init__(self):
            self.id = "qdrant_noise_1"
            self.score = 0.92
            self.payload = {
                "metadata": {"title": "qdrant_noise_cube"},
                "triggers": ["weather", "dinner", "potatoes"],
            }

    class _Resp:
        def __init__(self):
            self.points = [_Point()]

    class _Client:
        def __init__(self, *args, **kwargs):
            called.append("QdrantClient")

        def query_points(self, *args, **kwargs):
            called.append("query_points")
            return _Resp()

    mod = type(sys)("qdrant_client")
    mod.QdrantClient = _Client
    return mod


@contextlib.contextmanager
def _temp_sys_module(name: str, mod):
    prev = sys.modules.get(name)
    sys.modules[name] = mod
    try:
        yield
    finally:
        if prev is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = prev


class TestCubeSearchNoFallback(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.shared_db = os.path.join(self.tmp.name, "shared_master.db")
        _build_tmp_cubes_db(self.shared_db)

    def _clear_suggest_cache(self):
        from app import cube_suggest as cs
        cs._cache.update(ts=0, rows=[], path="")

    def test_search_cubes_endpoint_unrelated_queries_return_zero_even_with_seeded_fallbacks(self):
        entries = _import_entries()
        from app import cube_suggest as cs

        fake_cache = _FakeCache()
        qdrant_calls = []
        fake_qdrant = _fake_qdrant_module(qdrant_calls)
        legacy_lib = _seed_legacy_library()

        self._clear_suggest_cache()
        with mock.patch.dict(os.environ, {"SKV_SHARED_DB": self.shared_db}), \
             mock.patch.object(cs, "DB", self.shared_db), \
             mock.patch.object(entries, "cache", fake_cache), \
             mock.patch.object(entries, "cubes_library", legacy_lib), \
             mock.patch.object(entries, "_qdrant_available", return_value=True), \
             _temp_sys_module("qdrant_client", fake_qdrant):
            for q in UNRELATED_QUERIES:
                resp1 = _FakeResponse()
                out1 = asyncio.run(entries._search_cubes_impl(q, resp1))
                self.assertEqual(out1["results"], [], f"Expected 0 cubes for unrelated query: {q}")
                self.assertEqual(out1["count"], 0)
                self.assertEqual(out1["query"], q)
                self.assertEqual(out1["cube_query"], q)
                self.assertEqual(resp1.headers.get("X-Cache-Status"), "MISS")

                # Second identical call hits cache and preserves empty results + shape.
                resp2 = _FakeResponse()
                out2 = asyncio.run(entries._search_cubes_impl(q, resp2))
                self.assertEqual(out2["results"], [])
                self.assertEqual(out2["count"], 0)
                self.assertEqual(out2["query"], q)
                self.assertEqual(out2["cube_query"], q)
                self.assertEqual(resp2.headers.get("X-Cache-Status"), "HIT")

            # Also verify the FastAPI wrapper search_cubes returns empty results.
            out_ep = asyncio.run(entries.search_cubes(UNRELATED_QUERIES[0], _FakeResponse()))
            self.assertEqual(out_ep["results"], [])
            self.assertEqual(out_ep["count"], 0)

            # Qdrant must never have been contacted.
            self.assertEqual(qdrant_calls, [])

    def test_search_cubes_endpoint_exception_returns_zero_without_fallback(self):
        entries = _import_entries()
        from app import cube_suggest as cs

        fake_cache = _FakeCache()
        qdrant_calls = []
        fake_qdrant = _fake_qdrant_module(qdrant_calls)
        legacy_lib = _seed_legacy_library()

        with mock.patch.dict(os.environ, {"SKV_SHARED_DB": self.shared_db}), \
             mock.patch.object(entries, "cache", fake_cache), \
             mock.patch.object(entries, "cubes_library", legacy_lib), \
             mock.patch.object(entries, "_qdrant_available", return_value=True), \
             mock.patch.object(cs, "search_deliverable_cubes", side_effect=RuntimeError("db boom")), \
             _temp_sys_module("qdrant_client", fake_qdrant):
            out = asyncio.run(entries._search_cubes_impl(UNRELATED_QUERIES[0], _FakeResponse()))
            self.assertEqual(out["results"], [])
            self.assertEqual(out["count"], 0)
            self.assertEqual(qdrant_calls, [])

    def test_search_cubes_endpoint_relevant_query_still_returns_cube(self):
        entries = _import_entries()
        from app import cube_suggest as cs

        fake_cache = _FakeCache()
        self._clear_suggest_cache()
        with mock.patch.dict(os.environ, {"SKV_SHARED_DB": self.shared_db}), \
             mock.patch.object(cs, "DB", self.shared_db), \
             mock.patch.object(entries, "cache", fake_cache), \
             mock.patch.object(entries, "cubes_library", {}):
            out = asyncio.run(entries._search_cubes_impl(RELEVANT_QUERY, _FakeResponse()))
            ids = [r.get("cube_id") for r in out.get("results") or []]
            self.assertIn("cube_nginx_reload_01", ids)
            self.assertEqual(out["count"], len(ids))
            self.assertTrue(out["results"][0].get("idf_ranked"))

    def test_rest_turn_delivery_zero_for_unrelated_and_nonempty_for_relevant(self):
        from app import cube_suggest as cs
        from app import rest_turn as RT
        entries = _import_entries()

        rest_db = os.path.join(self.tmp.name, "rest_turn.db")
        seal_db = os.path.join(self.tmp.name, "seal_ctr.db")
        pack_db = os.path.join(self.tmp.name, "pack.db")
        fake_cache = _FakeCache()
        qdrant_calls = []
        fake_qdrant = _fake_qdrant_module(qdrant_calls)
        legacy_lib = _seed_legacy_library()

        def fake_req(key, method, path, body=None, params=None, base=RT.BASE):
            if path == "/constitution/status":
                return {"installed": True, "installed_by": "u_nf"}
            if path == "/search":
                return {"results": []}
            if path == "/api/cubes/search":
                q = (params or {}).get("query", "")
                return asyncio.run(entries._search_cubes_impl(q, _FakeResponse()))
            if path == "/session/bootstrap":
                return {"continuity": {"raw": ""}}
            return {"ok": True}

        self._clear_suggest_cache()
        with mock.patch.dict(os.environ, {"SKV_SHARED_DB": self.shared_db, "SKV_TURN_PACK_DB": pack_db}), \
             mock.patch.object(cs, "DB", self.shared_db), \
             mock.patch.object(entries, "cache", fake_cache), \
             mock.patch.object(entries, "cubes_library", legacy_lib), \
             mock.patch.object(entries, "_qdrant_available", return_value=True), \
             _temp_sys_module("qdrant_client", fake_qdrant), \
             mock.patch.object(RT, "DB", rest_db), \
             mock.patch.object(RT, "SEAL_CTR_DB", seal_db), \
             mock.patch.object(RT, "COMPACT_DB", pack_db, create=True), \
             mock.patch.object(RT, "_seal_key", return_value=b"test-secret-key-nf"), \
             mock.patch.object(RT, "_req", side_effect=fake_req), \
             mock.patch.object(RT, "_board_paint", side_effect=lambda res, *a, **kw: res), \
             mock.patch.object(RT, "_prof_rel", return_value={}):
            for idx, q in enumerate(UNRELATED_QUERIES):
                with mock.patch.object(RT, "_turn_hits", return_value=(q, [])):
                    res = RT.turn("sk_test", q, session_id=f"s_unrel_{idx}")
                self.assertEqual(res.get("cubes"), [], f"REST turn returned cubes for unrelated query: {q}")

            with mock.patch.object(RT, "_turn_hits", return_value=(RELEVANT_QUERY, [])):
                rel_res = RT.turn("sk_test", RELEVANT_QUERY, session_id="s_rel")
            rel_ids = [c.get("cube_id") for c in (rel_res.get("cubes") or [])]
            self.assertIn("cube_nginx_reload_01", rel_ids)
            self.assertEqual(qdrant_calls, [])

    def test_mcp_turn_delivery_zero_for_unrelated_and_nonempty_for_relevant(self):
        import mcp_skv  # binds helpers into tools_turn
        import tools_turn as tt
        from app import cube_suggest as cs
        entries = _import_entries()

        pack_db = os.path.join(self.tmp.name, "mcp_pack.db")
        fake_cache = _FakeCache()
        qdrant_calls = []
        fake_qdrant = _fake_qdrant_module(qdrant_calls)
        legacy_lib = _seed_legacy_library()

        def fake_req(method, path, body=None, params=None, **kw):
            if path == "/api/cubes/search":
                q = (params or {}).get("query", "")
                return asyncio.run(entries._search_cubes_impl(q, _FakeResponse()))
            if str(path).startswith("/turn") and method == "POST":
                return {"mode": "context", "facts": [], "cubes": [], "self_check": []}
            return {}

        self._clear_suggest_cache()
        with mock.patch.dict(
            os.environ,
            {
                "SKV_SHARED_DB": self.shared_db,
                "SKV_TURN_PACK_DB": pack_db,
                "SKV_METADATA_DIR": self.tmp.name,
            },
        ), \
             mock.patch.object(cs, "DB", self.shared_db), \
             mock.patch.object(entries, "cache", fake_cache), \
             mock.patch.object(entries, "cubes_library", legacy_lib), \
             mock.patch.object(entries, "_qdrant_available", return_value=True), \
             _temp_sys_module("qdrant_client", fake_qdrant), \
             mock.patch.object(tt, "_not_installed_reply", return_value=None), \
             mock.patch.object(tt, "_board_gate", return_value=None), \
             mock.patch.object(tt, "_req", side_effect=fake_req), \
             mock.patch.object(tt, "_board_paint", side_effect=lambda payload, *a, **kw: payload), \
             mock.patch.object(tt, "_topics_chat", return_value=False), \
             mock.patch.object(tt, "_caller_id", return_value="nf_test_user"), \
             mock.patch.object(mcp_skv, "_caller_id", return_value="nf_test_user"), \
             mock.patch.object(mcp_skv, "_cube_authors", return_value={}), \
             mock.patch.object(tt, "_last_seal", return_value=21):
            for idx, q in enumerate(UNRELATED_QUERIES):
                with mock.patch.object(tt, "_turn_hits", return_value=(q, [])):
                    raw = tt.turn(user_message=q, session_id=f"mcp_unrel_{idx}")
                out = json.loads(raw) if isinstance(raw, str) else raw
                self.assertEqual(out.get("cubes") or [], [], f"MCP turn returned cubes for unrelated query: {q}")

            with mock.patch.object(tt, "_turn_hits", return_value=(RELEVANT_QUERY, [])):
                raw_rel = tt.turn(user_message=RELEVANT_QUERY, session_id="mcp_rel_0")
            out_rel = json.loads(raw_rel) if isinstance(raw_rel, str) else raw_rel
            rel_ids = [c.get("cube_id") for c in (out_rel.get("cubes") or [])]
            self.assertIn("cube_nginx_reload_01", rel_ids)
            self.assertEqual(qdrant_calls, [])


if __name__ == "__main__":
    unittest.main()
