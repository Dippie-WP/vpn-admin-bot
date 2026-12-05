#!/usr/bin/env bash
# verify-eap-freeze.sh — the DECISIVE test: does a freeze block a real
# EAP-MSCHAPv2 authentication, which is the VPN's actual auth path?
#
# radtest/PAP cannot answer this: `authorize` runs `eap { ok = return }` BEFORE
# `-sql` (PROPOSAL-expiry-softcut §8), so PAP and EAP take different paths.
# Run on vps-01 as root:
#   sudo -n RADSECRET=<localhost secret> bash verify-eap-freeze.sh
set -uo pipefail
export DB_URL="$(sed -n 's/^DB_URL=//p' /etc/vpn-portal.env | tr -d '"')"
[ -n "${DB_URL}" ] || { echo "FATAL: no DB_URL in /etc/vpn-portal.env"; exit 1; }
SECRET="${RADSECRET:?set RADSECRET to the localhost RADIUS shared secret}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"; ID="zzeap-${STAMP}"; PW="$(openssl rand -hex 12)"
VENV=/opt/vpn-portal/.venv/bin/python3
CONF="/tmp/eapol-${STAMP}.conf"
PASS=0; FAIL=0
ok()  { echo "PASS  $*"; PASS=$((PASS+1)); }
bad() { echo "FAIL  $*"; FAIL=$((FAIL+1)); }
q() { mysql -N -B radius -e "$1"; }

cat > "$CONF" <<EOF
network={
  key_mgmt=IEEE8021X
  eap=MSCHAPV2
  identity="${ID}"
  password="${PW}"
  phase2="auth=MSCHAPV2"
}
EOF
cleanup() {
  q "DELETE FROM radcheck WHERE username='${ID}';"
  q "DELETE FROM radreply WHERE username='${ID}';"
  q "DELETE FROM identity_locks WHERE username='${ID}';"
  q "DELETE FROM customers WHERE name='${ID}';"
  rm -f "$CONF"
}
trap cleanup EXIT

q "INSERT INTO customers (name,display_name,is_active,status,created_at,updated_at) VALUES ('${ID}','${ID}',1,'active',UNIX_TIMESTAMP(),UNIX_TIMESTAMP());"
q "INSERT INTO radcheck (username,attribute,op,value) VALUES ('${ID}','Cleartext-Password',':=','${PW}');"

eap() { eapol_test -c "$CONF" -a 127.0.0.1 -p 1812 -s "$SECRET" -t 15 -n 1 2>&1 | tail -4; }

echo "== EAP-MSCHAPv2 freeze test on ${ID} =="
echo "-- baseline (not frozen)"
OUT="$(eap)"; echo "$OUT"
echo "$OUT" | grep -qi success && ok "baseline EAP succeeds" || bad "baseline EAP failed (fixture problem, not the freeze)"

"$VENV" /opt/vpn-portal/freeze.py --freeze "$ID" --minutes 5 --actor verify-eap >/dev/null
echo "-- frozen"
OUT="$(eap)"; echo "$OUT"
echo "$OUT" | grep -qi success && bad "FROZEN identity STILL authenticated over EAP" || ok "frozen identity rejected over EAP"

"$VENV" /opt/vpn-portal/freeze.py --unfreeze "$ID" --actor verify-eap >/dev/null
echo "-- after unfreeze"
OUT="$(eap)"; echo "$OUT"
echo "$OUT" | grep -qi success && ok "EAP restored after unfreeze (no re-provision)" || bad "EAP NOT restored after unfreeze"

echo "== ${PASS} passed, ${FAIL} failed =="
[ "${FAIL}" -eq 0 ]
