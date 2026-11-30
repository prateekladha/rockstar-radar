#!/usr/bin/env bash
# Open a local tunnel to the Rockstar Oracle ADB (PROD) through the OKE cluster, so you can connect
# from your laptop with a normal Oracle client. The DB is a wallet-less TLS endpoint that only the
# cluster can reach; this relays raw TCP through an in-cluster `socat` pod (TLS stays end-to-end, so
# the server-cert DN still matches). Credentials are read live from the k8s secret.
#
#   ./deploy/db-tunnel.sh              # bring the tunnel up, print creds, stay up until Ctrl-C
#   KEEP_HOSTS=1 ./deploy/db-tunnel.sh # don't remove the /etc/hosts line on exit
#   NS=... SECRET=... ./deploy/db-tunnel.sh
#
# Requires: kubectl pointed at the OKE cluster, and sudo (to add ONE /etc/hosts line for TLS DN-match).
# ⚠ This is the LIVE prod DB. ROCKSTAR_APP is least-privilege; be careful with writes.
set -euo pipefail

NS="${NS:-rockstar-radar}"
SECRET="${SECRET:-rockstar-secrets}"
POD="${POD:-adb-tunnel}"
# Fully-qualified on purpose: the OKE nodes run CRI-O with short-name enforcement, so a bare
# `alpine/socat` is rejected as ambiguous ("short name mode is enforcing").
SOCAT_IMAGE="${SOCAT_IMAGE:-docker.io/alpine/socat:1.8.0.0}"

say(){ printf '\033[1;36m» %s\033[0m\n' "$*"; }
ok(){  printf '\033[1;32m✓ %s\033[0m\n' "$*"; }
err(){ printf '\033[1;31m✗ %s\033[0m\n' "$*" >&2; }

command -v kubectl >/dev/null || { err "kubectl not found"; exit 1; }
kubectl -n "$NS" get secret "$SECRET" >/dev/null 2>&1 \
  || { err "can't read secret/$SECRET in ns/$NS — wrong kube-context?"; exit 1; }

# --- credentials -------------------------------------------------------------
say "Reading DB credentials from secret/$SECRET …"
DB_USER="$(kubectl -n "$NS" get deploy scanner \
  -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="DB_USER")].value}' 2>/dev/null || true)"
DB_USER="${DB_USER:-ROCKSTAR_APP}"
DB_PASS="$(kubectl -n "$NS" get secret "$SECRET" -o jsonpath='{.data.db-app-password}' | base64 -d)"
DB_DSN="$(kubectl -n "$NS" get secret "$SECRET" -o jsonpath='{.data.db-dsn}' | base64 -d)"

ADB_HOST="$(printf '%s' "$DB_DSN" | grep -oiE 'host=[^)]+' | head -1 | cut -d= -f2)"
ADB_PORT="$(printf '%s' "$DB_DSN" | grep -oiE 'port=[0-9]+' | head -1 | cut -d= -f2)"
[ -n "$ADB_HOST" ] && [ -n "$ADB_PORT" ] || { err "couldn't parse host/port from DSN"; exit 1; }
say "ADB endpoint: $ADB_HOST:$ADB_PORT   user: $DB_USER"

# --- teardown on exit --------------------------------------------------------
PF_PID=""; HOSTS_ADDED=0
cleanup(){
  echo; say "Cleaning up …"
  [ -n "$PF_PID" ] && kill "$PF_PID" 2>/dev/null || true
  kubectl -n "$NS" delete pod "$POD" --ignore-not-found --wait=false >/dev/null 2>&1 || true
  if [ "$HOSTS_ADDED" = 1 ] && [ "${KEEP_HOSTS:-0}" != 1 ]; then
    sudo sed -i.bak "/[[:space:]]${ADB_HOST//./\\.}\([[:space:]]\|\$\)/d" /etc/hosts 2>/dev/null \
      && sudo rm -f /etc/hosts.bak 2>/dev/null || true
    say "Removed /etc/hosts entry."
  fi
  ok "Done."
}
trap cleanup EXIT INT TERM

