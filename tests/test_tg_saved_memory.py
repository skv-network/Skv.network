"""Saved Messages memory copy: high-water, cards, notes. No live Telegram session."""
import os
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))


class TestSavedMemoryTick(unittest.TestCase):
    def test_first_tick_marks_and_copies_nothing(self):
        from app import telegram_saved_memory as mem

        row = {"owner_id": "ada@example.invalid", "chain_id": "ch", "conn_id": "telegram_personal", "saved_memory_hwm": None}
        seen = []

        def fetch(conn, hwm):
            return {"self_id": 42, "messages": [
                {"id": 1, "date": "2027-01-01T00:00:00Z", "text": "old", "chat": "saved"},
                {"id": 3, "date": "2027-01-02T00:00:00Z", "text": "newest verbatim", "chat": "saved"},
            ]}

        def remember(*args):
            seen.append(args)

        def _hwm(owner, chain, conn, hwm):
            row["saved_memory_hwm"] = hwm

        old = mem.store.set_saved_memory_hwm
        mem.store.set_saved_memory_hwm = _hwm
        try:
            first = mem.tick(row, fetch, remember)
            self.assertEqual(first["copied"], 0)
            self.assertEqual(seen, [])
            self.assertEqual(row["saved_memory_hwm"], 3)
            second_batch = {"self_id": 42, "messages": [
                {"id": 3, "date": "2027-01-02T00:00:00Z", "text": "newest verbatim", "chat": "saved"},
                {"id": 4, "date": "2027-01-02T00:05:00Z", "text": "only this one", "chat": "saved"},
                {"id": 9, "date": "2027-01-02T00:06:00Z", "text": "other chat", "chat": "other"},
            ]}
            second = mem.tick(row, lambda c, h: second_batch, remember)
        finally:
            mem.store.set_saved_memory_hwm = old
        self.assertEqual(second["copied"], 1)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][4], "only this one")
        self.assertIn("source: telegram_saved", mem._event_text(seen[0][4], seen[0][5], seen[0][6], ""))
        self.assertIn("tg://openmessage?user_id=42&message_id=4", seen[0][6])
        self.assertEqual(row["saved_memory_hwm"], 4)

    def test_drive_upload_only_when_connected(self):
        from app import telegram_saved_memory as mem

        row = {"owner_id": "ada@example.invalid", "chain_id": "ch", "conn_id": "telegram_personal", "saved_memory_hwm": 1}
        placed = []
        remembered = []

        def fetch(conn, hwm):
            return {"self_id": 7, "messages": [{
                "id": 2, "date": "2027-01-02T01:00:00Z", "text": "photo caption", "chat": "saved",
                "media_kind": "photo", "file_name": "shot.jpg", "file_bytes": b"jpg-bytes",
            }]}

        def place(*args):
            placed.append(args)
            return {"ok": True, "web_link": "https://drive.google.com/file/d/abc/view", "event_id": "ada::drive_abc"}

        old = mem.store.set_saved_memory_hwm
        mem.store.set_saved_memory_hwm = lambda *a: None
        try:
            mem.tick(row, fetch, lambda *a: remembered.append(a), place, lambda uid: False)
            self.assertEqual(placed, [])
            self.assertEqual(remembered[0][4], "photo caption")
            self.assertEqual(remembered[0][7], "")
            remembered.clear()
            row["saved_memory_hwm"] = 1
            mem.tick(row, fetch, lambda *a: remembered.append(a), place, lambda uid: True)
            self.assertEqual(len(placed), 1)
            self.assertIn("https://drive.google.com/file/d/abc/view", remembered[0][7])
            self.assertNotIn("jpg-bytes", remembered[0][4])
        finally:
            mem.store.set_saved_memory_hwm = old

    def test_card_and_notes_roundtrip(self):
        from app import telegram_store as store
        from app import vault

        fd, path = tempfile.mkstemp(prefix="skv-tg-cards-")
        os.close(fd)
        old = vault.MASTER_DB
        vault.MASTER_DB = path
        try:
            store.set_chat_card("ada@example.invalid", "ch", "telegram_personal", "1001", "Ivan, tire supplier")
            store.add_chat_note("ada@example.invalid", "ch", "telegram_personal", "1001", "Asked about winter stock", "tg://openmessage?user_id=1&message_id=8")
            store.add_chat_note("ada@example.invalid", "ch", "telegram_personal", "1001", "Ships on Thursdays", "")
            ctx = store.chat_context("ada@example.invalid", "ch", "telegram_personal", 1001)
            self.assertEqual(ctx["card"], "Ivan, tire supplier")
            self.assertEqual(len(ctx["notes"]), 2)
            self.assertEqual(ctx["notes"][0]["note"], "Ships on Thursdays")
        finally:
            vault.MASTER_DB = old
            os.remove(path)

    def test_profile_switch_is_english(self):
        path = os.path.join(ROOT, "src", "app", "profile.html")
        text = open(path, encoding="utf-8").read()
        self.assertIn('id="tg-save-memory"', text)
        self.assertIn("Save Saved Messages to memory", text)
        self.assertIn("/api/v7/telegram/saved-to-memory", text)
        self.assertNotIn("Сохран", text)
