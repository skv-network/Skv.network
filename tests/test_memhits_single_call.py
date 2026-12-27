"""Single turn with a draft keeps search hits. L1 warns at 4 and gates at 8."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp"))
sys.path.insert(0, str(ROOT / "src"))


def test_turn_context_keeps_low_score_search_hit(monkeypatch):
    import mcp_skv as m

    def fake_req(method, path, body=None, **kwargs):
        assert path == "/search"
        return {"results": [{
            "event_id": "acct::remember_low",
            "score": 0.049,
            "summary": "unrelated tea notes with no shared stems",
            "metadata": {"time_str": "2026-12-27 17:10"},
        }]}

    monkeypatch.setattr(m, "_req", fake_req)
    hits = m._hits("размер ответа turn", turn_context=True, search_as="memory hits after trim")
    assert len(hits) == 1
    assert hits[0]["event_id"] == "acct::remember_low"
    assert hits[0]["score"] == 0.049


def test_single_call_with_draft_does_not_strip_memory(monkeypatch):
    import mcp_skv as m

    packed = {
        "mode": "context",
        "facts": [{"ev": "remember_low", "fact": "the saved hit", "score": 0.049}],
        "memory": {"hits": [{"ev": "remember_low", "text": "the saved hit"}], "shown": 1},
        "deep_search": "nothing reliable found",
        "saved": True,
        "seal": "#1",
    }

    def finish(o, ctx):
        return o

    monkeypatch.setattr(m, "_turn_user_and_chain", lambda: ("u", ""))
    import app.turn_pack as tp
    monkeypatch.setattr(tp, "finish", finish)
    monkeypatch.setattr(m, "_ctx_attach", lambda *a, **k: None)
    monkeypatch.setattr(m, "_duty_shape", lambda o, *a, **k: o)

    out = m._t84_pack(
        packed, "question", "mcp", "", "", "", "", False, "", "",
        answer="the draft answer", second_turn=False,
    )
    import json
    body = json.loads(out)
    assert body["facts"][0]["ev"] == "remember_low"
    assert body["memory"]["hits"]
    out2 = m._t84_pack(
        dict(packed), "question", "mcp", "", "", "", "", False, "", "",
        answer="the draft answer", second_turn=True,
    )
    body2 = json.loads(out2)
    assert "facts" not in body2
    assert "memory" not in body2
