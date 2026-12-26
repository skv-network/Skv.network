"""Targeted unit tests for critical_auto URL filtering, domain dedup, and search priority."""
import sqlite3
import unittest
from unittest import mock

from app import critical_auto as ca
from app import search_text as st
from app import turn_context as tc


class TestEphemeralUrlFilter(unittest.TestCase):
    def test_oauth_and_auth_urls_are_rejected(self):
        bad_urls = [
            "https://accounts.google.com/o/oauth2/v2/auth?client_id=123&redirect_uri=https://skv.network/cb&response_type=code&state=xyz",
            "https://app.skv.network/auth/callback?code=abc123&state=s1",
            "https://app.skv.network/oauth/authorize?client_id=abc",
            "https://app.skv.network/login",
            "https://app.skv.network/sso/saml",
            "https://app.skv.network/verify/9f8e7d",
            "https://app.skv.network/magic-link?token=secret123",
            "https://app.skv.network/session/renew",
            "https://files.skv.network/doc.pdf?sig=deadbeef&expires=1999999999",
            "https://files.skv.network/doc.pdf?signature=deadbeef",
            "https://s3.amazonaws.com/bucket/report.pdf?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=abc",
            "https://app.skv.network/done#access_token=eyJhbGciOiJIUzI1NiJ9",
            "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                self.assertTrue(ca.is_junk("link", url), f"expected junk: {url}")
                links = [v for k, v, _ in ca.extract(f"open {url} now") if k == "link"]
                self.assertEqual(links, [], f"should not extract: {url}")

    def test_giant_query_string_urls_are_rejected(self):
        long_q = "https://skv.network/search?q=" + ("a" * 140)
        self.assertGreater(len(long_q), 160)
        self.assertTrue(ca.is_junk("link", long_q))
        self.assertEqual([v for k, v, _ in ca.extract(f"see {long_q}") if k == "link"], [])

        three_params = "https://skv.network/search?a=1&b=2&c=3"
        self.assertTrue(ca.is_junk("link", three_params))
        self.assertEqual([v for k, v, _ in ca.extract(f"see {three_params}") if k == "link"], [])

    def test_legitimate_urls_are_still_captured(self):
        good_urls = [
            "https://docs.skv.network/guide/setup",
            "https://github.com/deniz/skv-core/issues/42",
            "https://skv.network/pricing?plan=pro",
            "https://skv.network/search?q=memory&lang=ru",
            "www.skv.network/status",
        ]
        for url in good_urls:
            with self.subTest(url=url):
                self.assertFalse(ca.is_junk("link", url), f"expected valid: {url}")
                links = [v for k, v, _ in ca.extract(f"check {url} later") if k == "link"]
                self.assertEqual(links, [url])

    def test_demote_junk_marks_existing_ephemeral_urls(self):
        conn = sqlite3.connect(":memory:")
        ca.ensure(conn)
        conn.execute(
            "INSERT INTO critical_auto (key, kind, value, context, event_id, time_str) VALUES (?,?,?,?,?,?)",
            ("link:old1", "link", "https://accounts.google.com/o/oauth2/auth?client_id=1", "oauth", "e1", "2026-12-01"),
        )
        conn.execute(
            "INSERT INTO critical_auto (key, kind, value, context, event_id, time_str) VALUES (?,?,?,?,?,?)",
            ("link:skv.network", "link", "https://skv.network/docs", "docs", "e2", "2026-12-02"),
        )
        self.assertEqual(ca.demote_junk(conn), 1)
        live = ca.lines(conn)
        self.assertEqual(len(live), 1)
        self.assertEqual(live[0][1], "https://skv.network/docs")
        conn.close()


class TestUrlDomainDedup(unittest.TestCase):
    def test_same_domain_replaces_in_place_across_turns(self):
        conn = sqlite3.connect(":memory:")
        ca.ensure(conn)
        ca.capture(conn, "ev_1", "2026-12-20 10:00:00", "Check https://skv.network/docs/v1")
        ca.capture(conn, "ev_2", "2026-12-20 11:00:00", "Updated http://www.skv.network/docs/v2?plan=pro")
        ca.capture(conn, "ev_3", "2026-12-20 12:00:00", "Latest www.skv.network/docs/v3")

        rows = conn.execute(
            "SELECT key, value, event_id, time_str, hits FROM critical_auto WHERE coalesce(demoted,0)=0"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        key, val, eid, ts, hits = rows[0]
        self.assertEqual(key, "link:skv.network")
        self.assertEqual(val, "www.skv.network/docs/v3")
        self.assertEqual(eid, "ev_3")
        self.assertEqual(ts, "2026-12-20 12:00:00")
        self.assertEqual(hits, 3)
        conn.close()

    def test_same_domain_deduped_within_single_turn_and_distinct_subdomains_kept(self):
        conn = sqlite3.connect(":memory:")
        ca.ensure(conn)
        n = ca.capture(
            conn,
            "ev_1",
            "2026-12-20 10:00:00",
            "See https://skv.network/a and https://www.skv.network/b plus https://docs.skv.network/guide",
        )
        self.assertEqual(n, 2)
        rows = conn.execute(
            "SELECT key, value, hits FROM critical_auto WHERE coalesce(demoted,0)=0 ORDER BY key"
        ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0], "link:docs.skv.network")
        self.assertEqual(rows[1][0], "link:skv.network")
        self.assertEqual(rows[1][1], "https://www.skv.network/b")
        self.assertEqual(rows[1][2], 1)
        conn.close()

    def test_legacy_full_url_rows_demoted_on_capture_and_deduped_in_lines(self):
        conn = sqlite3.connect(":memory:")
        ca.ensure(conn)
        conn.execute(
            "INSERT INTO critical_auto (key, kind, value, context, event_id, time_str) VALUES (?,?,?,?,?,?)",
            ("link:https://skv.network/old1", "link", "https://skv.network/old1", "old1", "e1", "2026-12-01"),
        )
        conn.execute(
            "INSERT INTO critical_auto (key, kind, value, context, event_id, time_str) VALUES (?,?,?,?,?,?)",
            ("link:https://www.skv.network/old2", "link", "https://www.skv.network/old2", "old2", "e2", "2026-12-02"),
        )
        # Even before a new capture, lines() deduplicates by domain (newest wins)
        live_before = ca.lines(conn)
        self.assertEqual(len(live_before), 1)
        self.assertEqual(live_before[0][1], "https://www.skv.network/old2")

        # Capturing a new link on the same domain demotes legacy full-URL rows
        ca.capture(conn, "e3", "2026-12-03", "New link https://skv.network/new")
        active = conn.execute(
            "SELECT key, value FROM critical_auto WHERE coalesce(demoted,0)=0"
        ).fetchall()
        self.assertEqual(active, [("link:skv.network", "https://skv.network/new")])
        conn.close()

    def test_manual_critical_turn_is_still_skipped(self):
        conn = sqlite3.connect(":memory:")
        ca.ensure(conn)
        n = ca.capture(conn, "ev_manual", "2026-12-20 10:00:00", ">>> Docs live at https://docs.skv.network/guide")
        self.assertEqual(n, 0)
        self.assertEqual(ca.lines(conn), [])
        conn.close()


class TestAutoCriticalSearchPriority(unittest.TestCase):
    def test_turn_context_ranks_manual_critical_above_auto_critical(self):
        hits = [
            {
                "event_id": "remember_auto",
                "score": 0.55,
                "summary": "[critical] link https://docs.skv.network/cube cube store",
                "time": "2026-12-20",
                "source": "critical",
                "layer": "critical",
                "auto": True,
            },
            {
                "event_id": "remember_manual",
                "score": 0.50,
                "summary": "[critical] cube store stays free",
                "time": "2026-12-10",
                "source": "critical",
                "layer": "critical",
            },
            {
                "event_id": "remember_ev",
                "score": 0.90,
                "summary": "discussed cube store pricing",
                "time": "2026-12-15",
                "source": "search",
            },
        ]
        out = tc.rank(hits, "cube store", set(), False, limit=5)
        ids = [h["event_id"] for h in out]
        self.assertLess(ids.index("remember_manual"), ids.index("remember_auto"))
        manual_hit = next(h for h in out if h["event_id"] == "remember_manual")
        auto_hit = next(h for h in out if h["event_id"] == "remember_auto")
        self.assertGreater(manual_hit["score"], auto_hit["score"])

    def test_turn_context_critical_loader_marks_auto_flag(self):
        conn = sqlite3.connect(":memory:")
        ca.ensure(conn)
        ca.capture(conn, "ev_1", "2026-12-20", "Docs for cube store at https://docs.skv.network/cube")
        rows = tc._critical(conn, "cube store", 5)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["layer"], "critical")
        self.assertTrue(rows[0].get("auto"))
        conn.close()

    def test_search_text_scores_auto_critical_below_manual_and_vault(self):
        base_out = [
            {"event_id": "u::remember_manual", "score": 1.0, "source": "events", "summary": ">>> cube store rule"},
        ]
        auto_crit = [
            {
                "event_id": "u::remember_auto",
                "score": 1.0,
                "source": "critical",
                "auto": True,
                "summary": "[critical link] https://docs.skv.network/cube — cube store",
                "metadata": {"time_str": "2026-12-20", "auto": True},
            }
        ]
        vault_hit = [
            {
                "event_id": "vault:cube_key",
                "score": 1.0,
                "source": "vault",
                "summary": "[vault] api_key stored as [vault:cube_key]",
                "metadata": {"time_str": "2026-12-20"},
            }
        ]
        with mock.patch("app.q2s.text_core", return_value=list(base_out)), \
             mock.patch.object(st, "_stems", return_value=["cube", "store"]), \
             mock.patch.object(st, "_critical_hits", return_value=list(auto_crit)), \
             mock.patch.object(st, "_vault_hits", return_value=list(vault_hit)), \
             mock.patch.object(st, "_drive_hits", return_value=[]):
            res = st.text_search("u", "cube store", top_k=5)

        by_id = {r["event_id"]: r for r in res}
        self.assertGreater(by_id["u::remember_manual"]["score"], by_id["u::remember_auto"]["score"])
        self.assertGreater(by_id["vault:cube_key"]["score"], by_id["u::remember_auto"]["score"])
        self.assertEqual(res[-1]["event_id"], "u::remember_auto")


if __name__ == "__main__":
    unittest.main()
