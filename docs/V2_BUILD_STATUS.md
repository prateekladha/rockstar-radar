# V2 Build Status

Last updated: **2026-12-14**. The newest section is first; the original overnight hand-off follows it.

## Status 2026-12-14 — where every phase stands

| Phase | State | What is left |
|---|---|---|
| **P1** capture + store | **Live** since 2026-12-02 | nothing |
| **P2** resume after a restart | **Built, proven on a live session, flag OFF** (`replayRestore.enabled`) | switch the flag on; watch the first real mid-session restart |
| **P3** observability | **First piece built:** the order engine records why each signal was or was not auto-traded, shown on the radar | per-stock drill-down page; pipeline health alerts |
| **P4** separate order engine | **Ready to switch on** (`orderEngine.enabled`), image pinned like the scanner's | switch on after a close and verify on the cluster |
| **P5** CronJobs / per-owner scan Jobs | **Parked** (decision below) | not planned |

### P2 evidence since the build
- **Gate on a live session, fixed engine (2026-12-14):** `python -m server.fidelity_state 2026-12-14 all u1`
  in the scanner pod - **72 of 72 snapshots clean, zero decision differences**; 293 s for the whole day
  including the SMC engine, 356 MB.
- **Restart rehearsals on that session** (`python -m server.resume_rehearsal`, the real boot function on a
  pinned clock, then the rest of the recorded day through a fresh candle builder):

  | Crash -> back | Resume took | After the restart |
  |---|---|---|
  | 09:43:20 -> 09:49:20 | 10 s | identical to live except two breakouts that happened DURING the downtime (never seen, so never signalled); the retest that fell in the gap was judged correctly |
  | 09:52 -> 09:59 | 11 s | 65 of 65 later snapshots identical |
  | 11:02 -> 11:07 | 20 s | identical except one breakout during the downtime |
  | 13:33 -> 13:42 | 44 s | identical except one breakout during the downtime |

  (laptop timings; the pod is roughly 4x slower.) A breakout that happens while the scanner is down is
  missed - by design, as before: no signal is raised late on a price from the past. No false signal
  appeared in any rehearsal.
- Still unproven: a real process kill in the pod during market hours. The rehearsal models the clock and
  the first history fetch after the restart; everything else is the real code and the real data.

### P3 - what exists
`server/order_engine.py` records a verdict at every gate that turns a tradeable signal away (not in the
auto-trade list, outside entry hours, signal too old, already in a position, stopped out today, margin,
size, account block, manual mode - and for SMC: reward-to-risk, no structure break) and when a trade is
placed. Stored in `auto_verdicts` (one row per user, day, strategy, stock; rewritten only when it changes)
and shown on the ORB ticket and the SMC radar row as "Auto-trade: ...". Recording never changes what is
traded.

### P4 - how to switch it on
See the header of `deploy/helm/rockstar/templates/order-engine.yaml`. In short: set `orderEngine.enabled:
true`, push (the pod starts as a standby - the DB engine lease allows only one engine to act), then run the
deploy workflow with `deploy_scanner=true` off-market (the scanner gives the engine up, the new pod takes
the lease). To switch off, set it false AND roll the scanner in the same workflow run.

### P5 - parked, and why
P5 was two things: the scheduler as Kubernetes CronJobs, and each owner's scanner as its own Job.
- The CronJob set covers only the stateless tasks. Starting the scanners at the open, restarting a crashed
  one, the end-of-day stop and the swing refresh act on processes inside the scanner pod; with the flag on
  nothing would start the scanners. The chart now refuses to render with `cronJobs.enabled: true`.
- Per-owner Jobs need the tick store, journals and snapshots - all on one ReadWriteOnce volume - to be
  shared between pods, plus a Job controller that was never finished.
- What P5 was FOR - a restart or deploy that does not wipe the session - is delivered by P2 at a fraction
  of the risk. With two scanners in one pod there is no scaling problem to solve.
Revisit only if the number of broker accounts grows beyond what one pod can run.

## Status 2026-12-13 — P2 boot cutover built (flag OFF)

