#!/usr/bin/env python3
"""Read-only CLI to inspect SKV conversion funnel daily counts and ratios."""
from __future__ import annotations

import argparse
import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC_DIR = os.path.join(_REPO_ROOT, "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from app import funnel_metrics as _fm


_SHORT_LABELS = {
    "landing_view": "land",
    "guide_view": "guide",
    "profile_view": "prof",
    "oauth_github_start": "gh_st",
    "oauth_github_complete": "gh_ok",
    "magic_link_request": "magic",
    "signup_complete": "signup",
    "first_mcp_turn": "mcp1st",
}


def format_report(data: dict) -> str:
    events = data["events"]
    dates = data["dates"]
    by_day = data["by_day"]
    totals = data["totals"]
    conv = data["conversions"]

    headers = ["day"] + [_SHORT_LABELS.get(ev, ev[:7]) for ev in events]
    col_w = [10] + [max(6, len(h)) for h in headers[1:]]

    def _row(cells):
        return "  ".join(
            str(c).ljust(w) if i == 0 else str(c).rjust(w)
            for i, (c, w) in enumerate(zip(cells, col_w))
        )

    lines = [
        f"SKV Funnel Stats (last {data['days']} UTC days)",
        _row(headers),
        "  ".join("-" * w for w in col_w),
    ]
    for d in dates:
        row = by_day[d]
        lines.append(_row([d] + [row.get(ev, 0) for ev in events]))
    lines.append("  ".join("-" * w for w in col_w))
    lines.append(_row(["TOTAL"] + [totals.get(ev, 0) for ev in events]))
    lines.append("")
    lines.append("Conversions:")
    lines.append(
        f"  oauth_github_start / landing_view : {conv['oauth_github_start_per_landing'] * 100:6.2f}%"
    )
    lines.append(
        f"  oauth_github_complete / start     : {conv['oauth_github_complete_per_start'] * 100:6.2f}%"
    )
    lines.append(
        f"  magic_link_request / landing_view : {conv['magic_link_per_landing'] * 100:6.2f}%"
    )
    lines.append(
        f"  signup_complete / landing_view    : {conv['signup_per_landing'] * 100:6.2f}%"
    )
    lines.append(
        f"  first_mcp_turn / signup_complete  : {conv['first_mcp_turn_per_signup'] * 100:6.2f}%"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Print SKV server-side conversion funnel stats (read-only)."
    )
    parser.add_argument(
        "--days", type=int, default=7, help="Number of UTC days to show (default: 7)"
    )
    parser.add_argument(
        "--db",
        type=str,
        default=None,
        help=f"Path to funnel SQLite DB (default: $SKV_FUNNEL_DB or {_fm.DEFAULT_DB_PATH})",
    )
    args = parser.parse_args(argv)
    data = _fm.summary(days=args.days, db=args.db, read_only=True)
    print(format_report(data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
