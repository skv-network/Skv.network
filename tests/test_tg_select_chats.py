"""Chat picker: folder membership and the English bulk-select UI.

The dialog fetch runs the real _fetch_filtered_dialogs path with a local client.
It does not call set_client_factory and it does not open a network socket.
"""
from __future__ import annotations

import asyncio
import os
import sys
import unittest
from types import SimpleNamespace

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))


class _FilterClient:
    async def get_dialogs(self, limit: int = 100):
        return [
            {"peer_id": 1001, "title": "Alice", "username": "alice", "peer_type": "user"},
            {"peer_id": 777000, "title": "Telegram", "username": "telegram", "is_verified": True, "peer_type": "user"},
        ]

    async def get_dialog_filters(self):
        return [
            SimpleNamespace(
                id=4,
                title=SimpleNamespace(text="Work"),
                include_peers=[SimpleNamespace(user_id=1001)],
                pinned_peers=[],
            )
        ]


class TestTgSelectChats(unittest.TestCase):
    def test_fetch_assigns_folder_and_strips_deny_list(self):
        from app.telegram_worker import _fetch_filtered_dialogs

        dialogs, folders = asyncio.run(_fetch_filtered_dialogs(_FilterClient(), 5))
        self.assertEqual(folders, [{"id": 4, "title": "Work"}])
        ids = {d["peer_id"] for d in dialogs}
        self.assertEqual(ids, {1001})
        self.assertIn(4, dialogs[0]["folder_ids"])

    def test_setup_page_has_bulk_select_confirm(self):
        text = open(os.path.join(ROOT, "src/app/routers/telegram_router.py"), encoding="utf-8").read()
        self.assertIn(">Select all<", text)
        self.assertIn(">Clear<", text)
        self.assertIn('id="chatSearch"', text)
        self.assertIn("id=\"folderPick\"", text)
        self.assertIn("Give SKV on-demand read access to ", text)
        self.assertIn("renderDialogs(d.dialogs, d.folders)", text)
        self.assertIn("window.confirm('Give SKV on-demand read access to ' + n + ' chats?')", text)

    def test_profile_edits_chats_without_new_login(self):
        html = open(os.path.join(ROOT, "src/app/profile.html"), encoding="utf-8").read()
        self.assertIn(">Edit chats<", html)
        self.assertIn(">Revoke<", html)
        self.assertIn("/api/v7/telegram/dialogs?conn_id=telegram_personal", html)
        self.assertIn("/api/v7/telegram/whitelist", html)
        self.assertIn("Give SKV on-demand read access to ", html)
        self.assertIn("No new login.", html)
        self.assertLess(html.index('id="account-section"'), html.index('id="tg-section"'))
        self.assertLess(html.index('id="tg-section"'), html.index('id="quick-connect-section"'))
        self.assertEqual(html.count('id="tg-section"'), 1)
        self.assertIn(">Connect Telegram<", html)
        self.assertIn(">Not connected<", html)
        self.assertIn("Include new chats automatically", html)
        self.assertIn("Chats added to that folder later are not included.", html)
        self.assertIn("/api/v7/telegram/new-chats", html)
        self.assertIn("Include chats created after this moment?", html)
        self.assertIn('id="tg-allow-saved"', html)
        self.assertIn("Saved Messages", html)
        self.assertIn("On by default. Agents can read Saved Messages", html)
        self.assertIn("/api/v7/telegram/saved-messages", html)
        self.assertIn("Turn off Saved Messages for agents?", html)

    def test_new_chat_needs_a_time_after_the_opt_in(self):
        from datetime import datetime, timezone
        from app.telegram_store import chat_started_after
        since = "2027-01-01T00:00:00Z"
        later = datetime(2027, 1, 2, tzinfo=timezone.utc)
        earlier = datetime(2026, 12, 1, tzinfo=timezone.utc)
        self.assertTrue(chat_started_after(later, since))
        self.assertFalse(chat_started_after(earlier, since))
        self.assertFalse(chat_started_after(None, since))
        self.assertFalse(chat_started_after(later, ""))
