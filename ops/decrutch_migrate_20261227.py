"""Narrow actor-label migration. Default is dry-run. --apply writes.

Changes one label to grok-bot, only in the owner's account database, only on
the owner's chain and on rows whose chain is empty. Turn-watch keys in the
compact databases are included when the key is that same label.

Never touches the tire-business chain or the three excluded labels.
Prints counts only. Aborts before any write if the registry does not prove
the mapping, or if a tire-chain row would change.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys

LABEL = "tok:c1987a6d066f7f69"
NAME = "grok-bot"
OWNER_CHAIN = "ch_08edce8f93d0480b"
TIRE_CHAIN = "ch_4f88b52216bf4207"
EXCLUDED = (
    "tok:f54470413f9a73c4",
    "tok:e66a17fc40d16c37",
    "tok:795e8f890674a2cd",
)
PREFIX = LABEL.split(":", 1)[1]

DEFAULT_ACCOUNT = "/data/skv/metadata_store/denizchavdarovgmailcom.db"
DEFAULT_MCP = "/data/skv/metadata_store/compact_state_mcp.db"
DEFAULT_REST = "/data/skv/metadata_store/compact_state_rest.db"


class Abort(SystemExit):
    pass


def _connect(path: str, write: bool) -> sqlite3.Connection:
    if write:
        return sqlite3.connect(path)
    return sqlite3.connect("file:%s?mode=ro" % path, uri=True)


def _cols(conn, table: str) -> set:
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}
    except sqlite3.Error:
        return set()


def _has(conn, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return bool(row)


def proven(conn) -> bool:
    """True only when actor_alias or the agent registry maps this label to grok-bot on the owner chain."""
    if _has(conn, "actor_alias") and "label" in _cols(conn, "actor_alias"):
        row = conn.execute(
            "SELECT actor_id FROM actor_alias WHERE label=?", (LABEL,)
        ).fetchone()
        if row and (row[0] or "").strip() == NAME:
            return True
    if _has(conn, "agents") and {"token_hash", "name", "chain_id"} <= _cols(conn, "agents"):
        row = conn.execute(
            "SELECT 1 FROM agents WHERE chain_id=? AND name=? AND token_hash LIKE ?",
            (OWNER_CHAIN, NAME, PREFIX + "%"),
        ).fetchone()
        if row:
            return True
    return False


def _guard_excluded(conn) -> None:
    """The excluded labels and the tire chain are never update targets."""
    if LABEL in EXCLUDED or LABEL == "":
        raise Abort("abort: target label is excluded")
    if not _has(conn, "event_metadata"):
        return
    cols = _cols(conn, "event_metadata")
    if "actor_agent_id" not in cols:
        return
    chain_col = "chain_id" if "chain_id" in cols else None
    if chain_col:
        hit = conn.execute(
            "SELECT 1 FROM event_metadata WHERE actor_agent_id=? AND %s=? LIMIT 1" % chain_col,
            (LABEL, TIRE_CHAIN),
        ).fetchone()
        # A tire-chain row of this label must not be in the write set.
        # The write set is owner chain or empty chain, so a tire row is safe
        # only when the tire chain is neither of those. Abort if it is.
        if hit and (TIRE_CHAIN == OWNER_CHAIN or TIRE_CHAIN == ""):
            raise Abort("abort: tire chain would change")
    for bad in EXCLUDED:
        # The statement below is the only writer. It never names these labels.
        if bad == LABEL:
            raise Abort("abort: excluded label is the target")


def _chain_counts(conn, table: str, column: str) -> list:
    if not _has(conn, table):
        return []
    cols = _cols(conn, table)
    if column not in cols:
        return []
    if "chain_id" in cols:
        rows = conn.execute(
            "SELECT IFNULL(chain_id,''), COUNT(*) FROM %s WHERE %s=? "
            "AND (chain_id=? OR IFNULL(chain_id,'')='') GROUP BY IFNULL(chain_id,'')"
            % (table, column),
            (LABEL, OWNER_CHAIN),
        ).fetchall()
        bad = conn.execute(
            "SELECT 1 FROM %s WHERE %s=? AND chain_id=? LIMIT 1" % (table, column),
            (LABEL, TIRE_CHAIN),
        ).fetchone()
        if bad and TIRE_CHAIN in (OWNER_CHAIN, ""):
            raise Abort("abort: tire chain would change")
        return [(table, r[0], int(r[1])) for r in rows if int(r[1])]
    n = conn.execute(
        "SELECT COUNT(*) FROM %s WHERE %s=?" % (table, column), (LABEL,)
    ).fetchone()
    return [(table, "-", int(n[0]))] if n and int(n[0]) else []


def account_plan(conn) -> list:
    _guard_excluded(conn)
    out = []
    out += _chain_counts(conn, "event_metadata", "actor_agent_id")
    out += _chain_counts(conn, "summary_duty_leases", "agent_id")
    out += _chain_counts(conn, "l1_letter", "actor_id")
    if _has(conn, "agent_light_state") and "actor_id" in _cols(conn, "agent_light_state"):
        n = conn.execute(
            "SELECT COUNT(*) FROM agent_light_state WHERE actor_id=?", (LABEL,)
        ).fetchone()
        if n and int(n[0]):
            out.append(("agent_light_state", "-", int(n[0])))
    return out


def _apply_chain(conn, table: str, column: str) -> int:
    if not _has(conn, table) or column not in _cols(conn, table):
        return 0
    cols = _cols(conn, table)
    if "chain_id" in cols:
        cur = conn.execute(
            "UPDATE %s SET %s=? WHERE %s=? AND (chain_id=? OR IFNULL(chain_id,'')='')"
            % (table, column, column),
            (NAME, LABEL, OWNER_CHAIN),
        )
        return cur.rowcount if cur.rowcount is not None else 0
    cur = conn.execute(
        "UPDATE %s SET %s=? WHERE %s=?" % (table, column, column),
        (NAME, LABEL),
    )
    return cur.rowcount if cur.rowcount is not None else 0


def apply_account(conn) -> list:
    if not proven(conn):
        raise Abort("abort: mapping not proven")
    _guard_excluded(conn)
    done = []
    for table, column in (
        ("event_metadata", "actor_agent_id"),
        ("summary_duty_leases", "agent_id"),
        ("l1_letter", "actor_id"),
        ("agent_light_state", "actor_id"),
    ):
        n = _apply_chain(conn, table, column)
        if n:
            done.append((table, n))
    conn.commit()
    return done


def _watch_keys(conn, table: str) -> list:
    if not _has(conn, table) or "k" not in _cols(conn, table):
        return []
    rows = conn.execute("SELECT k, COUNT(*) FROM %s GROUP BY k" % table).fetchall()
    hit = []
    suffix = "#" + LABEL
    for key, n in rows:
        key = key or ""
        if any(key == bad or key.endswith("#" + bad) for bad in EXCLUDED):
            continue
        if key == LABEL or key.endswith(suffix):
            hit.append((table, key.count("#") and key.split("#", 1)[0] or "-", int(n)))
    return hit


def watch_plan(conn) -> list:
    out = []
    for table in ("tw_ref", "tw_cov", "rtw_ref", "rtw_cov"):
        out += _watch_keys(conn, table)
    return out


def apply_watch(conn) -> int:
    n = 0
    suffix = "#" + LABEL
    for table in ("tw_ref", "tw_cov", "rtw_ref", "rtw_cov"):
        if not _has(conn, table) or "k" not in _cols(conn, table):
            continue
        rows = conn.execute("SELECT k FROM %s" % table).fetchall()
        for (key,) in rows:
            key = key or ""
            if any(key == bad or key.endswith("#" + bad) for bad in EXCLUDED):
                continue
            if key == LABEL:
                new = NAME
            elif key.endswith(suffix):
                new = key[: -len(LABEL)] + NAME
            else:
                continue
            if new == key:
                continue
            # A row for the new key may already exist. Drop the old key's
            # counters only when the new key is already there; otherwise rename.
            exists = conn.execute(
                "SELECT 1 FROM %s WHERE k=? LIMIT 1" % table, (new,)
            ).fetchone()
            if exists:
                conn.execute("DELETE FROM %s WHERE k=?" % table, (key,))
            else:
                conn.execute("UPDATE %s SET k=? WHERE k=?" % table, (new, key))
            n += 1
    conn.commit()
    return n


def _print_plan(kind: str, rows: list) -> None:
    if not rows:
        print("%s none 0" % kind)
        return
    for table, chain, n in rows:
        chain_s = chain if chain not in ("", None) else "(empty)"
        print("%s %s chain=%s count=%s" % (kind, table, chain_s, n))


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--account", default=DEFAULT_ACCOUNT)
    p.add_argument("--mcp", default=DEFAULT_MCP)
    p.add_argument("--rest", default=DEFAULT_REST)
    p.add_argument("--apply", action="store_true")
    args = p.parse_args(argv)
    write = bool(args.apply)
    try:
        account = _connect(args.account, write)
    except sqlite3.Error as exc:
        print("abort: account db", type(exc).__name__)
        return 2
    try:
        if not proven(account):
            print("abort: mapping not proven")
            return 2
        rows = account_plan(account)
        _print_plan("account", rows)
        if write:
            apply_account(account)
            print("account applied")
    except Abort as exc:
        print(str(exc))
        return 2
    finally:
        account.close()
    for kind, path in (("mcp", args.mcp), ("rest", args.rest)):
        try:
            conn = _connect(path, write)
        except sqlite3.Error as exc:
            print("abort: %s db %s" % (kind, type(exc).__name__))
            return 2
        try:
            plan = watch_plan(conn)
            _print_plan(kind, plan)
            if write and plan:
                apply_watch(conn)
                print("%s applied" % kind)
        finally:
            conn.close()
    print("mode=%s" % ("apply" if write else "dry-run"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