# --- socat relay pod (restricted securityContext + quota-friendly resources) --
say "Starting relay pod $POD …"
kubectl -n "$NS" delete pod "$POD" --ignore-not-found >/dev/null 2>&1 || true
kubectl -n "$NS" apply -f - >/dev/null <<EOF
apiVersion: v1
kind: Pod
metadata: { name: $POD, labels: { app: $POD } }
spec:
  restartPolicy: Never
  containers:
  - name: socat
    image: $SOCAT_IMAGE
    args: ["-dd","TCP-LISTEN:$ADB_PORT,fork,reuseaddr","TCP:$ADB_HOST:$ADB_PORT"]
    resources:
      requests: { cpu: "10m", memory: "16Mi" }
      limits:   { cpu: "100m", memory: "64Mi" }
    securityContext:
      allowPrivilegeEscalation: false
      runAsNonRoot: true
      runAsUser: 1000
      capabilities: { drop: ["ALL"] }
      seccompProfile: { type: RuntimeDefault }
EOF
kubectl -n "$NS" wait --for=condition=Ready "pod/$POD" --timeout=120s

# --- /etc/hosts so the TLS cert DN still matches -----------------------------
if ! grep -qE "[[:space:]]${ADB_HOST//./\\.}([[:space:]]|\$)" /etc/hosts; then
  say "Adding '127.0.0.1 $ADB_HOST' to /etc/hosts (sudo) …"
  echo "127.0.0.1  $ADB_HOST  # rockstar-adb-tunnel" | sudo tee -a /etc/hosts >/dev/null
  HOSTS_ADDED=1
fi

# --- port-forward ------------------------------------------------------------
say "Forwarding 127.0.0.1:$ADB_PORT → ADB via $POD …"
kubectl -n "$NS" port-forward "pod/$POD" "$ADB_PORT:$ADB_PORT" >/tmp/adb-tunnel-pf.log 2>&1 &
PF_PID=$!
sleep 3
kill -0 "$PF_PID" 2>/dev/null || { err "port-forward failed:"; cat /tmp/adb-tunnel-pf.log; exit 1; }

# --- optional connectivity check --------------------------------------------
if command -v python3 >/dev/null && python3 -c 'import oracledb' 2>/dev/null; then
  say "Testing the connection (python-oracledb) …"
  DB_USER="$DB_USER" DB_PASS="$DB_PASS" DB_DSN="$DB_DSN" python3 - <<'PY' || err "connect test failed (tunnel is up; check creds / ADB access-control list)"
import os, oracledb
c = oracledb.connect(user=os.environ['DB_USER'], password=os.environ['DB_PASS'], dsn=os.environ['DB_DSN'])
print("  connected:", c.version)
print("  current user:", c.cursor().execute("select user from dual").fetchone()[0])
PY
fi

ok "Tunnel is live on 127.0.0.1:$ADB_PORT"
cat <<EOF

  Connect from another terminal / your SQL client:
    host     : 127.0.0.1   (or $ADB_HOST — now points at the tunnel)
    port     : $ADB_PORT
    service  : $(printf '%s' "$DB_DSN" | grep -oiE 'service_name=[^)]+' | head -1 | cut -d= -f2)
    user     : $DB_USER
    password : (printed below)
    DSN      : the one shown below (use it verbatim; DN-match needs the real host)

  password :  $DB_PASS

  SQLcl:   sql $DB_USER/'$DB_PASS'@'$DB_DSN'
  python:  python3 -c "import oracledb;print(oracledb.connect(user='$DB_USER',password='...',dsn='''$DB_DSN''').version)"

Leave this running. Press Ctrl-C to tear it all down (pod, port-forward, /etc/hosts line).
EOF

wait "$PF_PID"
