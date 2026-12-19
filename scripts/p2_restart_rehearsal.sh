#!/usr/bin/env bash
# P2 (resume after restart) - rehearsal helper for the owner / coordinator. See docs/P2_RESTART_RUNBOOK.md.
#
#   scripts/p2_restart_rehearsal.sh check   <scanner_id>                       read-only status (any time)
#   scripts/p2_restart_rehearsal.sh offline <day> <scanner_id> <HH:MM> <gap>   replay rehearsal in the pod (after close)
#   scripts/p2_restart_rehearsal.sh kill    <scanner_id>                       kill ONE scanner process, watch it resume
#   scripts/p2_restart_rehearsal.sh block   <scanner_id>                       emergency: no resume for this scanner today
#
# Nothing here deploys, scales or edits the cluster objects. `kill` ends one scanner subprocess inside the
# scanner pod (the in-pod supervisor restarts it within ~2 minutes); `block` writes one marker file on the
# scanner's volume. Both ask for confirmation. No secrets are printed.
set -euo pipefail
NS=${NS:-rockstar-radar}
export SUPPRESS_LABEL_WARNING=True
POD=$(kubectl -n "$NS" get pod -l app=scanner -o jsonpath='{.items[0].metadata.name}')
DAY=$(TZ=Asia/Kolkata date +%F)
ex() { kubectl -n "$NS" exec "$POD" -- sh -c "$1"; }

status() {
  local sid=$1
  ex "cd /app/data;
      echo '--- pod $POD, scanner $sid, day $DAY';
      echo -n 'resume marker : '; cat tickstore/resume/${DAY}_${sid}.state 2>/dev/null || echo '(none today)'; echo;
      echo -n 'alive stamp   : '; cat tickstore/alive/${DAY}_${sid} 2>/dev/null || echo '(none today)'; echo;
      echo -n 'now (IST)     : '; TZ=Asia/Kolkata date -Iseconds;
      echo -n 'scanner pid   : '; cat .scanner_live_${sid}.pid 2>/dev/null; echo;
      echo -n 'tick log      : '; ls -la tickstore/ticks/${DAY}.ndjson 2>/dev/null || echo '(none)';
      echo -n 'last snapshot : '; ls tickstore/snapshots/${DAY}/ 2>/dev/null | grep _${sid}.json | tail -1; echo;
      echo '--- last [resume] lines';
      grep -h '\[resume\]' scanner_${sid}.out | tail -6"
}

case "${1:-}" in
  check)
    status "${2:?scanner id, e.g. u1}" ;;
  offline)
    day=${2:?day}; sid=${3:?scanner id}; crash=${4:?HH:MM}; gap=${5:?gap minutes}
    # Uses a full CPU and hundreds of MB inside the LIVE scanner pod: never while the market is open.
    dow=$(TZ=Asia/Kolkata date +%u); now=$(TZ=Asia/Kolkata date +%H%M)
    if [ "$dow" -le 5 ] && [ "$now" -ge 0845 ] && [ "$now" -le 1545 ]; then
      echo "refused: $(TZ=Asia/Kolkata date +%H:%M) IST on a weekday - run the offline rehearsal after 15:45 or before 08:45"; exit 1
    fi
    echo "Replay rehearsal in $POD: crash $crash, back after $gap min, day $day, scanner $sid (read-only, ~1 CPU for minutes)."
    ex "cd /app && python -m server.resume_rehearsal $day $sid $crash $gap" ;;
  kill)
    sid=${2:?scanner id}
    hhmm=$(TZ=Asia/Kolkata date +%H:%M)
    echo "This kills scanner $sid's process in $POD at $hhmm IST. Its live feed stops until the supervisor restarts it"
    echo "(<= ~2-3 min), then it RESUMES the session (replayRestore is on). Other scanners are not touched."
    read -r -p "Type the scanner id again to confirm: " again
    [ "$again" = "$sid" ] || { echo 'aborted'; exit 1; }
    status "$sid"
    pid=$(ex "cat /app/data/.scanner_live_${sid}.pid 2>/dev/null" | tr -dc '0-9')
    # Only THIS scanner's process: never pid 1 (the pod's own server), and never a stale pid that now belongs to
    # another owner's scanner - the process environment must carry RADAR_SCANNER_ID=<sid>.
    if [ -z "$pid" ] || [ "$pid" -le 1 ] || ! ex "tr '\\0' '\\n' < /proc/$pid/environ | grep -qx 'RADAR_SCANNER_ID=$sid'" 2>/dev/null; then
      echo "scanner $sid is not running as pid '$pid' (no RADAR_SCANNER_ID=$sid in its environment); nothing killed"; exit 1
    fi
    t0=$(date +%s)
    ex "kill -9 $pid"
    echo "killed at $(TZ=Asia/Kolkata date +%T) IST; waiting for the restart and its resume (up to 10 min) ..."
    M=/app/data/tickstore/resume/${DAY}_${sid}.state
    for _ in $(seq 1 120); do
      sleep 5
      mt=$(ex "stat -c %Y $M 2>/dev/null || echo 0")
      [ "${mt:-0}" -ge "$t0" ] || continue                 # no marker from this restart yet
      m=$(ex "cat $M")
      case "$m" in started*) continue ;; esac            # resume still running
      echo "after $(( $(date +%s) - t0 ))s: marker = $m"
      ex "grep -h '\\[resume\\]' /app/data/scanner_${sid}.out | tail -3"
      break
    done
    status "$sid" ;;
  block)
    sid=${2:?scanner id}
    echo "Writes tickstore/resume/${DAY}_${sid}.state = 'blocked ...' so any restart of $sid TODAY uses the old restore"
    echo "(parks stocks that already signalled). Takes effect at the next restart; nothing restarts now."
    read -r -p "Type the scanner id again to confirm: " again
    [ "$again" = "$sid" ] || { echo 'aborted'; exit 1; }
    ex "mkdir -p /app/data/tickstore/resume && echo 'blocked by operator $(date -u +%FT%TZ)' > /app/data/tickstore/resume/${DAY}_${sid}.state"
    status "$sid" ;;
  *)
    sed -n '2,12p' "$0"; exit 2 ;;
esac
