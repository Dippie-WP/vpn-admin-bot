-- 2026-12-05  freeze/v1  —  intent store + clock-pause bookkeeping.
-- STAGED. Applied only by tools/apply-freeze-v1.py --apply (live-write gate).
-- Idempotent: safe to re-run.

-- Enforcement stays in radcheck (`Auth-Type := Reject`), which is what
-- FreeRADIUS actually reads. This table records who asked, why, and until when,
-- so a freeze survives a bot/portal restart and can auto-lift.
CREATE TABLE IF NOT EXISTS identity_locks (
  username   VARCHAR(128) NOT NULL,
  kind       ENUM('freeze','block') NOT NULL DEFAULT 'freeze',
  until_dt   DATETIME NULL,
  reason     VARCHAR(255) NULL,
  actor      VARCHAR(64) NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (username, kind),
  KEY idx_locks_until (until_dt)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Collation MUST match customers.name / radacct.username (utf8mb4_unicode_ci).
-- This server's default is utf8mb4_uca1400_ai_ci (MariaDB 11.x), and comparing
-- identity_locks.username against customers.name then dies with error 1267
-- ("Illegal mix of collations"). Idempotent: a no-op once it matches.
ALTER TABLE identity_locks CONVERT TO CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

-- Clock pause (Zun 2026-12-05 "Clock should pause"). The paid timer lives on the
-- CUSTOMER, the lock on the IDENTITY, so the pause is booked here, once:
--   freeze_paused_from      = when the pause started
--   freeze_expires_snapshot = expires_at at the pause, so a renewal during the
--                             freeze wins instead of being double-credited.
ALTER TABLE customers ADD COLUMN IF NOT EXISTS freeze_paused_from DATETIME NULL;
ALTER TABLE customers ADD COLUMN IF NOT EXISTS freeze_expires_snapshot DATETIME NULL;

-- Rollback (only if the feature is withdrawn):
--   ALTER TABLE customers DROP COLUMN freeze_paused_from, DROP COLUMN freeze_expires_snapshot;
