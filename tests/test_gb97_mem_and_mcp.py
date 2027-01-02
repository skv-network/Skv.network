import os
import unittest
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


class TestGB97MemAndMcp(unittest.TestCase):
    def test_index_store_lru_byte_eviction(self):
        from app.semantic import IndexStore

        store = IndexStore(max_entries=60, max_bytes=100)
        store.cache[("mml12", "a")] = {"bytes": 40, "dirty": False}
        store.cache[("mml12", "b")] = {"bytes": 40, "dirty": False}
        store.cache[("mml12", "c")] = {"bytes": 40, "dirty": False}
        store.cache.move_to_end(("mml12", "a"))
        store._evict_if_needed()
        self.assertNotIn(("mml12", "b"), store.cache)
        self.assertIn(("mml12", "a"), store.cache)
        self.assertIn(("mml12", "c"), store.cache)

    def test_index_store_keeps_at_least_two_entries(self):
        from app.semantic import IndexStore

        store = IndexStore(max_entries=60, max_bytes=50)
        store.cache[("mml12", "a")] = {"bytes": 80, "dirty": False}
        store.cache[("mml12", "b")] = {"bytes": 80, "dirty": False}
        store._evict_if_needed()
        self.assertEqual(len(store.cache), 2)

    def test_index_store_skips_dirty_entry_on_eviction(self):
        from app.semantic import IndexStore

        store = IndexStore(max_entries=60, max_bytes=100)
        store.cache[("mml12", "dirty")] = {"bytes": 60, "dirty": True}
        store.cache[("mml12", "clean1")] = {"bytes": 60, "dirty": False}
        store.cache[("mml12", "clean2")] = {"bytes": 30, "dirty": False}
        store._evict_if_needed()
        self.assertIn(("mml12", "dirty"), store.cache)
        self.assertNotIn(("mml12", "clean1"), store.cache)

    def test_memory_write_skips_bge_when_mml12_active(self):
        from app import memory_write, semantic

        with mock.patch.object(semantic, "active_tag", return_value="mml12"):
            with mock.patch("app.routers.v4_middleware.get_embedding_cached") as m_emb:
                ok = memory_write._add_vector("acct", "ev1", "hello")
                self.assertFalse(ok)
                m_emb.assert_not_called()

    def test_v4_middleware_respects_no_local_embedder(self):
        from app.routers import v4_middleware

        orig = v4_middleware._model
        v4_middleware._model = None
        try:
            with mock.patch.dict(os.environ, {"SKV_NO_LOCAL_EMBEDDER": "1"}):
                with self.assertRaises(RuntimeError):
                    v4_middleware.get_model()
        finally:
            v4_middleware._model = orig

    def test_entries_gates_qdrant_embedding_with_reachability_check(self):
        entries_path = os.path.join(REPO_ROOT, "src", "app", "routers", "entries.py")
        with open(entries_path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("def _qdrant_available(", src)
        self.assertIn("if not _qdrant_available():", src)
        self.assertNotIn("score_keyword_match", src)
        self.assertNotIn("if len(results) == 0 and _qdrant_available():", src)

    def test_mcp_skv_passes_timeout_keep_alive(self):
        mcp_path = os.path.join(REPO_ROOT, "mcp", "mcp_skv.py")
        with open(mcp_path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertGreaterEqual(src.count("timeout_keep_alive=75"), 2)


if __name__ == "__main__":
    unittest.main()
