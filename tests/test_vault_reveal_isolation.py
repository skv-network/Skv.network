"""Cross-user isolation & one-time cabinet-session reveal link tests (hermetic, tmp_path only)."""
import base64
import hashlib
import json
import os
import secrets
import sqlite3
import tempfile
import unittest

try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routers import v7_memory, vault_router
    _HAS_FASTAPI = True
except ImportError:
    _HAS_FASTAPI = False

from app import api_keys, connections, joint_projects, memory_v2, shelves, v7_auth, vault


def _init_master_db(db_path: str) -> None:
    c = sqlite3.connect(db_path)
    try:
        c.execute(
            """CREATE TABLE IF NOT EXISTS users (
                email TEXT PRIMARY KEY,
                password_hash TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS user_api_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                api_key TEXT UNIQUE NOT NULL,
                key_prefix TEXT DEFAULT '',
                name TEXT DEFAULT 'default',
                kind TEXT DEFAULT 'agent',
                chain_id TEXT DEFAULT '',
                is_active INTEGER DEFAULT 1,
                expires_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        c.commit()
    finally:
        c.close()


def _insert_key(db_path: str, user_id: str, raw_key: str, *, kind: str = "agent", chain_id: str = "ch_main") -> None:
    c = sqlite3.connect(db_path)
    try:
        c.execute(
            "INSERT OR IGNORE INTO users (email, password_hash) VALUES (?, ?)",
            (user_id, "random-unusable-hash-" + secrets.token_hex(16)),
        )
        c.execute(
            "INSERT INTO user_api_keys (user_id, api_key, key_prefix, name, kind, chain_id, is_active) "
            "VALUES (?, ?, ?, ?, ?, ?, 1)",
            (user_id, api_keys.hash_key(raw_key), raw_key[:10], kind, kind, chain_id),
        )
        c.commit()
    finally:
        c.close()


@unittest.skipUnless(_HAS_FASTAPI, "fastapi not installed in this venv")
class TestVaultRevealAndIsolation(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "shared_master.db")
        self.key_file = os.path.join(self._tmp.name, "master.key")
        self.shelves_dir = os.path.join(self._tmp.name, "shelves")
        os.makedirs(self.shelves_dir, exist_ok=True)
        with open(self.key_file, "wb") as f:
            f.write(base64.b64encode(secrets.token_bytes(32)))

        self._saved = {
            "vault_db": vault.MASTER_DB,
            "vault_key": vault.KEY_FILE,
            "vault_aead": vault._aead,
            "ak_db": api_keys.MASTER_DB,
            "v7_db": v7_auth.KEYS_DB,
            "jp_db": joint_projects.MASTER,
            "sh_dir": shelves.BASE_DIR,
            "mv2_dir": memory_v2.BASE_DIR,
        }
        vault.MASTER_DB = self.db_path
        vault.KEY_FILE = self.key_file
        vault._aead = None
        api_keys.MASTER_DB = self.db_path
        v7_auth.KEYS_DB = self.db_path
        joint_projects.MASTER = self.db_path
        shelves.BASE_DIR = self.shelves_dir
        memory_v2.BASE_DIR = self.shelves_dir

        _init_master_db(self.db_path)

        tag = secrets.token_hex(4)
        self.user_a = f"alice_{tag}@example.test"
        self.user_b = f"bob_{tag}@example.test"
        self.agent_a = "sk_" + secrets.token_hex(20)
        self.agent_a2 = "sk_" + secrets.token_hex(20)
        self.session_a = "sk_" + secrets.token_hex(20)
        self.agent_b = "sk_" + secrets.token_hex(20)
        self.session_b = "sk_" + secrets.token_hex(20)

        _insert_key(self.db_path, self.user_a, self.agent_a, kind="agent", chain_id="ch_a1")
        _insert_key(self.db_path, self.user_a, self.agent_a2, kind="agent", chain_id="ch_a2")
        _insert_key(self.db_path, self.user_a, self.session_a, kind="session", chain_id="session")
        _insert_key(self.db_path, self.user_b, self.agent_b, kind="agent", chain_id="ch_b1")
        _insert_key(self.db_path, self.user_b, self.session_b, kind="session", chain_id="session")

        app = FastAPI()
        app.add_middleware(v7_auth.V7AuthMiddleware)
        app.include_router(vault_router.router)
        app.include_router(v7_memory.router)
        self.client = TestClient(app)

    def tearDown(self):
        for p in (vault.MASTER_DB, api_keys.MASTER_DB, v7_auth.KEYS_DB, shelves.BASE_DIR):
            self.assertFalse(str(p).startswith("/data/skv"), f"Production path leaked into test: {p}")
        vault.MASTER_DB = self._saved["vault_db"]
        vault.KEY_FILE = self._saved["vault_key"]
        vault._aead = self._saved["vault_aead"]
        api_keys.MASTER_DB = self._saved["ak_db"]
        v7_auth.KEYS_DB = self._saved["v7_db"]
        joint_projects.MASTER = self._saved["jp_db"]
        shelves.BASE_DIR = self._saved["sh_dir"]
        memory_v2.BASE_DIR = self._saved["mv2_dir"]
        self._tmp.cleanup()

    def _auth(self, key: str) -> dict:
        return {"Authorization": f"Bearer {key}"}

    def test_reveal_enforces_require_login_true_always(self):
        vault.put(self.user_a, "k1", "super_secret_val_123")
        r = self.client.post(
            "/api/v7/vault/reveal",
            json={"name": "k1", "require_login": False},
            headers=self._auth(self.agent_a),
        )
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertTrue(data["require_login"])
        self.assertEqual(data["ttl_s"], 300)
        self.assertTrue(data["single_open"])
        tok = data["url"].rsplit("/", 1)[1]
        c = sqlite3.connect(self.db_path)
        try:
            rl = c.execute(
                "SELECT require_login FROM vault_reveals WHERE token_hash=?",
                (hashlib.sha256(tok.encode()).hexdigest(),),
            ).fetchone()[0]
        finally:
            c.close()
        self.assertEqual(rl, 1)

    def test_reveal_unauthenticated_get_and_post_blocked(self):
        val = "secret_value_" + secrets.token_hex(8)
        vault.put(self.user_a, "stripe_prod", val)
        r = self.client.post("/api/v7/vault/reveal", json={"name": "stripe_prod"}, headers=self._auth(self.agent_a))
        tok = r.json()["url"].rsplit("/", 1)[1]

        # GET /s/<token> returns 200 with security headers, does NOT consume, does NOT leak value or secret name
        g1 = self.client.get(f"/s/{tok}")
        self.assertEqual(g1.status_code, 200)
        self.assertEqual(g1.headers.get("cache-control"), "no-store")
        self.assertEqual(g1.headers.get("referrer-policy"), "no-referrer")
        self.assertNotIn(val, g1.text)
        self.assertNotIn("stripe_prod", g1.text)

        # Repeated GET (link preview bot) does not consume
        g2 = self.client.get(f"/s/{tok}")
        self.assertEqual(g2.status_code, 200)

        # Unauthenticated POST /s/<token>/state -> 401 login_required, no name
        st_r = self.client.post(f"/s/{tok}/state")
        self.assertEqual(st_r.status_code, 401)
        self.assertEqual(st_r.json()["status"], "login_required")
        self.assertNotIn("stripe_prod", st_r.text)

        # Unauthenticated POST /s/<token> -> 401 login_required, no value, audit-logged, NOT consumed
        p_r = self.client.post(f"/s/{tok}", json={})
        self.assertEqual(p_r.status_code, 401)
        self.assertEqual(p_r.json(), {"status": "login_required"})
        self.assertIsNotNone(vault.reveal_state(tok))
        logs = vault.history(self.user_a, 20)
        self.assertTrue(any(x["action"] == "reveal_unauth" and not x["ok"] for x in logs))

    def test_agent_key_and_url_token_and_skint_cannot_open_reveal(self):
        val = "agent_blocked_" + secrets.token_hex(8)
        vault.put(self.user_a, "s_a", val)
        tok = self.client.post("/api/v7/vault/reveal", json={"name": "s_a"}, headers=self._auth(self.agent_a)).json()["url"].rsplit("/", 1)[1]

        skurl_tok = "skurl_" + secrets.token_hex(16)
        skint_tok = "skint_dGVzdA.1999999999." + secrets.token_hex(16)
        for bad_tok in (self.agent_a, self.agent_a2, skurl_tok, skint_tok):
            r = self.client.post(f"/s/{tok}", json={}, headers=self._auth(bad_tok))
            self.assertIn(r.status_code, (401, 403), f"Expected reject for {bad_tok[:8]}")
            self.assertNotIn("value", r.json())
            self.assertNotIn(val, r.text)

        # Token still intact for the real owner cabinet session
        ok_r = self.client.post(f"/s/{tok}", json={}, headers=self._auth(self.session_a))
        self.assertEqual(ok_r.status_code, 200)
        self.assertEqual(ok_r.json()["value"], val)

    def test_cross_user_cannot_open_or_peek_other_users_reveal_link(self):
        val = "alice_only_" + secrets.token_hex(8)
        vault.put(self.user_a, "alice_secret", val)
        tok = self.client.post("/api/v7/vault/reveal", json={"name": "alice_secret"}, headers=self._auth(self.agent_a)).json()["url"].rsplit("/", 1)[1]

        # User B with valid cabinet session cannot peek state or open
        st_b = self.client.post(f"/s/{tok}/state", headers=self._auth(self.session_b))
        self.assertEqual(st_b.status_code, 403)
        self.assertEqual(st_b.json()["status"], "forbidden")
        self.assertNotIn("alice_secret", st_b.text)

        op_b = self.client.post(f"/s/{tok}", json={}, headers=self._auth(self.session_b))
        self.assertEqual(op_b.status_code, 403)
        self.assertEqual(op_b.json(), {"status": "forbidden"})
        self.assertNotIn(val, op_b.text)

        # Audit log records reveal_wrong_user, and Alice's link is NOT burned
        logs = vault.history(self.user_a, 20)
        self.assertTrue(any(x["action"] == "reveal_wrong_user" and not x["ok"] for x in logs))
        self.assertIsNotNone(vault.reveal_state(tok))

        # Alice opens it cleanly once
        op_a = self.client.post(f"/s/{tok}", json={}, headers=self._auth(self.session_a))
        self.assertEqual(op_a.status_code, 200)
        self.assertEqual(op_a.json()["value"], val)

    def test_owner_cabinet_session_opens_once_including_magic_link_and_github_oauth_users(self):
        # User A has a random unguessable password_hash (same as Magic Link / GitHub OAuth users)
        val = "oauth_user_secret_" + secrets.token_hex(8)
        vault.put(self.user_a, "s_oauth", val)
        tok = self.client.post("/api/v7/vault/reveal", json={"name": "s_oauth"}, headers=self._auth(self.agent_a)).json()["url"].rsplit("/", 1)[1]

        # Preflight state returns ready + secret name ONLY to owner's cabinet session
        st_a = self.client.post(f"/s/{tok}/state", headers=self._auth(self.session_a))
        self.assertEqual(st_a.status_code, 200)
        self.assertEqual(st_a.json()["status"], "ready")
        self.assertEqual(st_a.json()["name"], "s_oauth")

        # First open succeeds
        op1 = self.client.post(f"/s/{tok}", json={}, headers=self._auth(self.session_a))
        self.assertEqual(op1.status_code, 200)
        self.assertEqual(op1.json(), {"status": "ok", "value": val})

        # Second open is 410 gone
        op2 = self.client.post(f"/s/{tok}", json={}, headers=self._auth(self.session_a))
        self.assertEqual(op2.status_code, 410)
        self.assertEqual(op2.json(), {"status": "gone"})
        self.assertNotIn("value", op2.json())

        # Audit log records reveal_open with no plaintext secret
        logs = vault.history(self.user_a, 20)
        self.assertTrue(any(x["action"] == "reveal_open" and x["ok"] for x in logs))
        self.assertNotIn(val, json.dumps(logs))

    def test_reveal_ttl_expiry_and_transient_zero_wipe(self):
        vault.put(self.user_a, "exp_sec", "val_exp")
        tok = self.client.post("/api/v7/vault/reveal", json={"name": "exp_sec", "ttl_s": 30}, headers=self._auth(self.agent_a)).json()["url"].rsplit("/", 1)[1]
        c = sqlite3.connect(self.db_path)
        try:
            c.execute(
                "UPDATE vault_reveals SET expires_at=datetime('now', '-5 seconds') WHERE token_hash=?",
                (hashlib.sha256(tok.encode()).hexdigest(),),
            )
            c.commit()
        finally:
            c.close()
        r = self.client.post(f"/s/{tok}", json={}, headers=self._auth(self.session_a))
        self.assertEqual(r.status_code, 410)
        self.assertEqual(r.json(), {"status": "gone"})

        # Transient reveal wipes payload_ct & payload_nonce after open or purge_expired_reveals
        tr = self.client.post(
            "/api/v7/vault/reveal/transient",
            json={"label": "tr_once", "value": "ephemeral_xyz_99", "ttl_s": 60},
            headers=self._auth(self.agent_a),
        )
        self.assertEqual(tr.status_code, 200)
        self.assertTrue(tr.json()["require_login"])
        ttok = tr.json()["url"].rsplit("/", 1)[1]
        op = self.client.post(f"/s/{ttok}", json={}, headers=self._auth(self.session_a))
        self.assertEqual(op.status_code, 200)
        self.assertEqual(op.json()["value"], "ephemeral_xyz_99")
        c = sqlite3.connect(self.db_path)
        try:
            row = c.execute(
                "SELECT payload_ct, payload_nonce FROM vault_reveals WHERE token_hash=?",
                (hashlib.sha256(ttok.encode()).hexdigest(),),
            ).fetchone()
        finally:
            c.close()
        self.assertEqual(row, (None, None))

    def test_cross_user_vault_crud_and_inject_isolation(self):
        vault.put(self.user_a, "s_a", "alice_secret_999", allowed_domains=["api.example.com"])
        # User B sees 0 of User A's secrets
        lb = self.client.get("/api/v7/vault", headers=self._auth(self.agent_b)).json()
        self.assertEqual(lb["secrets"], [])
        # User B cannot mint reveal link for User A's secret
        rb = self.client.post("/api/v7/vault/reveal", json={"name": "s_a"}, headers=self._auth(self.agent_b))
        self.assertEqual(rb.status_code, 404)
        # User B cannot delete User A's secret
        db_del = self.client.delete("/api/v7/vault/s_a", headers=self._auth(self.agent_b))
        self.assertEqual(db_del.status_code, 404)
        # User B cannot set domains on User A's secret
        dom_b = self.client.post("/api/v7/vault/s_a/domains", json={"domains": ["evil.com"]}, headers=self._auth(self.session_b))
        self.assertEqual(dom_b.status_code, 404)
        # User B's vault_log never contains User A's create/reveal events or secret values
        log_b = self.client.get("/api/v7/vault/log", headers=self._auth(self.agent_b)).json()
        self.assertFalse(any(x["action"] in ("create", "reveal_link", "reveal_open") for x in log_b["log"]))
        self.assertNotIn("alice_secret_999", json.dumps(log_b))

    def test_joint_project_key_blocked_from_personal_vault_and_access_registry(self):
        jp_key = "sk_" + secrets.token_hex(20)
        _insert_key(self.db_path, self.user_a, jp_key, kind="agent", chain_id="ch_jp_1")
        # Create joint project membership binding ch_jp_1 to an active project
        c = joint_projects.db()
        try:
            c.execute(
                "INSERT INTO jp_projects (id, title, owner, status, created_at) VALUES ('pj_1', 'Shared', ?, 'active', '2027-01-01')",
                (self.user_a,),
            )
            c.execute(
                "INSERT INTO jp_members (project_id, user_id, chain_id, role, status, joined_at) VALUES ('pj_1', ?, 'ch_jp_1', 'owner', 'active', '2027-01-01')",
                (self.user_a,),
            )
            c.commit()
        finally:
            c.close()

        self.assertEqual(self.client.get("/api/v7/vault", headers=self._auth(jp_key)).status_code, 403)
        self.assertEqual(self.client.get("/api/v7/connections", headers=self._auth(jp_key)).status_code, 403)
        self.assertEqual(self.client.get("/api/v7/board/accesses", headers=self._auth(jp_key)).status_code, 403)
        self.assertEqual(
            self.client.post(
                "/api/v7/board/accesses",
                json={"action": "add", "service": "Stripe", "purpose": "billing", "locator": "[vault:stripe]"},
                headers=self._auth(jp_key),
            ).status_code,
            403,
        )


if __name__ == "__main__":
    unittest.main()
