#!/usr/bin/env python3
"""Temporary freeze / unfreeze for prod VPN identities.  (STAGED — not deployed.)

Design rule this file obeys (from PROPOSAL-expiry-softcut-2026-11-07 §0):
    authentication material must never be the authorisation switch.
So a freeze NEVER touches Cleartext-Password / NT-Password / Expiration-as-a-
credential. It writes exactly two standard RADIUS rows and a portal-side intent
row:

    radcheck   username, 'Auth-Type',    ':=', 'Reject'          (check item)
    radreply   username, 'Reply-Message',':=', 'Account temporarily frozen...'
    radius.identity_locks  (username, kind, until_dt, reason, actor)

Unfreeze deletes the intent row and — only when no other lock remains for that
identity — the two RADIUS rows. The customer reconnects with the profile they
already have; nothing is re-provisioned and no password is regenerated.

CLOCK PAUSES (Zun, 2026-12-05: "Clock should pause"). While a customer is
frozen their paid clock must not run down. The timer is per CUSTOMER
(customers.expires_at) while the lock is per IDENTITY, so the pause is booked
once per customer on two columns:

    customers.freeze_paused_from       -- when the pause started
    customers.freeze_expires_snapshot  -- expires_at at the moment of the pause

On release (explicit /unfreeze or the sweeper):
    expires_at = expires_at + (now - freeze_paused_from)
but only if expires_at is unchanged from the snapshot. If it changed (a renewal
happened while frozen), the renewal wins and the pause is just cleared — that
prevents double-crediting a fresh period. The radcheck `Expiration` mirror is
refreshed afterwards, but only when such a row already exists (never introduce a
rejection that wasn't there). Compensation runs exactly once: the same UPDATE
clears freeze_paused_from, so a second release is a no-op.

Why the intent lives in a table and not in radcheck: rlm_sql feeds every
radcheck row to the dictionary. An unknown attribute (e.g. 'Freeze-Until')
makes FreeRADIUS fail the request, so radcheck carries standard attributes only.

Why (username, kind): the bot's short /disconnect block also writes
Auth-Type=Reject. Keyed locks mean a 60s block can never silently cancel a
7-day freeze — the Reject row is removed only when the LAST lock is gone.

CLI (used by the systemd sweeper):
    freeze.py --sweep
    freeze.py --freeze <id|name> --minutes 1440 [--actor X] [--reason "..."]
    freeze.py --unfreeze <id|name> [--actor X]
    freeze.py --status <id|name>
"""
from __future__ import annotations

import argparse
import datetime as _dt
import os
import re
import subprocess
import sys
from urllib.parse import urlparse

import pymysql

SUSPEND_ATTR = "Auth-Type"
SUSPEND_VALUE = "Reject"
REPLY_ATTR = "Reply-Message"
FREEZE_REPLY = "Account temporarily frozen - contact support"
KIND_FREEZE = "freeze"
KIND_BLOCK = "block"
MAX_MINUTES = 60 * 24 * 30  # 30 days

# Kept in sync with portal_auth.format_expiration — that format is live-verified
# against this server (PROPOSAL-expiry-softcut §3): ISO and timezone-suffixed
# values are REJECTED by rlm_sql, and a malformed value fails CLOSED.
EXPIRATION_RE = re.compile(r"^\d{1,2} [A-Z][a-z]{2} \d{4}( \d{2}:\d{2}(:\d{2})?)?$")


# --------------------------------------------------------------------------
# connection
# --------------------------------------------------------------------------
def db_config() -> dict:
    """Parse DB_URL (mysql+pymysql://user:pass@host:port/db) exactly as bot.py does."""
    url = os.environ.get("DB_URL", "mysql+pymysql://portal@127.0.0.1:3306/radius")
    p = urlparse(url)
    return {
        "host": p.hostname or "127.0.0.1",
        "port": int(p.port) if p.port else 3306,
        "user": p.username or "portal",
        "password": p.password or "",
        "database": (p.path or "/radius").lstrip("/") or "radius",
        "connect_timeout": 5,
        "autocommit": True,
        "cursorclass": pymysql.cursors.DictCursor,
    }


def connect():
    return pymysql.connect(**db_config())


def utc_str(dt=None) -> str:
    dt = dt or _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def expiration_value(expires_at) -> str:
    """Render a FreeRADIUS-parseable Expiration value; raises on anything else."""
    if isinstance(expires_at, str):
        value = expires_at.strip()
    else:
        value = expires_at.strftime("%d %b %Y %H:%M:%S")
    if not EXPIRATION_RE.match(value):
        raise ValueError("Expiration value %r is not 'DD MMM YYYY[ HH:MM[:SS]]'" % (value,))
    return value


