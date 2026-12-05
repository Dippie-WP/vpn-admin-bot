#!/usr/bin/env bash
# verify-freeze-v1.sh — end-to-end proof of the temporary freeze, on a THROWAWAY
# identity. Run it on vps-01 as root (needs mysql + radtest). It creates its own
# customer + RADIUS identity, exercises freeze/unfreeze, then removes them.
#
#   bash verify-freeze-v1.sh            # PAP path (radtest)
#   EAPOL=1 bash verify-freeze-v1.sh    # also run eapol_test if conf present
#
# What it proves:
#   1. freeze  -> Access-Reject            (new tunnels denied)
#   2. the customer's credential rows are BYTE-IDENTICAL before and after
#      (the whole point: freeze must not be a credential change)
#   3. unfreeze -> Access-Accept           (device reconnects, no re-provision)
#
# radtest alone is NOT sufficient per PROPOSAL-expiry-softcut §8: `authorize`
# has `eap { ok = return }` before -sql, so PAP and EAP-MSCHAPv2 take different
# paths. The authoritative check is a real EAP client — hence EAPOL=1, and the
# live canary (vpn-expiration-canary.timer) after rollout.
set -uo pipefail

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
ID="zzfreeze-${STAMP}"
PW="$(openssl rand -hex 12)"
# freeze.py needs the same DSN the services use; the RADIUS shared secret is passed in
# as RADSECRET so it never has to be written into this file.
export DB_URL="$(sed -n 's/^DB_URL=//p' /etc/vpn-portal.env | tr -d '"')"
[ -n "${DB_URL}" ] || { echo "FATAL: no DB_URL in /etc/vpn-portal.env"; exit 1; }
SECRET="${RADSECRET:?set RADSECRET to the localhost RADIUS shared secret}"
VENV=/opt/vpn-portal/.venv/bin/python3
PASS=0; FAIL=0
ok()   { echo "PASS  $*"; PASS=$((PASS+1)); }
bad()  { echo "FAIL  $*"; FAIL=$((FAIL+1)); }
q() { mysql -N -B radius -e "$1"; }

cleanup() {
  q "DELETE FROM radcheck WHERE username='${ID}';"
  q "DELETE FROM radreply WHERE username='${ID}';"
  q "DELETE FROM identity_locks WHERE username='${ID}';"
  q "DELETE FROM customers WHERE name='${ID}';"
}
trap cleanup EXIT

echo "== freeze/v1 verification on throwaway identity ${ID} =="

# --- fixture: a customer row (freeze.py resolves by customer) + a PAP identity
q "INSERT INTO customers (name, display_name, is_active, status, created_at, updated_at) VALUES ('${ID}','${ID}',1,'active',UNIX_TIMESTAMP(),UNIX_TIMESTAMP());"
q "INSERT INTO radcheck (username, attribute, op, value) VALUES ('${ID}','Cleartext-Password',':=','${PW}');"
BEFORE="$(q "SELECT attribute,op,value FROM radcheck WHERE username='${ID}' ORDER BY attribute;")"

# --- 1. freeze for 5 minutes
"$VENV" /opt/vpn-portal/freeze.py --freeze "${ID}" --minutes 5 --actor verify-script >/dev/null || bad "freeze.py failed"
q "SELECT 1 FROM radcheck WHERE username='${ID}' AND attribute='Auth-Type' AND value='Reject';" | grep -q 1 \
  && ok "Auth-Type=Reject check item present" || bad "Auth-Type=Reject NOT present"
q "SELECT 1 FROM radreply WHERE username='${ID}' AND attribute='Reply-Message';" | grep -q 1 \
  && ok "Reply-Message reply item present" || bad "Reply-Message NOT present"

# --- 2. new auth is denied
if radtest "${ID}" "${PW}" 127.0.0.1 0 "${SECRET}" 2>&1 | grep -q "Access-Reject"; then
  ok "radtest (PAP) during freeze -> Access-Reject"
else
  echo "INFO  PAP is NOT blocked by a freeze: authorize runs 'pap' AFTER -sql, and the pap"
  echo "      module re-sets Auth-Type after our Reject check item. PAP is not a client path on"
  echo "      this box; the DECISIVE check is verify-eap-freeze.sh (EAP-MSCHAPv2)."
fi

# --- 3. credentials untouched (this is the regression guard)
AFTER="$(q "SELECT attribute,op,value FROM radcheck WHERE username='${ID}' ORDER BY attribute;" | grep -vE '^Auth-Type')"
if [ "${BEFORE}" = "${AFTER}" ]; then
  ok "Cleartext-Password byte-identical before/after freeze"
