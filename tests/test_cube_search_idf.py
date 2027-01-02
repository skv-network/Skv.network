"""Tests for pool-wide IDF cube search ranking and L1 recap noise handling.

All tests use in-memory pools or temporary SQLite databases and never touch /data/skv.
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT / "mcp") not in sys.path:
    sys.path.insert(0, str(ROOT / "mcp"))


def _make_filler_pool(count=45):
    """Build a realistic catalog of unrelated deliverable cubes so pool-wide IDF behaves at scale."""
    topics = [
        ("docker", "container networking and bridge setup", "Configure container DNS and bridge rules."),
        ("postgres", "vacuum tuning and autovacuum thresholds", "Adjust autovacuum scale factor for busy tables."),
        ("systemd", "service restart policy and journal limits", "Set Restart=on-failure and SystemMaxUse."),
        ("git", "rebase workflow and conflict resolution", "Keep linear history when rebasing feature branches."),
        ("python", "virtualenv packaging and wheel caching", "Pin wheel versions and cache pip downloads."),
        ("nginx", "reverse proxy timeouts and buffering", "Match proxy_read_timeout to upstream latency."),
        ("redis", "memory eviction policy for cache keys", "Use allkeys-lru for ephemeral cache instances."),
        ("linux", "firewall rules and port forwarding", "Allow only required inbound TCP ports."),
        ("sqlite", "wal checkpointing and busy timeout", "Set busy_timeout and wal_autocheckpoint."),
    ]
    rows = []
    for i in range(count):
        tag, topic_tail, ess_tail = topics[i % len(topics)]
        rows.append({
            "cube_id": f"cube_filler_{i:03d}",
            "kind": "lifehack",
            "status": "community",
            "is_constitutional": 0,
            "subject_action_object": f"server config guide {i} for {tag} {topic_tail}",
            "essence": f"Practical server config note {i}: {ess_tail}",
            "rules_markdown": f"Standard server config checklist item {i} for {tag}.",
            "skill_md": "",
            "hooks": "",
        })
    return rows


class TestCubeSearchIDF(unittest.TestCase):
    def test_cube_of_cubes_not_dropped_while_real_l1_recap_is_dropped(self):
        from app.cube_suggest import is_turn_noise_cube, rank_deliverable_cubes

        # Cube-of-cubes mentions "L1 recap" in a negative rule ("An L1 recap is never a cube").
        self.assertFalse(
            is_turn_noise_cube(
                "cube_2e1639aa7e1e",
                kind="skill",
                topic="harvesting and authoring cubes",
                essence=(
                    "Turn real rework, user overrides, and non-obvious platform recipes into compact "
                    "experience cubes (Override <=600 chars or Skill+Hook <=2500 chars), or close "
                    "with cube_nothing. An L1 recap is never a cube."
                ),
                query="experience cubes harvest audit",
            )
        )

        # Actual L1 recap / L2 summary cubes ARE noise.
        self.assertTrue(
            is_turn_noise_cube(
                "cube_recap_1",
                kind="moment",
                topic="L1 recap 2027-01-02 session",
                essence="Summary of turns 10-20.",
                query="experience cubes harvest audit",
            )
        )
        self.assertTrue(
            is_turn_noise_cube(
                "cube_recap_2",
                kind="moment",
                topic="session notes",
                essence="L1 recap: discussed deployment timeline.",
                query="deployment timeline",
            )
        )
        self.assertTrue(
            is_turn_noise_cube(
                "cube_recap_3",
                kind="l1_recap",
                topic="daily summary",
                essence="Everything that happened today.",
                query="daily summary",
            )
        )

        # Ranking returns cube-of-cubes and omits the real L1 recap.
        pool = _make_filler_pool(50) + [
            {
                "cube_id": "cube_2e1639aa7e1e",
                "kind": "skill",
                "status": "community",
                "is_constitutional": 0,
                "subject_action_object": "harvesting and authoring cubes",
                "essence": (
                    "Turn real rework into compact experience cubes or close with cube_nothing. "
                    "An L1 recap is never a cube."
                ),
                "hooks": json.dumps([
                    {"when": "cube_harvest", "do": "digest the overdue window; publish 0-2 compact cubes"}
                ]),
                "rules_markdown": "Author compact cubes when real rework happens.",
            },
            {
                "cube_id": "cube_fake_recap",
                "kind": "moment",
                "status": "community",
                "is_constitutional": 0,
                "subject_action_object": "L1 recap experience cubes harvest",
                "essence": "L1 recap of experience cubes harvest discussion.",
                "rules_markdown": "experience cubes harvest recap",
            },
        ]
        res = rank_deliverable_cubes(
            pool,
            "experience cubes audit: do they arrive, do I create them, does SKV remind me about cube harvest",
            limit=3,
        )
        ids = [r["cube_id"] for r in res]
        self.assertIn("cube_2e1639aa7e1e", ids)
        self.assertNotIn("cube_fake_recap", ids)
        self.assertEqual(ids[0], "cube_2e1639aa7e1e")

    def test_distinctive_word_weighting_beats_common_words(self):
        from app.cube_suggest import rank_deliverable_cubes

        pool = _make_filler_pool(50)
        # All 50 filler cubes contain "server" and "config".
        # Only one cube contains the distinctive word "wireguard" and "mikrotik".
        pool.append({
            "cube_id": "cube_common_only",
            "kind": "lifehack",
            "status": "community",
            "subject_action_object": "server config server config overview",
            "essence": "General server config notes for routine maintenance.",
            "rules_markdown": "Check server config files.",
        })
        pool.append({
            "cube_id": "cube_distinctive",
            "kind": "lifehack",
            "status": "community",
            "subject_action_object": "wireguard tunnel handshake on mikrotik",
            "essence": "Fix wireguard keepalive drops behind NAT on mikrotik routers.",
            "rules_markdown": "Set PersistentKeepalive=25 on the wireguard peer.",
        })

        res = rank_deliverable_cubes(
            pool,
            "server config for wireguard tunnel on mikrotik router behind NAT",
            limit=3,
        )
        self.assertTrue(res)
        self.assertEqual(res[0]["cube_id"], "cube_distinctive")
        self.assertNotIn("cube_common_only", [r["cube_id"] for r in res])

    def test_head_and_hooks_outweigh_body_only_matches(self):
        from app.cube_suggest import rank_deliverable_cubes

        pool = _make_filler_pool(50) + [
            {
                "cube_id": "cube_head_match",
                "kind": "skill",
                "status": "community",
                "subject_action_object": "kaggle headless notebook runner",
                "essence": "Run headless kaggle notebooks via CLI and wait for completion.",
                "hooks": json.dumps([{"when": "kaggle_gpu_job", "do": "poll kernel status before download"}]),
                "rules_markdown": "Export KAGGLE_API_TOKEN before running.",
            },
            {
                "cube_id": "cube_body_only",
                "kind": "lifehack",
                "status": "community",
                "subject_action_object": "generic batch job checklist",
                "essence": "Keep logs in a separate output directory.",
                "rules_markdown": "Works for kaggle headless notebook runner jobs too.",
            },
            {
                "cube_id": "cube_partial_head",
                "kind": "lifehack",
                "status": "community",
                "subject_action_object": "notebook formatting tips",
                "essence": "Keep notebook cells short and readable.",
                "rules_markdown": "Useful for kaggle headless CLI runs.",
            },
        ]
        res = rank_deliverable_cubes(pool, "run headless kaggle notebook via CLI", limit=3)
        ids = [r["cube_id"] for r in res]
        self.assertEqual(ids[0], "cube_head_match")
        # Body-only cube has no head match, so it must be excluded.
        self.assertNotIn("cube_body_only", ids)

    def test_unrelated_queries_return_nothing(self):
        from app.cube_suggest import rank_deliverable_cubes

        pool = _make_filler_pool(55)
        for q in (
            "what is the weather tomorrow in Saint Petersburg, will it rain",
            "cook dinner with potatoes and chicken for the family tonight",
            "hello, thank you, have a nice day",
        ):
            self.assertEqual(rank_deliverable_cubes(pool, q, limit=3), [], q)

    def test_max_three_results_and_hidden_statuses_and_kinds_excluded(self):
        from app.cube_suggest import rank_deliverable_cubes

        pool = _make_filler_pool(45)
        # Add 6 matching deliverable cubes (should cap at 3).
        for i in range(6):
            pool.append({
                "cube_id": f"cube_habr_{i}",
                "kind": "lifehack",
                "status": "community",
                "subject_action_object": f"habr sandbox article checklist part {i}",
                "essence": f"Prepare habr sandbox article draft before publishing ({i}).",
                "rules_markdown": "Verify illustrations and markdown links.",
            })
        # Add matching cubes that MUST be hidden by status or kind.
        hidden_cases = [
            ("cube_habr_archived", "lifehack", "archived", 0),
            ("cube_habr_superseded", "lifehack", "superseded", 0),
            ("cube_habr_rejected", "lifehack", "rejected", 0),
            ("cube_habr_const", "lifehack", "verified", 1),
            ("cube_habr_culture", "culture", "verified", 0),
            ("cube_habr_task", "task", "community", 0),
        ]
        for cid, kind, status, is_const in hidden_cases:
            pool.append({
                "cube_id": cid,
                "kind": kind,
                "status": status,
                "is_constitutional": is_const,
                "subject_action_object": "habr sandbox article publishing rules",
                "essence": "Habr sandbox article draft checklist.",
                "rules_markdown": "habr sandbox article",
            })

        res = rank_deliverable_cubes(pool, "habr sandbox article draft checklist", limit=3)
        self.assertEqual(len(res), 3)
        ids = {r["cube_id"] for r in res}
        for cid, *_ in hidden_cases:
            self.assertNotIn(cid, ids)
        self.assertTrue(all(cid.startswith("cube_habr_") for cid in ids))

    def test_search_deliverable_cubes_sqlite_tmp_db_and_mcp_rank_passthrough(self):
        from app.cube_suggest import filter_turn_cubes, search_deliverable_cubes
        import mcp_skv as m

        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "shared_test.db")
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
                    links_json TEXT
                )"""
            )
            filler = _make_filler_pool(50)
            for r in filler:
                conn.execute(
                    "INSERT INTO cubes_new VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        r["cube_id"], r["subject_action_object"], r["essence"],
                        r["rules_markdown"], r["skill_md"], r["hooks"],
                        r["kind"], "answer", r["status"], r["is_constitutional"], "",
                    ),
                )
            conn.execute(
                "INSERT INTO cubes_new VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "cube_2e1639aa7e1e",
                    "harvesting and authoring cubes",
                    "Turn real rework into compact experience cubes. An L1 recap is never a cube.",
                    "Use Override <=600 chars or Skill+Hook <=2500 chars.",
                    "",
                    json.dumps([{"when": "cube_harvest", "do": "publish 0-2 compact cubes"}]),
                    "skill",
                    "skill",
                    "community",
                    0,
                    json.dumps({"proposed_versions": ["cube_2e1639aa7e1e_v2"]}),
                ),
            )
            conn.execute(
                "INSERT INTO cubes_new VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "cube_archived_match",
                    "harvesting and authoring cubes old",
                    "Archived cube about experience cubes.",
                    "experience cubes harvest",
                    "",
                    "",
                    "skill",
                    "skill",
                    "archived",
                    0,
                    "",
                ),
            )
            conn.commit()
            conn.close()

            long_q = (
                "experience cubes audit: do they arrive on turn, do I create them, "
                "does SKV remind me about cube harvest when working on long sessions"
            )
            results = search_deliverable_cubes(long_q, raw_query=long_q, limit=3, db_path=db_path)
            self.assertEqual([r["cube_id"] for r in results], ["cube_2e1639aa7e1e"])
            self.assertTrue(results[0]["idf_ranked"])
            self.assertEqual(results[0].get("proposed_newer_version"), "cube_2e1639aa7e1e_v2")

            # Passing IDF-ranked results through mcp_skv._rank_cubes and filter_turn_cubes
            # must NOT drop them with the legacy 0.34/0.55 share-of-query-words threshold.
            with mock.patch.object(m, "_caller_id", return_value="u@example.com"), \
                 mock.patch.object(m, "_cube_authors", return_value={}):
                rk = m._rank_cubes(long_q, {"results": results})
                self.assertEqual([r["cube_id"] for r in rk["results"]], ["cube_2e1639aa7e1e"])
                final = filter_turn_cubes(rk["results"], long_q, raw_query=long_q, limit=3)
                self.assertEqual([r["cube_id"] for r in final], ["cube_2e1639aa7e1e"])


if __name__ == "__main__":
    unittest.main()