# --------------------------------------------------------------------------
# lookups
# --------------------------------------------------------------------------
def resolve_customer(conn, ident) -> dict:
    """Accept a numeric id or a customer name. Raises ValueError if unknown."""
    s = str(ident).strip()
    with conn.cursor() as cur:
        if s.isdigit():
            cur.execute("SELECT id, name, is_operator FROM customers WHERE id = %s", (int(s),))
        else:
            cur.execute("SELECT id, name, is_operator FROM customers WHERE name = %s", (s,))
        row = cur.fetchone()
    if not row:
        raise ValueError("no customer matches %r" % (ident,))
    if row.get("is_operator"):
        raise ValueError("refusing to freeze the operator account (%s)" % row["name"])
    return row


def identities_for(conn, customer_name: str) -> list:
    """Every RADIUS identity for a customer: the bare name (always first, it is
    the customer-level marker) + '<name>-<device>'."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT username FROM radcheck "
            "WHERE username = %s OR username LIKE %s",
            (customer_name, customer_name + "-%"),
        )
        rows = cur.fetchall()
    ids = [r["username"] for r in rows]
    if customer_name not in ids:
        ids.insert(0, customer_name)
    return ids


def locks_for(conn, username: str) -> list:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT kind, until_dt, reason, actor, created_at "
            "FROM identity_locks WHERE username = %s ORDER BY kind",
            (username,),
        )
        return cur.fetchall()


def frozen_customers(conn) -> list:
    """Customers holding a live freeze lock, with the latest lift time.

    Used by the /unfreeze picker and the CLI. Joins on customers.name, which is
    utf8mb4_unicode_ci like identity_locks.username (a collation mismatch here
    raises MySQL error 1267).
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT c.id, c.name, c.display_name, MAX(l.until_dt) AS until_dt "
            "FROM identity_locks l JOIN customers c ON c.name = l.username "
            "WHERE l.kind = %s GROUP BY c.id, c.name, c.display_name ORDER BY c.name",
            (KIND_FREEZE,))
        return cur.fetchall()


