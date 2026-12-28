"""T155 targeted tests: Joint Projects UI & routes + Cube turn filtering, truncation & cleanup script."""
import unittest
import ast
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPTS = ROOT / "scripts"
for p in (str(SRC), str(SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)


# ---------------------------------------------------------------------------
# 1. Joint Projects Web UI & REST routes
# ---------------------------------------------------------------------------

def test_joint_ui_present_in_html_pages():
    profile = (SRC / "app" / "profile.html").read_text(encoding="utf-8")
    assert 'id="joint-projects-section"' in profile
    assert "/api/v7/joint/projects" in profile
    for fn in ("loadJointProjects", "jointCreate", "jointInvite", "jointAccept", "jointLeave", "jointClose"):
        assert fn in profile
    assert "/invite" in profile
    assert "/accept" in profile
    assert "/leave" in profile
    assert "/close" in profile

    guide = (SRC / "app" / "guide.html").read_text(encoding="utf-8")
    assert "Joint projects" in guide
    assert "/api/v7/joint/*" in guide

    about = (SRC / "app" / "about.html").read_text(encoding="utf-8")
    assert "Joint projects" in about
    assert "/profile" in about


def test_joint_routes_and_lifecycle(tmp_path, monkeypatch):
    from app import joint_projects as jp

    # Verify v7_joint.py exposes all routes used by the profile.html UI
    v7_src = (SRC / "app" / "routers" / "v7_joint.py").read_text(encoding="utf-8")
    ast.parse(v7_src)
    for ep in (
        "/api/v7/joint/projects",
        "/api/v7/joint/invites",
        "/api/v7/joint/projects/{pid}/invite",
        "/api/v7/joint/projects/{pid}/accept",
        "/api/v7/joint/projects/{pid}/leave",
        "/api/v7/joint/projects/{pid}/close",
    ):
        assert ep in v7_src

    db_file = str(tmp_path / "shared_master.db")
    monkeypatch.setattr(jp, "MASTER", db_file)

    tokens = {
        "sk_owner": ("owner@example.com", "ch_owner", "main", "agent"),
        "sk_member": ("member@example.com", "ch_member", "main", "agent"),
        "sk_other": ("other@example.com", "ch_other", "main", "agent"),
    }
    issued = {"n": 0}

    def fake_caller(tok):
        if tok not in tokens:
            raise jp.JPError(401, "a user API key is required")
        return tokens[tok]

    def fake_issue_key(conn, uid, pid):
        issued["n"] += 1
        k = f"sk_proj_{issued['n']}"
        ch = f"ch_proj_{issued['n']}"
        name = f"project-{pid[3:11]}"
        tokens[k] = (uid, ch, name, "agent")
        return {"api_key": k, "chain_id": ch, "name": name}

    monkeypatch.setattr(jp, "caller", fake_caller)
    monkeypatch.setattr(jp, "_issue_key", fake_issue_key)

    # Create
    d = jp.create("sk_owner", "Alpha Joint")
    assert d["ok"] is True
    assert d["project_key"].startswith("sk_proj_")
    pid = d["project_id"]

    # List for owner
    listed = jp.mine("sk_owner")
    assert any(p["project_id"] == pid and p["role"] == "owner" for p in listed["projects"])

    # Non-owner cannot invite
    with pytest.raises(jp.JPError) as ei:
        jp.invite("sk_member", pid, "other@example.com")
    assert ei.value.code == 403

    # Owner invites member
    inv = jp.invite("sk_owner", pid, "member@example.com")
    assert inv["ok"] is True

    # Member sees invite and accepts
    invs = jp.invites("sk_member")
    assert any(i["project_id"] == pid for i in invs["invites"])

    acc = jp.accept("sk_member", pid)
    assert acc["ok"] is True
    assert acc["project_key"].startswith("sk_proj_")

    # Member leaves
    lv = jp.leave("sk_member", pid)
    assert lv["ok"] is True and lv["left"] is True

    # Owner closes
    cl = jp.close("sk_owner", pid)
    assert cl["ok"] is True and cl["closed"] is True


# ---------------------------------------------------------------------------
# 2. Cube retrieval filtering, relevance threshold, and essence formatting
# ---------------------------------------------------------------------------

def test_noise_cube_exclusion_and_explicit_constitution_query():
    from app.cube_suggest import is_turn_noise_cube

    assert is_turn_noise_cube("cube_const_05_v24", kind="culture", topic="SKV defines constitutional rules", essence="CUBE 05", query="how to fix nginx 502 timeout") is True
    assert is_turn_noise_cube("cube_skill_const_memory", kind="culture", topic="skv constitution memory turn skill", essence="Installable protocol skill", query="pytest fixture scope") is True
    assert is_turn_noise_cube("cube_f9568ee6e05a", kind="culture", topic="Consult when stuck", essence="When stuck twice", query="docker compose networking") is True
    assert is_turn_noise_cube("cube_meta_1", kind="moment", topic="SKV test plan", essence="end-to-end smoke test plan for L1 recap", query="python asyncio queue") is True

    # Explicit constitution / SKV rules query allows constitution cubes
    assert is_turn_noise_cube("cube_const_05_v24", kind="culture", topic="SKV defines constitutional rules", essence="CUBE 05", query="explain the SKV constitution rules") is False
    assert is_turn_noise_cube("cube_const_05_v24", kind="culture", topic="SKV defines constitutional rules", essence="CUBE 05", query="что в конституции SKV?") is False

    # Normal practical code/lifehack cube is NOT noise
    assert is_turn_noise_cube("cube_e1fea799c21d", kind="lifehack", topic="align proxy upstream idle below app keep-alive", essence="Intermittent hangs on reused connections happen when app closes idle keep-alive sockets", query="nginx upstream keepalive hang") is False


def test_filter_turn_cubes_blocks_offtopic_and_keeps_relevant():
    from app.cube_suggest import filter_turn_cubes

    pool = [
        {
            "cube_id": "cube_df289d7bc5f5",
            "kind": "moment",
            "status": "community",
            "topic": "t_hypothesis_compton_proton_structure",
            "essence": "Протон состоит из ~1.7e34 Т-частиц, кварки в модели не используются. Гравитация = суммарное притяжение комков.",
            "content": "proton T-particles gravity hypothesis",
            "score": 1,
        },
        {
            "cube_id": "cube_const_05_v24",
            "kind": "culture",
            "status": "verified",
            "is_constitutional": 1,
            "topic": "SKV defines constitutional rules",
            "essence": "CUBE 05 Agent rules for nginx proxy keepalive",
            "score": 5,
        },
        {
            "cube_id": "cube_e1fea799c21d",
            "kind": "lifehack",
            "status": "community",
            "topic": "align proxy upstream idle below the app keep-alive",
            "essence": "Intermittent hangs on reused connections happen when the app closes idle keep-alive sockets before the proxy reuses them.",
            "content": "Set upstream keepalive timeout lower than app server keep-alive timeout.",
            "score": 4,
        },
    ]

    # Completely unrelated query -> empty list (no off-topic proton cube, no constitution noise)
    assert filter_turn_cubes(pool, "how to configure stripe webhook signature verification") == []

    # Matching practical query -> returns ONLY the relevant lifehack cube
    hits = filter_turn_cubes(pool, "proxy upstream keep-alive idle hangs")
    assert [h["cube_id"] for h in hits] == ["cube_e1fea799c21d"]
    assert "[cut]" not in hits[0]["essence"]


def test_format_turn_essence_no_cut_marker_and_word_boundary():
    from app.cube_suggest import format_turn_essence

    short = "Set upstream keepalive timeout lower than the app server keep-alive timeout."
    assert format_turn_essence(short, 240) == short
    assert "[cut]" not in format_turn_essence(short, 240)

    long_two_sentences = (
        "Run repeatable headless GPU jobs via Kaggle CLI with KAGGLE_API_TOKEN and a private dataset. "
        "Wait for kernel status complete before pulling outputs so you never inspect partial artifacts or stale logs from previous runs in the same working directory."
    )
    out = format_turn_essence(long_two_sentences, 240)
    assert len(out) <= 241
    assert "[cut]" not in out
    # Must end cleanly at sentence or whole word, not mid-word
    assert out.endswith(".") or out.endswith("…")
    if out.endswith("…"):
        last_word = out[:-1].split()[-1]
        assert last_word in long_two_sentences.split()


# ---------------------------------------------------------------------------
# 3. Cleanup script dry-run, apply, and idempotency
# ---------------------------------------------------------------------------

def test_cleanup_noisy_cubes_script(tmp_path):
    import cleanup_noisy_cubes as cnc

    db = tmp_path / "test_shared.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """CREATE TABLE cubes_new (
            cube_id TEXT PRIMARY KEY,
            kind TEXT,
            status TEXT,
            is_constitutional INTEGER DEFAULT 0,
            subject_action_object TEXT,
            essence TEXT
        )"""
    )
    rows = [
        ("cube_2e1639aa7e1e", "skill", "community", 0, "harvesting and authoring cubes", "Turn real rework into compact experience cubes."),
        ("cube_df289d7bc5f5", "moment", "quarantine", 0, "t_hypothesis_compton_proton_structure", "Протон состоит из ~1.7e34 Т-частиц."),
        ("cube_429d2d1eba8a", "fact", "community", 0, "staging write probe", "A staging probe cube used only to test the write path."),
        ("cube_f9568ee6e05a", "culture", "community", 0, "Consult when stuck", "When stuck twice, ask Claude and ChatGPT."),
        ("cube_2b7b62d79705", "moment", "community", 0, "egg", "boil an egg for 9 minutes then cool it"),
        ("cube_7aa217f4d819", "moment", "community", 0, "push t74", "push T74 -> T75 done"),
        ("cube_e1fea799c21d", "lifehack", "community", 0, "Skill: align proxy upstream idle", "Intermittent hangs on reused connections."),
        ("cube_const_05_v24", "culture", "verified", 1, "SKV defines constitutional rules", "CUBE 05 v24"),
    ]
    conn.executemany("INSERT INTO cubes_new VALUES (?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()

    # Dry-run does not modify DB
    dry = cnc.run_cleanup(str(db), apply=False)
    assert dry["to_archive_count"] == 5
    assert dry["updated_count"] == 0
    assert dry["kept_active_count"] == 3

    # Apply archives 5 rows and never hard-deletes
    applied = cnc.run_cleanup(str(db), apply=True)
    assert applied["updated_count"] == 5

    conn = sqlite3.connect(str(db))
    statuses = dict(conn.execute("SELECT cube_id, status FROM cubes_new").fetchall())
    conn.close()
    assert len(statuses) == len(rows)  # no hard-deletes
    assert statuses["cube_2e1639aa7e1e"] == "community"
    assert statuses["cube_e1fea799c21d"] == "community"
    assert statuses["cube_const_05_v24"] == "verified"
    for archived_id in ("cube_df289d7bc5f5", "cube_429d2d1eba8a", "cube_f9568ee6e05a", "cube_2b7b62d79705", "cube_7aa217f4d819"):
        assert statuses[archived_id] == "archived"

    # Idempotent second run
    second = cnc.run_cleanup(str(db), apply=True)
    assert second["to_archive_count"] == 0
    assert second["updated_count"] == 0


class TestCubeTurnQueryAndReasoning(unittest.TestCase):
    """GB-90: cubes were always empty. turn searched cubes with the Russian
    user_message instead of the English search_as, and the translator left
    content empty (text went to reasoning)."""

    OOM = "small VPS keeps hitting OOM out of memory; leftover long-running processes from old agent or CLI sessions; how to free memory on the server"
    RU = "Кубыиопыта посмотри что есть и попробуй сделать терн по теме,"

    def _pool(self):
        return [{
            "cube_id": "cube_615ceb374857", "kind": "lifehack", "status": "community",
            "topic": "Skill: fix OOM on a small VPS by reaping leftover agent and tool processes",
            "essence": "When a small VPS keeps hitting OOM, first look for leftover long-running processes from old agent or CLI sessions before buying RAM or tuning the app.",
            "content": "Confirm OOM, list processes by RSS, stop stale ones safely.",
        }]

    def test_russian_message_with_english_search_as_returns_matching_cube(self):
        from app.cube_query import cube_turn_query
        from app.cube_suggest import filter_turn_cubes
        sent = cube_turn_query(self.RU, self.OOM)
        self.assertEqual(sent, self.OOM)
        got = filter_turn_cubes(self._pool(), sent, raw_query=self.RU, limit=3)
        self.assertEqual([c["cube_id"] for c in got], ["cube_615ceb374857"])
        # Without search_as the Russian message alone does not match the English cube.
        self.assertEqual(filter_turn_cubes(self._pool(), cube_turn_query(self.RU, "-"), raw_query=self.RU, limit=3), [])

    def test_cube_turn_query_falls_back_when_search_as_missing_or_dash(self):
        from app.cube_query import cube_turn_query
        self.assertEqual(cube_turn_query("abc", ""), "abc")
        self.assertEqual(cube_turn_query("abc", "-"), "abc")
        self.assertEqual(cube_turn_query("abc", None), "abc")
        self.assertEqual(cube_turn_query("abc", ["-", "topic words"]), "topic words")

    def test_turn_paths_use_cube_turn_query(self):
        root = Path(__file__).resolve().parents[1]
        for rel in ("mcp/tools_turn.py", "src/app/rest_turn.py"):
            src = (root / rel).read_text(encoding="utf-8")
            self.assertIn("cube_turn_query", src, rel)
            self.assertNotIn('"/api/cubes/search", params={"query": q[:200]}', src, rel)

    def _translate_with(self, message):
        import app.cube_query as cq
        from app import security

        class R:
            status_code = 200
            def json(self):
                return {"choices": [{"message": message}]}

        orig = security.polza_post
        security.polza_post = lambda *a, **k: R()
        try:
            return cq._translate("на маленьком сервере кончается память")
        finally:
            security.polza_post = orig

    def test_translate_reads_reasoning_when_content_empty(self):
        reasoning = ('The phrase is "на маленьком сервере кончается память" which means '
                     '"on a small server, memory is running out" or "the small server is running out of memory."')
        self.assertEqual(self._translate_with({"role": "assistant", "content": "", "reasoning": reasoning}),
                         "the small server is running out of memory.")

    def test_translate_prefers_content_and_keeps_latin_check(self):
        self.assertEqual(self._translate_with({"content": "small server out of memory", "reasoning": 'x "ignored phrase here"'}),
                         "small server out of memory")
        self.assertEqual(self._translate_with({"content": "", "reasoning": 'только "русский текст тут"'}), "")

    def test_short_ack_with_search_as_still_searches_cubes(self):
        from app.cube_query import cube_turn_query
        # "Ок" is a low ack: the cube block must still run when search_as names a topic.
        self.assertTrue(cube_turn_query("", "VPS out of memory OOM crash server RAM"))
        self.assertFalse(cube_turn_query("", "-"))
        root = Path(__file__).resolve().parents[1]
        for rel in ("mcp/tools_turn.py", "src/app/rest_turn.py"):
            src = (root / rel).read_text(encoding="utf-8")
            self.assertIn("(_cube_topic or not _is_low(user_message))", src, rel)
            self.assertNotIn("if q and not _is_low(user_message) and not _topics_chat()", src, rel)
