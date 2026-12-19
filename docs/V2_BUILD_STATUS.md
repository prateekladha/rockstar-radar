# V2 Build Status

Last updated: **2026-12-19**. The newest section is first; the original overnight hand-off follows it.

## Status 2026-12-19 — audit against what is really deployed, hardening, P3 finished

**The 2026-12-14 table below was out of date the same night.** Commit 77a4783 (2026-12-14 23:31) switched
BOTH flags on in `deploy/helm/rockstar/values.yaml`, and the cluster runs them (read-only check, 2026-12-19):
the `order-engine` Deployment exists (image 9b357b7), the scanner has `RADAR_ORDER_ENGINE=0` and
`RADAR_REPLAY_RESTORE=1`, tick capture + snapshots + the OCI roll-up (PAR set) are on.

| Phase | Real state (2026-12-19) | What this change does | What is left |
|---|---|---|---|
| **P1** capture + store | Live; ~470-610 MB/day on the PVC (6.0 GB, 13% of 49 GB); gzipped to OCI every 30 min | roll-up made memory-bounded + one shipper; writer thread-safe | nothing |
| **P2** resume after restart | **ON in prod since 2026-12-14.** Resumes so far were all pre-open (12-17 08:45 "done in 0s", 12-18 09:13 "done in 2s", 85,926 ticks). No mid-session resume has happened yet | time + memory budget, clean SMC rollback, hook muting, snapshot robustness | the deliberate live kill (docs/P2_RESTART_RUNBOOK.md) after this is deployed |
| **P3** observability | was: auto_verdicts + a pipeline-health line on the radar + a small "Today's decisions" box in Replay | **per-stock drill-down page** (`/stock`) + **pipeline health alerts** to Telegram | nothing in code |
| **P4** separate order engine | **ON in prod since 2026-12-14** (pod up 22 h, holds the lease) | lease fencing fixes (below) + handover tests | see "P4 follow-up" |
| **P5** CronJobs / scan Jobs | Parked; the chart still refuses `cronJobs.enabled: true` | none | stays parked (reason below) |

### Bugs found and fixed
P1 - `radar/tickstore.py`
- `TickLog.roll_up` read the whole day into memory and gzipped it there (`gzip.compress(p.read_bytes())`):
  ~500 MB raw + the result, every 30 min, in **each** scanner process that shares the file (u1 and u3 both
  archived 12-18: 29 and 14 times) - inside one 1536 Mi pod. Now: compressed in 1 MB pieces to a temp file,
  streamed to OCI (`ParObjectStore.put_file`), and a non-blocking `flock` lets only one process ship a day.
- `TickLog.flush()` (called by `roll_up` from the roll-up thread) drained the queue and wrote to the same
  file handle as the writer thread with no lock - spliced/out-of-order lines possible. Now one lock, and
  whole-line batches go out in one `os.write` on an `O_APPEND` fd (the file is shared by every scanner
  process; a buffered text handle flushes at arbitrary byte counts). `stats()` added for health checks.
- `read_ticks(store=...)` decompressed a whole archived day into memory and split it into a list of lines
  (>1 GB). Now streamed line by line.

P2 - `radar/resume.py`, `radar/service.py` (`_resume_or_fall_back`), `radar/snapshot.py`
- **A failed resume left the SMC engine half-replayed.** The fallback reset only the ORB engine; SMC kept the
  replay's live bars / order blocks / structure trackers, and the old restore then merged today's bars on
  top. Now the SMC per-symbol state is deep-copied before the replay and put back on any failure
  (`smc_save` / `smc_restore`; generic, so new LuxAlgo/structure fields come back too).
- **No time or memory bound.** A resume that ran long kept the scanner offline; one that grew too much
  could OOM the shared pod. Now `make_guard`: abort after `RADAR_RESUME_MAX_SECONDS` (default 360) or
  `RADAR_RESUME_MAX_RSS_GROWTH_MB` (default 450, read from /proc) -> `ResumeBudgetExceeded` -> the same
  clean fallback, marker `failed ... ResumeBudgetExceeded` (never retried that day).
