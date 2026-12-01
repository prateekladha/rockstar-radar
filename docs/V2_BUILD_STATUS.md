# V2 Build Status — overnight 2026-12-01 → 02

Handoff map. **Everything is uncommitted** (you do all git) and **OFF by default** (feature-flagged), so
the live system is 100% unchanged until the flags are flipped. Order built: **P1 → P2 → P4 → P5**.
Excluded per your instruction: both observability layers + the 7 strategy-logic fixes.

**Tests: 381 pass (28 new, zero regressions). Chart `helm template`-validates off (unchanged) and all-on.**

Legend: ✅ done+unit-tested · 🧪 code done, needs LIVE-session verification · 🏗️ code/Helm written +
helm-validated, needs cluster rollout.

## Two boundaries I did not cross (as told)
- **Fidelity gate** proves replay==reality only against a *live* session's captured ticks → built +
  unit-tested on synthetic data. The real replay-vs-live diff is a 2-min step to run in a live session.
- **No blind deploy** of P4/P5 to the live cluster — Helm written + validated, **not applied**. Nothing
  committed.

## P1 — Capture + Store  → `radar/tickstore.py`, tests `tests/test_tickstore.py` (10 ✅)
- ✅ append-only tick log — NON-BLOCKING writer (bounded queue; a full queue drops+counts, never blocks
  the feed), one newline-JSON file/day; invariant tested (written+dropped==total).
- ✅ object-store backend: `LocalObjectStore` (atomic writes) tested · 🏗️ OCI backend = same interface, wire+verify.
- ✅ multi-resolution `derive_bars` (1m/5m/…), tick-time driven, volume-delta correct.
- ✅ `completeness`/`expected_bar_starts` gap detection; ✅ `BarStore` + `HistoryProvider` read-through
  (FYERS fallback on miss → persist; tested fetches-once-then-caches).
- ✅ calendar guard reused (`radar.utils.is_market_day`).
- 🧪 live tap added in `radar/service.py` `on_tick`, **flag `RADAR_TICK_CAPTURE=1` (OFF)** — needs a live
  session to confirm real ticks flow + roll-up to OCI.

## P2 — Replay-to-now  → `radar/replay.py`, tests `tests/test_replay.py` (5 ✅)
- ✅ `replay_to_engine` — reconstructs engine state by replaying stored ticks through the authoritative
  `ingest_closed_bar` path; deterministic; rebuilds the opening range (tested).
- ✅ `fidelity_diff` — replay-best-state vs live `SignalLog` per symbol (tested: clean/mismatch/one-sided).
- 🧪 **Boot-path cutover NOT wired into the live warm-up** (that live-path surgery needs the fidelity
  diff to pass on real data first). Flag reserved: `RADAR_REPLAY_RESTORE`. This is the first live step.

## P4 — Decouple execution  → `deploy/helm/.../order-engine.yaml` (🏗️ helm-validated)
- ✅/🏗️ order engine as its own Deployment; scanner yields `RADAR_ORDER_ENGINE=0` when enabled. Flag
  `orderEngine.enabled` (OFF). Reads state via `SCANNER_HOST=scanner`; order state is DB-backed so
  restart-safe. Needs the controlled rollout to deploy.

## P5 — K8s-native decomposition
- ✅ **CronJob task runner** `server/tasks.py` + tests `tests/test_tasks_cli.py` (6) — `python -m
  server.tasks <name>`, calendar-guarded, failure-isolated.
- 🏗️ **6 CronJobs** `deploy/helm/.../cronjobs.yaml` (helm-validated; IST timeZone) for the stateless
  periodic tasks; scanner yields `RADAR_SCHED=0` when enabled. Flag `cronJobs.enabled` (OFF).
- ✅ **scanner-service controller** `server/scanner_controller.py` — pure `reconcile` (create/delete/
  recycle per-owner scan Jobs) + `run_controller_once` + tests `tests/test_scanner_controller.py` (7).
- 🏗️ `KubeJobManager` (real k8s Jobs adapter) = isolated shell, marked NEEDS CLUSTER VERIFICATION;
  `create_scan_job` V1Job spec is a documented TODO for rollout.
- 🏗️ **RBAC** `deploy/helm/.../scan-jobs-rbac.yaml` (ServiceAccount+Role+RoleBinding, helm-validated).
  Flag `scanJobs.enabled` (OFF).

## First steps when you wake (in order)
1. Review the diffs & commit (your call) — all flags are OFF, so committing changes nothing live.
2. **P1 live check:** enable `RADAR_TICK_CAPTURE=1` on the scanner for one session → confirm the tick log
   fills + rolls up to OCI; wire the OCI backend.
3. **P2 fidelity gate:** after a captured session, run `replay_to_engine` + `fidelity_diff` vs that day's
   `SignalLog`. When clean → wire the boot-path cutover + flip `RADAR_REPLAY_RESTORE`.
4. **P4/P5 rollout:** flip `orderEngine` / `cronJobs` / `scanJobs` one at a time on the cluster, verify,
   finish `KubeJobManager.create_scan_job`. Then the 7 strategy fixes + observability.
