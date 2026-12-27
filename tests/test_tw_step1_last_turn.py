"""Step 1 must refresh tw.last_turn so turn_reminder is not hours-stale.

After 0b1a218 the context-only turn counted as a turn but called
_tw_turn(saved=False), which left tw.last_turn on the previous saved Step 2.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_step1_callsite_counts_turn_watch():
    src = (ROOT / "mcp" / "tools_turn.py").read_text(encoding="utf-8")
    assert "_tw_turn(False, 0, _msg_ref_span(msg_ref, user_message), count=True)" in src


def test_step1_clears_stale_turn_reminder(tmp_path, monkeypatch):
    import sys

    mcp_dir = str(ROOT / "mcp")
    if mcp_dir not in sys.path:
        sys.path.insert(0, mcp_dir)
    import mcp_skv as m

    db = str(tmp_path / "tw.db")
    monkeypatch.setattr(m, "COMPACT_DB", db)
    monkeypatch.setattr(m, "_tw_key", lambda: "k-step1")

    import time

    now = time.time()
    stale = now - 349 * 60
    c = m._tw_db()
    c.execute(
        "insert or replace into tw values(?,?,?,?,?,?)",
        ("k-step1", stale, stale, 3, 10, 1),
    )
    c.commit()
    c.close()

    rem_before = m._tw_touch("board")
    assert "last turn" in rem_before
    assert "min ago" in rem_before
    mins_before = int((time.time() - stale) / 60)
    assert mins_before >= 340

    m._tw_turn(False, 0, (10, 10), count=True)
    rem_after = m._tw_touch("board")
    assert rem_after == ""

    c = m._tw_db()
    lt = c.execute("select last_turn from tw where k=?", ("k-step1",)).fetchone()[0]
    c.close()
    assert abs(float(lt) - time.time()) < 5
    # count=True must not treat Step 1 as a saved turn for msg_ref.
    assert m._tw_ref("k-step1", (10, 10), False)[0] == 0