- Only `engine.on_signal` was silenced during the replay. Any other hook an engine grows (`on_*` callables
  on either engine) would fire for re-lived events. Now every `on_*` hook on both engines is muted and put
  back (`_mute_hooks`).
- `serialize_state` read SymbolState fields directly; a renamed/removed field made every snapshot raise,
  silently (the tap swallows it) - a day with no gate data. Now getattr with defaults; snapshot taken under
  `engine.lock` (consistent picture while the feed thread mutates). Extra context fields (reason, rvol,
  held/invalidation/gap bar counts) are stored but NOT diffed (`DIFF_FIELDS` unchanged).

P4 - `server/order_engine.py` (split brain)
- **Lease released while a pass could still be running.** On shutdown the engine waited 45 s for the pass,
  then released the lease even if the worker thread was still placing orders -> the next pod could act at
  the same time. Now the lease is released (and the DB session closed) only if the pass really finished;
  otherwise it simply expires (TTL 45 s).
- **No fencing after losing the lease.** Leadership was checked only at the start of a pass; a pass that
  lost the lease (heartbeat failed) carried on with every user, new entries and square-off. Now
  `_LEASE_LOST` is set by the heartbeat; `tick()` stops at the next user boundary and skips new entries and
  square-off (`_pass_must_stop`). A heartbeat exception counts as lost (fail safe). The holder learns within
  one heartbeat (10 s), long before another engine may take over (TTL 45 s + grace 5 s).
- **Clock skew.** An expired lease was taken the instant the taker's clock passed the expiry the holder's
  clock wrote. Now it must be expired by `_LEASE_TAKEOVER_GRACE_SECONDS` (5 s).
- **Order WebSockets kept on a lost lease** (they can cancel an OCO sibling, and FYERS allows one socket per
  app). Now closed when the lease is lost; the new holder opens its own.

### Review round (2026-12-19, independent review) - all fixed, each with a failing test first
- **P4 fence covered every acting step:** `tick()` now checks `_pass_must_stop()` before the entries, the semi-ticket
  expiry, the loss guard (and inside its per-user loop, so `_flatten_user_auto` never runs after the lease is lost),
  the book-only pass (and inside its per-user loop: no `_sync_live` adoption / legs / square-off) and square-off.
  Tests run those steps for real (only the innermost broker leaves are stubbed).
- **P4 lease deadline:** `_pass_must_stop()` is also true once the last SUCCESSFUL renewal is older than
  TTL - 15 s (`_LEASE_SAFETY_SECONDS`; timings rebalanced in round 2, below), so a hung heartbeat cannot let a pass act until another engine takes
  over. Every lease attempt is bounded: `asyncio.wait_for` (10 s) around it, python-oracledb `call_timeout`
  5 s per round trip on the lease statements (`_call_timeout`, restored after). All Oracle connections now get
  `tcp_connect_timeout=10 s`, `expire_time=1 min` (keepalive) and `call_timeout=120 s` per round trip
  (`server/db.py`; env `DB_TCP_CONNECT_TIMEOUT_S`, `DB_EXPIRE_TIME_MIN`, `DB_CALL_TIMEOUT_MS`; a round trip, not
  a whole query - legitimate long queries are far below it).
- **P4 sockets:** a lease attempt is now 'held' / 'lost' (another holder) / 'error'. A single error while the
  lease is still valid by the deadline changes nothing (no socket flapping); 'lost', or errors past the deadline,
  stop the engine and close its order sockets; regaining the lease reopens them on the very next pass (not up to
  60 s later). An order-socket event already in flight no longer cancels an OCO sibling once the lease is lost.
- **P2:** the `started` marker is written BEFORE the SMC copy (an OOM during the copy is not repeated on every
  restart); the guard also stops the replay when the POD's cgroup working set (memory.current - inactive_file,
  v1 fallback) is above 85% of its limit (`RADAR_RESUME_MAX_POD_MEMORY_FRACTION`); hooks are muted inside the
  try (restored whatever fails); bad bytes in the candle / signals journals spoil one row, not the boot
  (`errors='replace'` in `read_journal_candles` and `restore_today_from_local_logs`).
