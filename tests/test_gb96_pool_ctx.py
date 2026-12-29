"""GB-96: list A/B pool workers must see the caller's per-request user key."""
import contextvars
import threading
import unittest

from app import ctx_v2 as C

_KEY = contextvars.ContextVar("gb96_test_key", default="")


class TestGb96PoolKeepsContext(unittest.TestCase):
    def test_key_visible_inside_both_pool_workers(self):
        seen = {}
        main_thread = threading.get_ident()
        started = {"a": threading.Event(), "b": threading.Event()}

        def fa():
            started["a"].set()
            # Wait for the other worker so both really run at the same time.
            self.assertTrue(started["b"].wait(2))
            seen["a"] = (_KEY.get(), threading.get_ident() != main_thread)
            return ["a"]

        def fb():
            started["b"].set()
            self.assertTrue(started["a"].wait(2))
            seen["b"] = (_KEY.get(), threading.get_ident() != main_thread)
            return ["b"]

        token = _KEY.set("sk_test_request_key")
        try:
            a, b = C.fetch_lists(fa, fb)
        finally:
            _KEY.reset(token)
        self.assertEqual((a, b), (["a"], ["b"]))
        self.assertEqual(seen["a"], ("sk_test_request_key", True))
        self.assertEqual(seen["b"], ("sk_test_request_key", True))

    def test_worker_error_still_propagates(self):
        def boom():
            raise ValueError("x")

        with self.assertRaises(ValueError):
            C.fetch_lists(boom, lambda: [])


if __name__ == "__main__":
    unittest.main()