| Phase | State |
|---|---|
| **P1** capture + store | **Live.** A full tick log every session since 2026-12-02 (~470 MB/day on the scanner PVC, rolled up to object storage). |
| **P2** replay-to-now | **Resume built and verified on real data; flag OFF** (`replayRestore.enabled`). Waiting for one clean gate run on a live session with the fixed engine. |
| **P3** observability | Not started (deferred). The P2 gate doubles as the daily "did live follow the rule" check. |
| **P4** separate order engine | Helm written and validated, not deployed (`orderEngine.enabled: false`). |
| **P5** CronJobs / scan Jobs | Task runner and controller tested; `KubeJobManager.create_scan_job` unfinished; flags off. |

### What changed in P2 and why
The first real run of the state-to-state gate (2026-12-11) showed that **ticks alone cannot rebuild the
engine**: a bar built from websocket ticks is an estimate, and the opening range rebuilt that way differed
from the official one by up to 0.5%. The live engine takes its opening range and its confirmations from
FYERS's official candles, so a faithful resume has to as well.

`radar/resume.py` therefore re-runs the session's **three** live inputs, all of which are on disk, through
the same code the live path uses, on a virtual clock that follows the ticks:

1. every websocket tick (tick log) -> `engine.update_tick` + `LiveCandleBuilder`;
2. the one-second bar-close timer -> `builder.flush_completed`;
3. each official candle **at the time it arrived** (candle journal) -> the reconcile loop's own rule.

To make (3) exact, the candle journal now records `ingested_at_ist` for every official candle.

Nothing is announced while replaying; afterwards every signal keeps its original time, so the 5-minute
entry window and the alert freshness rule treat an old signal as old.

What a real restart adds (the process was down, so some of the session is simply unknown):

- **The replay stops at this scanner's last moment alive**, not at "now". The tick log is shared by every
  scanner process, so each scanner stamps `<tickstore>/alive/<day>_<id>` every 5 seconds and the resume
  ignores ticks logged after its own last stamp. No stamp for the day -> no resume (old restore).
- **The bar in progress at the crash is never closed**, and the replay's candle builder is thrown away:
  the live feed starts a fresh one, whose first bar can only under-count volume (fails closed).
- **The gap's bars are kept for reconciliation** on stocks that were waiting for a retest
  (`SymbolState.gap_ts`): their official candles are judged properly when they arrive - a close back
  inside the range during the downtime still fails the setup - and no live bar is read as a retest while
  they are outstanding. Bars that close while the replay itself runs are gap bars too.
- **Journal cross-check:** any stock with a signal on record today that the replay did not reconstruct is
  parked for the day, as the old restore would have parked it.
- **Fallbacks:** any exception wipes the half-replayed engine and runs the old restore (with its SMC
  re-seeding). A resume that was killed part-way leaves a marker (`<tickstore>/resume/<day>_<id>.state`)
  and is not attempted again that day.

### Evidence
- `tests/test_resume.py`: resuming at any moment and carrying on gives the same engine as never stopping
  (random sessions, official candles arriving up to an hour late), against an independent model of the
  live service.
- Real data, 2026-12-11 (5.2M ticks, 934 official candles), with that day's engine code and the candles'
  arrival times reconstructed from the journal's order: the replay's decisions (state, side, entry, stop,
  target, opening range) were **identical to the live engine's on all 76 snapshots** of the day, for all
  100 stocks. The only differences were momentary tick-path states (WATCH / BREAKOUT_PENDING) on a few
  stocks. Simulated crashes at 10:39, 11:49 and 13:59 resumed to 100, 100 and 98 of 100 exact.
- The same replay with today's (fixed) engine differs from Friday's live engine on up to 28 stocks by the
  close: that is the late-candle bug, seen from the outside.
- A whole-day resume takes about 75 s on a laptop including the SMC engine. Feeding the SMC engine every
  tick took 11 minutes, so the resume passes it only the ticks that can change its state (each bar's first
  tick and every tick that extends the bar's range); on real data that gives the identical SMC state and
  ORB levels on all 100 stocks.
- After real downtime the replay stops at the last logged tick, never closes the bar that was in progress,
  hands the live feed a fresh candle builder, and marks the gap's bars for reconciliation on stocks that
  were waiting for a retest. A resume that was killed part-way is not attempted again that day.

### Also fixed along the way
- Snapshots from two scanner processes were written into one folder with indistinguishable names; they now
  carry the scanner id.
- The day's stock selection is archived beside the tick store (the selection file is overwritten each
  morning, and the gate needs the same instruments).
