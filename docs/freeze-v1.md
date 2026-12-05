# Temporary freeze / unfreeze (v2.6.0)

Operator tool for a *reversible* suspension of one customer. Unlike
`/disable` (portal flag only) or archive (which rewrites credentials), a freeze
denies new authentications **without touching credentials**, so lifting it
restores the customer on the profile they already have.

Implements Change 4 of `PROPOSAL-expiry-softcut` plus a time-boxed auto-lift and
a paused subscription clock.

## Operator surface

```
/freeze <id|name> [30m|2h|7d] [reason]   # default 24h
/unfreeze <id|name>
```

`/customers` marks frozen rows with ❄ and the lift time. The portal API exposes
`POST /api/customers/{id}/freeze` and `/unfreeze`. Both are audited.

## Mechanism

Per RADIUS identity (`<customer>` and `<customer>-<device>`, so every device is
covered):

* `radcheck`  `username | Auth-Type | := | Reject` — standard **check** item
* `radreply`  `username | Reply-Message | := | Account temporarily frozen - contact support`
* `identity_locks (username, kind, until_dt, reason, actor)` — the *intent*

Nothing reads or writes `Cleartext-Password`, `NT-Password` or `Expiration` as a
credential: unfreeze deletes the lock and (only when no lock of any kind remains)
the two RADIUS rows.

Why intent lives in a table and not in `radcheck`: `rlm_sql` feeds every
`radcheck` row to the dictionary, and an unknown attribute makes FreeRADIUS fail
the request. `radcheck` therefore carries standard attributes only.

Why locks are keyed `(username, kind)`: the bot's short `/disconnect` block also
writes `Auth-Type := Reject`. Without the key a 60 s block's revert would cancel
a long freeze — the Reject row is removed only when the **last** lock is gone.

## Clock pauses

`customers.freeze_paused_from` + `freeze_expires_snapshot` book the pause once per
customer (the timer is per customer, the lock per identity). On release:

```
expires_at += (now - freeze_paused_from)
```

and the `Expiration` mirror is refreshed — only when such a row already exists.
If `expires_at` changed since the snapshot (a renewal during the freeze), the
renewal wins and the pause is merely cleared, so a fresh period is never
double-credited. The same statement clears the pause, so a second lift cannot
extend twice.

## Deployment

* `deploy/freeze-sweeper.{service,timer}` — auto-lift every minute (oneshot,
  `User=vpn-portal`, reads `/etc/vpn-portal.env`)
* `deploy/freeze-v1.sql` — idempotent DDL. **Collation matters**: create
  `identity_locks` as `utf8mb4_unicode_ci` to match `customers.name`; the server
  default (`utf8mb4_uca1400_ai_ci` on MariaDB 11) raises error 1267 on the join.
* No FreeRADIUS or charon restart is needed — `rlm_sql` reads per request.

## Verification

* `tools/verify-freeze-v1.sh` — throwaway identity: freeze → reject, credentials
  byte-identical, unfreeze → accept, sweeper auto-lift, clock `+3600s` exactly
  once, `Expiration` mirror refreshed.
* `tools/verify-eap-freeze.sh` — the decisive test: real EAP-MSCHAPv2 must go
  `SUCCESS → FAILURE (frozen) → SUCCESS`. `radtest`/PAP cannot decide this:
  `authorize` runs `eap { ok = return }` before `-sql`, and the `pap` module runs
  after `-sql` and re-sets `Auth-Type`, so **PAP is not blocked by a freeze**.
  That is acceptable only while no NAS on the estate authenticates over PAP.

## Known limits

* If `freeze-sweeper.timer` stops, an expired freeze holds until `/unfreeze`.
* A freeze starting after `expires_at` pauses nothing (no time left to protect);
  an unfreeze then leaves the account expired, which is correct but looks like a
  failed unfreeze — `/status` (CLI) shows `clock_paused_from`.
