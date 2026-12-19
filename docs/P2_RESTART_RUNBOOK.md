# P2 - kill-and-restart rehearsal runbook

Last updated: **2026-12-19**. For the owner / coordinator. Nothing here is run by the build agents.

**State to know first:** `replayRestore.enabled` has been **true in the chart since commit 77a4783
(2026-12-14)** and the live scanner pod runs with `RADAR_REPLAY_RESTORE=1`. So far every resume in prod
happened **before the open** (markers on the PVC: 2026-12-17 08:45 "done in 0s", 2026-12-18 09:13 "done in
2s"). **No resume after a real mid-session crash has happened yet.** Any scanner restart during market
hours (OOM, eviction, a `deploy_scanner=true` run, the supervisor restarting a crashed process) IS the live
test - so this runbook is about doing that test deliberately, at a quiet moment, with eyes on it.

Helper: `scripts/p2_restart_rehearsal.sh` (kubectl against namespace `rockstar-radar`; asks before acting;
prints no secrets; `kill` only touches a process whose environment carries `RADAR_SCANNER_ID=<sid>`; `offline`
refuses on weekdays 08:45-15:45 IST).

## 0. Before - the code in this change must be deployed first
The hardening in this change (time/memory budget, SMC rolled back on a failed resume, no engine hooks fired
during replay, memory-bounded tick roll-up) is only in the scanner after an **off-market**
`deploy_scanner=true` run. Do not run step 2 on an older image.

## 1. Off-market rehearsal (after the close, any day with a captured session)
```
scripts/p2_restart_rehearsal.sh offline 2026-12-22 u1 13:33 9
```
Replays that day in the scanner pod through the real boot function (`radar.service._resume_or_fall_back`),
pins the clock at the restart, then feeds the rest of the recorded day and compares with every later live
snapshot. Pass = `resumed in N s` with N well under 360 (the budget), `peak memory` well under 700 MB, and
"later snapshots identical" except breakouts that happened inside the gap. Repeat for one morning crash
(10:05, gap 5) and one late crash (14:30, gap 10). Write the three lines into docs/V2_BUILD_STATUS.md.

## 2. The live kill (market hours, quiet moment: 11:00-13:30 IST; one scanner; owner watching)
Pre-checks (all must hold):
* `scripts/p2_restart_rehearsal.sh check u1` - alive stamp is seconds old, the tick log is growing, a
  snapshot was written in the last 5-10 minutes, no marker other than a morning `done`;
* the radar's pipeline line is green; the owner has no live position that relies on an ORB/SMC exit that
  could trigger in the next ~5 minutes (stops at the broker are unaffected - they are broker orders);
* note which stocks are CONFIRMED (waiting for a retest) and which RETEST_READY right now (radar).

Run:
```
scripts/p2_restart_rehearsal.sh kill u1
```
It kills only u1's scanner process (never pid 1 / the pod); the pod's supervisor restarts it within about
2-3 minutes; the new process warms up, resumes, writes the marker and the `[resume] session resumed ...`
line; the helper prints both. Expected: `done ... in <60s` (pod), "opening range ready for ~100/100",
a handful of gap bars left for reconciliation.

Verify in the next 15 minutes:
1. the radar shows the same CONFIRMED / RETEST_READY stocks as before the kill (a breakout that happened
   during the downtime may be added once its official candle is reconciled - that is by design);
2. no Telegram alert was re-sent for an old signal (the replay is silent);
3. no auto-trade was opened from an old signal (the auto-trader's 5-minute freshness rule);
4. pipeline line green again; the pipeline alerts (if the downtime passed 2 minutes) say "Recovered".

After the close:
```
kubectl -n rockstar-radar exec deploy/scanner -- python -m server.fidelity_state <today> all u1
```
The snapshots before the kill must be clean as on every day; the ones after it show exactly what the restart
changed (expected: only stocks with a breakout inside the downtime).

## 3. If anything looks wrong
* **Stop resumes for the rest of today** without restarting anything:
  `scripts/p2_restart_rehearsal.sh block u1` - the next restart of u1 today uses the old restore (stocks that
  already signalled are parked for the day). Tomorrow it is back on.
* **Turn it off**: set `replayRestore.enabled: false` in `deploy/helm/rockstar/values.yaml`, push, and run
  the deploy workflow with `deploy_scanner=true` **off-market** (the flag only reaches the scanner on a roll).
* The resume falls back by itself (old restore) on: no tick log, no alive stamp, an unfinished earlier
  attempt today, any exception, more than `RADAR_RESUME_MAX_SECONDS` (360 s) of replay, or the process
  growing by more than `RADAR_RESUME_MAX_RSS_GROWTH_MB` (450 MB) during it, or the pod's memory working set
  passing `RADAR_RESUME_MAX_POD_MEMORY_FRACTION` (85%) of its limit. The marker then reads `failed
  ... <reason>` and the scanner continues exactly as before this feature.