- `server/fidelity_state.py` now replays through `radar/resume.py` and checks every snapshot in one pass.

### Review
Four independent review passes. Final verdicts: **flag off - safe to deploy, live behaviour unchanged**;
**flag on - no known code defect, but not yet proven for a live session** (evidence missing, below).

### Order of work from here
1. **Deploy with the flag OFF.** From that session on, the journal carries arrival times, snapshots are
   per scanner and the alive stamps exist. **Do not switch the flag on the same day this first ships.**
2. **After that session's close:** `python -m server.fidelity_state <day> all <scanner id>` in the scanner
   pod. Clean = the resume lands where live was, and live followed the rule.
3. **A kill-and-restart rehearsal on the pod, off-market,** with the SMC engine attached: measure replay
   time and peak memory, and compare the bars after the restart with an uninterrupted engine. The snapshot
   gate proves the replay up to a moment; only this proves the handover on the real infrastructure.
4. **If both are clean:** set `replayRestore.enabled: true`, roll the scanner off-market, then test one
   mid-session restart.

Known and accepted with the flag on: the first live bar after a restart is partial and can be judged as a
provisional retest once the gap is reconciled; a stock already RETEST_READY at the crash gets no gap-bar
checks (its ticket is old, so the 5-minute entry window blocks a new entry); the resume tests run without
the SMC engine (the SMC short cut is verified on real data only).
5. **P4, then P5**, one flag at a time, each rolled out and checked after a close - never before a session.

---

# Original hand-off — overnight 2026-12-01 → 02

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

## Session 2 additions (2026-12-01 evening — moving P1/P2 to verifiable)
- ✅ **Tick capture turned ON** for the live session: Helm `tickCapture.enabled: true` → `RADAR_TICK_CAPTURE=1`
  on the scanner, writing to the PVC (`/app/data/tickstore`). Needs a scanner roll to take effect; then
  tomorrow's session produces real tick data.
- ✅ **Completeness report** `server/ticklog.py` (`python -m server.ticklog <day>`) — per-symbol tick/bar
  coverage vs the session grid; the gate that capture is whole before replay is trusted. Tested.
- ✅ **Fidelity gate runner** `server/fidelity.py` (`python -m server.fidelity <day> <user_id>`) — replays
  a captured day (restoring the SAME baselines via the existing `baseline_<day>.json`) and diffs the best
  ORB state per symbol against the live SignalLog. Pure state-extraction tested; full run validates against
  real data tomorrow. **This is the P2 gate** — flip `RADAR_REPLAY_RESTORE` only when its diff is clean.
- Deferred: OCI object-store backend (needs the `oci` SDK added to the image + rebuild; PVC capture is
  enough to verify replay meanwhile).

## Tomorrow (the path from "code" to "verified")
1. **During the session:** capture runs (once the scanner is rolled with `tickCapture` on).
2. **After close:** `python -m server.ticklog <day>` → confirm capture is complete (few/no gaps).
3. Then `python -m server.fidelity <day> 1` → read the replay-vs-live diff.
4. **If clean:** wire the boot cutover + flip `RADAR_REPLAY_RESTORE` → P2 done, mid-session deploys become
   non-destructive. **If dirty:** the diff names the exact divergence to fix.
5. The same captured data backtests the limit-entry change (how many fills B keeps vs drops).

## First steps when you wake (in order)
1. Review the diffs & commit (your call) — all flags are OFF, so committing changes nothing live.
2. **P1 live check:** enable `RADAR_TICK_CAPTURE=1` on the scanner for one session → confirm the tick log
   fills + rolls up to OCI; wire the OCI backend.
3. **P2 fidelity gate:** after a captured session, run `replay_to_engine` + `fidelity_diff` vs that day's
   `SignalLog`. When clean → wire the boot-path cutover + flip `RADAR_REPLAY_RESTORE`.
4. **P4/P5 rollout:** flip `orderEngine` / `cronJobs` / `scanJobs` one at a time on the cluster, verify,
   finish `KubeJobManager.create_scan_job`. Then the 7 strategy fixes + observability.