- **P1:** roll-up temp files left by a killed roll-up (`*.<pid>.gz.tmp`, older than 1 h) are removed at roll-up.
- **Script:** `kill` matches `RADAR_SCANNER_ID=<sid>` in the process environment (a stale pid can no longer hit
  another owner's scanner); `offline` refuses on weekdays 08:45-15:45 IST.
- **P3:** `day` must be a real YYYY-MM-DD (400 otherwise) on the drill-down and `/internal/state-trail`; a
  "Recovered" goes out even past the daily cap, but only to those told the problem started (so it can never
  outnumber alerts); the support bot has its own cap; each scanner read in the alert check has a 4 s limit on a
  daemon thread (a hung scanner is "unknown", not an alarm) and the check runs as a background task, never
  holding up the scheduler loop.
- **Deploy safety:** `.github/workflows/deploy-oke.yml` reads the running scanner / order-engine tags with
  `running_tag`: empty only on a real `(NotFound)`; any other kubectl failure fails the deploy (it used to be
  read as "first install" and roll both onto new code). The order-engine Deployment is now gated like the
  scanner (`helm.sh/resource-policy: keep`, rendered only with `deploy_scanner=true`, on first install or until
  the live object carries the annotation), carries `rockstar/pod-template-sha256`, and a routine render that
  would change the running pod template FAILS. Switching it off with `deploy_scanner=true` now scales it to 0
  (keep prevents deletion). Verified: the rendered pod template is byte-identical to the current chart's, so
  the first deploy with this change does not restart the engine; `running_tag` exercised read-only against the
  cluster (found / NotFound / unreachable).

### Review round 2 (2026-12-19) - the three remaining low items, each with a failing test first
- **Lease round-trip limit could leak to another thread:** the 5 s `call_timeout` was set on the Session's connection
  and restored only after `commit()` had already returned that connection to the pool. The lease statements now run
  on their OWN Core connection (`db.get_bind().connect()`), the limit is set and restored while it is held, and the
  Oracle pool also resets `call_timeout` to the normal 120 s on every checkout (`server/db.py _oracle_on_checkout`).
- **Slow-but-working database:** rebalanced so the only engine does not fence itself (skipping stops and the 15:00
  square-off) when ADB is slow: lease `call_timeout` 15 s per round trip, one attempt capped at 20 s, TTL 60 s,
  safety margin 15 s (deadline 45 s after the last good renewal), takeover grace 5 s (another engine can act only
  at 65 s). When the ACTIVE engine stops acting (lease lost or deadline passed) it logs and sends ONE loud alert to
  the support bot and every live user's own bot (`_alert_standby`, at most one per 10 minutes, never blocks).
- **Chart after switch-off:** the "engine is running but the flag is off" guard now applies only while the live
  Deployment has replicas > 0, so after a switch-off (scaled to 0, kept) routine deploys pass. The unreachable
  template-change `fail` is gone; instead `templates/NOTES.txt` prints a WARNING when a routine deploy left a
  keep-annotated engine whose pod template differs from the chart, and the deploy workflow turns it into a
  `::warning::` annotation (`helm upgrade ... | tee`, with `set -o pipefail` so a failed upgrade still fails).
  Verified with a mocked live Deployment (`lookup` replaced by a values fake, `helm install --dry-run=client`):
  first install renders; a live object without keep renders (one-time migration, pod template byte-identical);
  keep + same template: skipped; keep + different template: skipped + WARNING; deploy_scanner: renders; flag off
  while running: refused on a routine run; flag off + deploy_scanner: replicas 0; flag off after that: passes.

### service.py hunks (final list, for the merge)
1. `restore_today_from_local_logs`: `errors='replace'` on the two `open` calls.
2. `_resume_or_fall_back`: the `from .resume import` line; `smc_saved = None` before the try; inside the try,
   `guard = make_guard(...)` (three env knobs), then marker `started`, then `smc_saved = smc_save(...)`;
   `guard=guard` on the `resume_session` call; the `smc_restore` try-block in the except branch.

### What was built
- **P3 per-stock drill-down:** `GET /api/stock-drilldown/{symbol}?day=` (server/routers/pipeline.py) - the
  ORB radar row + its decision record (every gate vs its threshold), the ORB event trail, the SMC opportunity
  and score row, the auto-trader's verdicts, the orders, and the engine-state trail from that day's
  snapshots (`radar.snapshot.state_trail`, served by the scanner pod at `/internal/state-trail`), merged
  into one timeline, plus plain "why no trade" sentences. Earlier days work from snapshots/verdicts/orders.
  Web page `web/src/StockDay.jsx` at `/stock` (nav tab "Stock day"); the Replay window links to it.
  Screenshot-verified desktop + 390 px, no horizontal overflow.
- **P3 pipeline health alerts:** `server/pipeline_alerts.py`, run by the scanner pod's scheduler every 60 s
  on trading days 09:16-15:25: scanner down, feed stale, not ticking, opening ranges missing, halted
  (login / API limit / permission), scanner heartbeat (alive stamp) stale, no order-engine lease, tick log
  not growing, snapshots stopped. Confirmed over two checks >= 60 s apart, one reminder an hour, one
  "Recovered", max 20 messages per recipient per day, state on disk (no re-send after a restart). A user's
  findings go to that user's own alert bot; platform findings to the support bot (if configured) and every
  user trading today. `RADAR_PIPELINE_ALERTS=0` turns it off.
- **P2 runbook + helper:** docs/P2_RESTART_RUNBOOK.md, scripts/p2_restart_rehearsal.sh (`check`,
  `offline`, `kill` - one scanner process, never pid 1, `block` - no resume for that scanner today without
  any restart).
- Tests: tests/test_v2_resume_hardening.py, tests/test_engine_lease.py (handover, skew grace, release,
  race, lost-lease fencing, shutdown with a pass still running), tests/test_pipeline_alerts.py,
  tests/test_stock_drilldown.py.

### Assumptions the resume makes about the engines (check when tonight's engine/SMC/RVOL work merges)
- RadarEngine: `session, bar_minutes, or_minutes, states, lock, events, baselines, feed_health, halted,
  reset(), update_tick(t, received_at=), ingest_live_bar(sym, c, observed_at=), ingest_closed_bar(sym, c,
  observed_at=), is_provisional(sym, ts)`; any `on_*` attribute is treated as a hook.
- SymbolState: `completed, provisional_ts, gap_ts, opening, state, last_signal_time, state_changed_at,
  confirmed_at` (the last four read defensively). New fields such as `held_ts` / `invalidation_ts` need
  nothing - the replay drives the engine's own code. **A new terminal ORB state must be added to
  `radar/resume._SETUP_OVER`** (otherwise its gap bars are reconciled: extra fetches, never wrong).
- SMCEngine: `states` (dict, replaced wholesale on rollback - nothing may hold references to the per-symbol
  objects across a boot), `lock`, `process_candle`, `process_tick`, `load_historical_candles`.
- LiveCandleBuilder: `on_bar`, `add_tick`, `flush_completed(now, grace_seconds=)`. **If the merged
  service wires extra callbacks on the live builder (e.g. a feed-gap callback for RVOL catch-up), wire the
  same on the replay builder** in `_resume_or_fall_back` (the `LiveCandleBuilder(bar_minutes=...)` argument
  of `resume_session`) - otherwise the replay will not reproduce what that callback does live.
- service.py hunks in this change (for the merge): the import line of `_resume_or_fall_back`; three lines
  after `baselines, health = ...` (`smc_saved`, `guard`); `guard=guard` on the `resume_session` call; the
  `smc_restore` try-block after `engine.feed_health = health` in the except branch. Nothing else.

### P4 follow-up
Done in the review round: the order-engine Deployment is gated like the scanner (see above). The switch-off
procedure in the template header is updated (scale to 0, optional manual delete of the empty Deployment).

### P5 - still parked
Nothing found that changes the 2026-12-14 reasoning: P2 already makes a restart non-destructive, the per-owner
Jobs would need the RWO volume (tick log, journals, snapshots, alive stamps, markers) shared across pods, and
two scanner processes fit one pod. Revisit only if the number of broker accounts outgrows one pod.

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