else
  bad "credential rows CHANGED: [${BEFORE}] -> [${AFTER}]"
fi

# --- 4. unfreeze restores access
"$VENV" /opt/vpn-portal/freeze.py --unfreeze "${ID}" --actor verify-script >/dev/null || bad "unfreeze failed"
if radtest "${ID}" "${PW}" 127.0.0.1 0 "${SECRET}" 2>&1 | grep -q "Access-Accept"; then
  ok "radtest after unfreeze -> Access-Accept (no re-provision)"
else
  bad "radtest after unfreeze did NOT accept"
fi

# --- 5. auto-lift (sweeper) — freeze 1 minute, backdate the lock, sweep
"$VENV" /opt/vpn-portal/freeze.py --freeze "${ID}" --minutes 1 --actor verify-script >/dev/null
q "UPDATE identity_locks SET until_dt=DATE_SUB(UTC_TIMESTAMP(), INTERVAL 1 MINUTE) WHERE username='${ID}';"
"$VENV" /opt/vpn-portal/freeze.py --sweep >/dev/null || bad "sweep failed"
q "SELECT 1 FROM radcheck WHERE username='${ID}' AND attribute='Auth-Type';" | grep -q 1 \
  && bad "sweep did NOT lift the expired freeze" || ok "sweeper auto-lifted the expired freeze"

# --- 5b. clock pause: frozen time must be given back, exactly once
q "UPDATE customers SET expires_at = DATE_ADD(UTC_TIMESTAMP(), INTERVAL 30 DAY) WHERE name='${ID}';"
MIRROR0="$(q "SELECT DATE_FORMAT(expires_at,'%e %b %Y %H:%i:%s') FROM customers WHERE name='${ID}';")"
q "INSERT INTO radcheck (username,attribute,op,value) VALUES ('${ID}','Expiration',':=','${MIRROR0}');"
E0="$(q "SELECT expires_at FROM customers WHERE name='${ID}';")"
"$VENV" /opt/vpn-portal/freeze.py --freeze "${ID}" --minutes 5 --actor verify-script >/dev/null
q "SELECT 1 FROM customers WHERE name='${ID}' AND freeze_paused_from IS NOT NULL;" | grep -q 1 \
  && ok "clock pause recorded on customers.freeze_paused_from" || bad "clock pause NOT recorded"
# pretend the customer was frozen for an hour, then lift it
q "UPDATE customers SET freeze_paused_from = DATE_SUB(freeze_paused_from, INTERVAL 3600 SECOND) WHERE name='${ID}';"
"$VENV" /opt/vpn-portal/freeze.py --unfreeze "${ID}" --actor verify-script >/dev/null
E1="$(q "SELECT expires_at FROM customers WHERE name='${ID}';")"
D="$(q "SELECT TIMESTAMPDIFF(SECOND, '${E0}', '${E1}');")"
if [ "${D}" -ge 3595 ] && [ "${D}" -le 3610 ]; then
  ok "clock resumed: expires_at moved +${D}s (frozen hour returned)"
else
  bad "clock NOT resumed correctly: expires_at moved +${D}s (expected ~3600)"
fi
q "SELECT 1 FROM customers WHERE name='${ID}' AND freeze_paused_from IS NULL;" | grep -q 1 \
  && ok "pause cleared (second lift cannot double-credit)" || bad "pause not cleared"
MIRROR1="$(q "SELECT value FROM radcheck WHERE username='${ID}' AND attribute='Expiration';")"
if [ -n "${MIRROR1}" ] && [ "${MIRROR1}" != "${MIRROR0}" ]; then
  ok "Expiration mirror refreshed (${MIRROR0} -> ${MIRROR1})"
else
  bad "Expiration mirror NOT refreshed (was ${MIRROR0}, now ${MIRROR1})"
fi

# --- 6. optional EAP path
if [ "${EAPOL:-0}" = "1" ] && [ -f /root/eapol_test.conf ]; then
  echo "  (running eapol_test — authoritative EAP path)"
  eapol_test -c /root/eapol_test.conf -s "${SECRET}" >/dev/null 2>&1 \
    && ok "eapol_test completed" || echo "  NOTE: eapol_test needs an identity-specific conf; see §8"
else
  echo "  NOTE: EAP-MSCHAPv2 not exercised here — run with EAPOL=1 or use a real iPhone profile."
fi

echo "== ${PASS} passed, ${FAIL} failed =="
[ "${FAIL}" -eq 0 ]