def _freeze_remaining(conn, customer_name: str) -> int:
    """How many freeze locks this customer still has (bare name + devices)."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) AS n FROM identity_locks "
            "WHERE kind = %s AND (username = %s OR username LIKE %s)",
            (KIND_FREEZE, customer_name, customer_name + "-%"),
        )
        return int(cur.fetchone()["n"])


# --------------------------------------------------------------------------
# core
# --------------------------------------------------------------------------
def freeze(conn, ident, minutes: int, actor: str = "operator", reason: str = None) -> dict:
    """Freeze every identity of a customer for `minutes`. Idempotent.

    Also starts the CLOCK PAUSE for that customer — but only if they have a
    timer that is still running (expires_at in the future). Repeated freezes do
    not reset the pause, so the frozen window is continuous.
    """
    if not isinstance(minutes, int) or minutes <= 0 or minutes > MAX_MINUTES:
        raise ValueError("minutes must be 1..%d" % MAX_MINUTES)
    cust = resolve_customer(conn, ident)
    until = utc_str(_dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)
                    + _dt.timedelta(minutes=minutes))
    ids = identities_for(conn, cust["name"])
    with conn.cursor() as cur:
        for u in ids:
            cur.execute(
                "INSERT INTO identity_locks (username, kind, until_dt, reason, actor) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE until_dt=VALUES(until_dt), reason=VALUES(reason), "
                "actor=VALUES(actor), created_at=NOW()",
                (u, KIND_FREEZE, until, reason, actor),
            )
            cur.execute(
                "INSERT INTO radcheck (username, attribute, op, value) "
                "VALUES (%s, %s, ':=', %s) ON DUPLICATE KEY UPDATE value=VALUES(value)",
                (u, SUSPEND_ATTR, SUSPEND_VALUE),
            )
            cur.execute(
                "DELETE FROM radreply WHERE username = %s AND attribute = %s", (u, REPLY_ATTR)
            )
            cur.execute(
                "INSERT INTO radreply (username, attribute, op, value) VALUES (%s, %s, ':=', %s)",
                (u, REPLY_ATTR, FREEZE_REPLY),
            )
        # clock pause — set once, only when there is a running timer to protect
        cur.execute(
            "UPDATE customers SET freeze_paused_from = UTC_TIMESTAMP(), "
            "freeze_expires_snapshot = expires_at "
            "WHERE id = %s AND freeze_paused_from IS NULL "
            "AND expires_at IS NOT NULL AND expires_at > UTC_TIMESTAMP()",
            (cust["id"],),
        )
        paused = cur.rowcount == 1
    return {"customer": cust["name"], "customer_id": cust["id"], "identities": ids,
            "until": until, "minutes": minutes, "reason": reason, "actor": actor,
            "clock_paused": paused}


def compensate(conn, customer_id: int, customer_name: str) -> dict:
    """Give back the frozen wall-clock time — once. No-op unless the customer's
    last freeze lock is gone and the pause is still open."""
    with conn.cursor() as cur:
        if _freeze_remaining(conn, customer_name) > 0:
            return {"customer": customer_name, "compensated_seconds": 0,
                    "skipped": "another freeze lock remains"}
        # extend once; clearing freeze_paused_from in the same statement makes a
        # second call a no-op. If expires_at moved since the pause (a renewal),
        # the snapshot check fails and we only clear the pause.
        cur.execute(
            "UPDATE customers SET "
            "expires_at = CASE WHEN expires_at = freeze_expires_snapshot "
            "  THEN DATE_ADD(expires_at, INTERVAL TIMESTAMPDIFF(SECOND, freeze_paused_from, UTC_TIMESTAMP()) SECOND) "
            "  ELSE expires_at END, "
            "freeze_paused_from = NULL, freeze_expires_snapshot = NULL, "
            "updated_at = UNIX_TIMESTAMP() "
            "WHERE id = %s AND freeze_paused_from IS NOT NULL",
            (customer_id,),
        )
        applied = cur.rowcount == 1
        if not applied:
            return {"customer": customer_name, "compensated_seconds": 0,
                    "skipped": "no open pause"}
        cur.execute("SELECT expires_at FROM customers WHERE id = %s", (customer_id,))
        new_exp = cur.fetchone()["expires_at"]
        refreshed = 0
        if new_exp is not None:
            ids = identities_for(conn, customer_name)
            ph = ",".join(["%s"] * len(ids))
            cur.execute(
                "UPDATE radcheck SET value = %s WHERE attribute = 'Expiration' "
                "AND username IN (" + ph + ")",
                tuple([expiration_value(new_exp)] + ids),
            )
            refreshed = cur.rowcount
    return {"customer": customer_name, "compensated_seconds": applied and 1 or 0,
            "expires_at": str(new_exp), "expiration_rows_refreshed": refreshed}


def release(conn, username: str, kind: str = None) -> bool:
    """Drop one lock kind (or all kinds) for an identity; remove RADIUS rows only
    when nothing is left. Returns True if the Reject row was removed."""
    with conn.cursor() as cur:
        if kind:
            cur.execute("DELETE FROM identity_locks WHERE username = %s AND kind = %s",
                        (username, kind))
        else:
            cur.execute("DELETE FROM identity_locks WHERE username = %s", (username,))
        cur.execute("SELECT 1 FROM identity_locks WHERE username = %s LIMIT 1", (username,))
        if cur.fetchone() is None:
            cur.execute("DELETE FROM radcheck WHERE username = %s AND attribute = %s AND value = %s",
                        (username, SUSPEND_ATTR, SUSPEND_VALUE))
            cur.execute("DELETE FROM radreply WHERE username = %s AND attribute = %s",
                        (username, REPLY_ATTR))
            return True
    return False


def unfreeze(conn, ident, actor: str = "operator") -> dict:
    """Lift a freeze (leaves any block lock alone) and resume the clock."""
    cust = resolve_customer(conn, ident)
    ids = identities_for(conn, cust["name"])
    cleared = []
    with conn.cursor() as cur:
        for u in ids:
            cur.execute("SELECT 1 FROM identity_locks WHERE username = %s AND kind = %s",
                        (u, KIND_FREEZE))
            if cur.fetchone() is None:
                continue
            release(conn, u, KIND_FREEZE)
            cleared.append(u)
    comp = compensate(conn, cust["id"], cust["name"]) if cleared else {"compensated_seconds": 0}
    return {"customer": cust["name"], "customer_id": cust["id"], "identities": cleared,
            "actor": actor, "clock": comp}


def sweep(conn) -> dict:
    """Auto-lift every lock whose until_dt has passed, then resume the clock for
    any customer whose freeze has fully lifted. Idempotent; safe every minute and
    safe while the bot is down."""
    now = utc_str()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT username, kind FROM identity_locks WHERE until_dt IS NOT NULL AND until_dt <= %s "
            "ORDER BY username, kind", (now,))
        due = cur.fetchall()
        # customers whose customer-level (bare-name) freeze has expired
        cur.execute(
            "SELECT l.username AS name, c.id AS customer_id FROM identity_locks l "
            "JOIN customers c ON c.name = l.username "
            "WHERE l.kind = %s AND l.until_dt IS NOT NULL AND l.until_dt <= %s",
            (KIND_FREEZE, now))
        customers = cur.fetchall()
    lifted = []
    for row in due:
        release(conn, row["username"], row["kind"])
        lifted.append("%s/%s" % (row["username"], row["kind"]))
    resumed = []
    for c in customers:
        comp = compensate(conn, c["customer_id"], c["name"])
        if comp.get("compensated_seconds"):
            resumed.append(c["name"])
    return {"now": now, "lifted": lifted, "clock_resumed": resumed}


def status(conn, ident) -> dict:
    cust = resolve_customer(conn, ident)
    with conn.cursor() as cur:
        cur.execute("SELECT expires_at, freeze_paused_from, freeze_expires_snapshot "
                    "FROM customers WHERE id = %s", (cust["id"],))
        t = cur.fetchone()
    out = {"customer": cust["name"], "customer_id": cust["id"],
           "expires_at": str(t["expires_at"]), "clock_paused_from": str(t["freeze_paused_from"]),
           "identities": []}
    for u in identities_for(conn, cust["name"]):
        with conn.cursor() as cur:
            cur.execute("SELECT attribute, value FROM radcheck WHERE username = %s "
                        "AND attribute IN (%s, 'Expiration') ORDER BY attribute",
                        (u, SUSPEND_ATTR))
            check = cur.fetchall()
        out["identities"].append({"username": u, "check_items": check, "locks": locks_for(conn, u)})
    return out


def drop_live(conn, username: str) -> int:
    """Best-effort: Disconnect-Request for each live session of `username`.

    charon's DAE matches on Acct-Session-Id or Framed-IP-Address -- NOT on
    User-Name (verified 2026-09-22). Returns the number of requests sent, or -1
    when DAE_SECRET is not configured. Never raises: a failed drop does not undo
    the freeze (the Reject row already denies the next auth).
    """
    secret = os.environ.get("DAE_SECRET")
    if not secret:
        return -1
    with conn.cursor() as cur:
        cur.execute(
            "SELECT acctsessionid, framedipaddress FROM radacct "
            "WHERE username = %s AND acctstoptime IS NULL", (username,))
        sessions = cur.fetchall()
    sent = 0
    for s in sessions:
        if s.get("acctsessionid"):
            attrs = "Acct-Session-Id=%s\n" % s["acctsessionid"]
        elif s.get("framedipaddress"):
            attrs = "Framed-IP-Address=%s\n" % s["framedipaddress"]
        else:
            continue
        try:
            subprocess.run(
                ["radclient", "-t", "3", "-r", "1", "127.0.0.1:3799", "disconnect", secret],
                input=attrs, capture_output=True, text=True, timeout=8,
            )
            sent += 1
        except Exception:
            pass
    return sent


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="temporary freeze / unfreeze for VPN identities")
    ap.add_argument("--sweep", action="store_true", help="auto-lift locks whose time has passed")
    ap.add_argument("--freeze", metavar="ID|NAME")
    ap.add_argument("--unfreeze", metavar="ID|NAME")
    ap.add_argument("--status", metavar="ID|NAME")
    ap.add_argument("--minutes", type=int)
    ap.add_argument("--actor", default=os.environ.get("USER", "operator"))
    ap.add_argument("--reason")
    args = ap.parse_args(argv)

    conn = connect()
    try:
        if args.sweep:
            res = sweep(conn)
            print("sweep: %d lock(s) lifted%s; clock resumed for %s" % (
                len(res["lifted"]),
                (" -> " + ", ".join(res["lifted"])) if res["lifted"] else "",
                ", ".join(res["clock_resumed"]) or "nobody"))
            return 0
        if args.freeze:
            res = freeze(conn, args.freeze, args.minutes or 1440, actor=args.actor, reason=args.reason)
            print("frozen %s (%d identity(ies)) until %s UTC; clock %s" % (
                res["customer"], len(res["identities"]), res["until"],
                "paused" if res["clock_paused"] else "not paused (no running timer)"))
            return 0
        if args.unfreeze:
            res = unfreeze(conn, args.unfreeze, actor=args.actor)
            print("unfrozen %s (%d identity(ies) released); clock %s" % (
                res["customer"], len(res["identities"]),
                ("resumed -> expires %s" % res["clock"].get("expires_at"))
                if res["clock"].get("compensated_seconds") else "not paused"))
            return 0
        if args.status:
            print(status(conn, args.status))
            return 0
        ap.print_help()
        return 2
    except ValueError as e:
        print("error: %s" % e, file=sys.stderr)
        return 2
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
