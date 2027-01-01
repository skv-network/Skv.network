"""T182: a live setup token authorizes /v/setup/<token>/tg writes. Other /v/setup writes stay owner-only."""
import asyncio
import unittest
from unittest.mock import patch

from app import legacy_guard as lg


async def _call(method, path, peek):
    seen = {"called": False}

    async def app(scope, receive, send):
        await receive()
        seen["called"] = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    out = {}

    async def send(message):
        if message["type"] == "http.response.start":
            out["status"] = message["status"]

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    with patch("app.connections.peek_setup_token", peek):
        await lg.LegacyWriteGuard(app)(
            {"type": "http", "method": method, "path": path, "headers": [], "query_string": b""},
            receive,
            send,
        )
    return out.get("status"), seen["called"]


class SetupTokenGuard(unittest.TestCase):
    def test_valid_token_reaches_tg_send_code(self):
        status, called = asyncio.run(_call(
            "POST",
            "/v/setup/good-token_1/tg/send-code",
            lambda token: {"owner_id": "owner@example.invalid"} if token == "good-token_1" else None,
        ))
        self.assertEqual(status, 200)
        self.assertTrue(called)

    def test_expired_or_used_token_stays_403(self):
        status, called = asyncio.run(_call(
            "POST", "/v/setup/dead-token/tg/send-code", lambda token: None,
        ))
        self.assertEqual(status, 403)
        self.assertFalse(called)

    def test_setup_page_write_without_tg_stays_owner_only(self):
        status, called = asyncio.run(_call(
            "POST",
            "/v/setup/good-token_1",
            lambda token: {"owner_id": "owner@example.invalid"},
        ))
        self.assertEqual(status, 403)
        self.assertFalse(called)

    def test_token_check_error_denies(self):
        def boom(token):
            raise RuntimeError("db down")

        status, called = asyncio.run(_call(
            "POST", "/v/setup/good-token_1/tg/verify-code", boom,
        ))
        self.assertEqual(status, 403)
        self.assertFalse(called)

    def test_log_hides_the_token(self):
        self.assertEqual(
            lg._log_path("/v/setup/good-token_1/tg/send-code"),
            "/v/setup/<token>/tg/send-code",
        )


if __name__ == "__main__":
    unittest.main()
