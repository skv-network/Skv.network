import ast
import asyncio
import contextvars
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load_function(path, name, ns):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    node = next(n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(ROOT / path), "exec"), ns)
    return ns[name]


class PublicEmbedKeyTests(unittest.TestCase):
    def setUp(self):
        self.resolve = load_function(
            "src/app/semantic.py", "_resolve_api_embed_target",
            {"os": os, "__file__": str(ROOT / "src/app/semantic.py")},
        )
        # Import the lightweight authentication middleware without starting services.
        import importlib.util
        sys.path.insert(0, str(ROOT / "mcp"))
        try:
            spec = importlib.util.spec_from_file_location("auth_asgi_embed_test", ROOT / "mcp/auth_asgi.py")
            self.auth = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.auth)
        finally:
            sys.path.pop(0)
        self.auth._agent_token_var = contextvars.ContextVar("agent", default="")
        self.auth._path_key_valid = lambda key: True
        self.auth._demo_key = lambda: "sk_test_demo"
        self.main = types.ModuleType("__main__")
        self.main.__file__ = str(ROOT / "mcp/mcp_skv.py")
        ns = {"_key_var": self.auth._key_var, "ENV_KEY": ""}
        load_function("mcp/mcp_skv.py", "_active_key", ns)
        self.main._active_key = ns["_active_key"]

    async def request(self, path="/", headers=()):
        result = []

        async def app(scope, receive, send):
            await asyncio.sleep(0)
            result.append(await asyncio.to_thread(self.resolve))

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            raise AssertionError(message)

        await self.auth.BearerKeyASGI(app)(
            {"type": "http", "method": "POST", "path": path, "headers": list(headers)},
            receive, send,
        )
        self.assertEqual(self.resolve()[1], "")
        return result[0][1]

    def test_direct_public_script_uses_each_requests_own_key(self):
        with mock.patch.dict(sys.modules, {"__main__": self.main}), mock.patch.dict(os.environ, {}, clear=False):
            sys.modules.pop("mcp_skv", None)
            os.environ.pop("SKV_API_KEY", None)
            os.environ.pop("SKV_KEY", None)

            async def run():
                return await asyncio.gather(
                    self.request(headers=[(b"authorization", b"Bearer sk_test_user_a")]),
                    self.request(path="/k/sk_test_user_b/"),
                    self.request(path="/k/demo/"),
                )

            self.assertEqual(asyncio.run(run()), ["sk_test_user_a", "sk_test_user_b", "sk_test_demo"])

    def test_imported_module_and_environment_keys_still_work(self):
        with mock.patch.dict(sys.modules, {"mcp_skv": self.main}), \
             mock.patch.dict(os.environ, {"SKV_API_KEY": "sk_test_environment"}):
            self.assertEqual(self.resolve()[1], "sk_test_environment")
            token = self.auth._key_var.set("sk_test_request")
            try:
                self.assertEqual(self.resolve()[1], "sk_test_request")
            finally:
                self.auth._key_var.reset(token)

    def test_unrelated_main_module_is_ignored(self):
        other = types.ModuleType("__main__")
        other.__file__ = str(ROOT / "other.py")
        other._active_key = lambda: "sk_test_unrelated"
        with mock.patch.dict(sys.modules, {"__main__": other}), \
             mock.patch.dict(os.environ, {"SKV_API_KEY": "", "SKV_KEY": ""}):
            sys.modules.pop("mcp_skv", None)
            self.assertEqual(self.resolve()[1], "")


    def test_background_recall_keeps_the_submitting_users_key(self):
        import sqlite3
        import threading

        main = self.main
        observed = []

        def run(uid, jid):
            observed.append((uid, self.resolve()[1]))

        ns = {
            "threading": threading,
            "json": __import__("json"),
            "secrets": __import__("secrets"),
            "time": __import__("time"),
            "_sa_clean": lambda *a: [],
            "mask_text": lambda s: s,
            "_n": lambda c: 0,
            "run": run,
        }
        db = sqlite3.connect(":memory:", check_same_thread=False)
        db.execute("""CREATE TABLE recall_later (
            job_id TEXT, query TEXT, status TEXT, created_at REAL, created_n INTEGER,
            progress TEXT, steps_n INTEGER, search_as_json TEXT, cost_cap REAL,
            since TEXT, until TEXT, exclude_event TEXT)""")

        class Conn:
            def __getattr__(self, name):
                return getattr(db, name)
            def close(self):
                pass

        ns["_conn"] = lambda uid: Conn()
        load_function("src/app/recall_later/queue.py", "drive_chain_from_request", ns)
        load_function("src/app/recall_later/queue.py", "call_with_drive_chain", ns)
        submit = load_function("src/app/recall_later/queue.py", "submit", ns)
        spontaneous = types.ModuleType("app.spontaneous_recall")
        spontaneous.scrub = lambda s: s
        app = types.ModuleType("app")
        app.spontaneous_recall = spontaneous

        workers = []
        real_thread = threading.Thread

        class DeferredThread(real_thread):
            def start(self):
                workers.append(self)

        fake_threading = types.SimpleNamespace(Thread=DeferredThread)
        ns["threading"] = fake_threading

        with mock.patch.dict(sys.modules, {
            "__main__": main, "auth_asgi": self.auth,
            "app": app, "app.spontaneous_recall": spontaneous,
        }), mock.patch.dict(os.environ, {"SKV_API_KEY": "", "SKV_KEY": ""}):
            sys.modules.pop("mcp_skv", None)
            for uid, key in [("a", "sk_test_user_a"), ("b", "sk_test_user_b"), ("none", "")]:
                token = self.auth._key_var.set(key)
                try:
                    submit(uid, "memory question")
                finally:
                    self.auth._key_var.reset(token)
            for worker in workers:
                real_thread.start(worker)
            for worker in workers:
                worker.join(5)
                self.assertFalse(worker.is_alive())
        self.assertEqual(sorted(observed), [
            ("a", "sk_test_user_a"), ("b", "sk_test_user_b"), ("none", "")
        ])
        db.close()


if __name__ == "__main__":
    unittest.main()
