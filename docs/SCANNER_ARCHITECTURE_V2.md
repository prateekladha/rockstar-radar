# Scanner Architecture v2 — Tick-Sourced, Replayable, Kubernetes-Native

Status: **DRAFT for review** · 2026-12-01 · co-designed · supersedes the subprocess-RAM-state model

---

## 1. Why (what's blocking us)
Each broker-owner's scan runs as an OS **subprocess** inside the scanner pod, holding all engine state
(OR levels, state machine, RVOL baselines, confirmed/retest levels, SMC structures) **in RAM**, and
rebuilds that state at startup by **re-fetching history from FYERS**. Observed consequences in prod:

1. **A deploy mid-session wipes state** → re-warm from zero → signals damaged for the rest of the day.
   So we *cannot iterate strategy during a live session* — the exact thing we need to do now.
2. **Warm-up is slow and fragile** — FYERS Standard = **50 history req/min**; selection alone fetches
   ~420 stocks × 30-day daily histories ("several minutes") and **hit the rate limit (-360)** in the log.
3. **Lossy restarts** are the root of the RVOL-restart damage we keep patching.
4. **Single scanner pod = SPOF**; the order engine is coupled to it; subprocess + pid-file + `/proc`
   scanning + localhost-HTTP + ephemeral-port glue reinvents Kubernetes and caps scaling to one node.

Auto-execution is **paper** today → no capital risk *in the system*; the live paper engine is itself the
test lane. We build aggressively and cut over in the live system.

---

## 2. Principle — invert what's authoritative
The **raw WebSocket tick stream is the source of truth.** Capture every tick verbatim to an append-only
log; **derive everything else** (bars, OR, RVOL, SMC order-blocks/FVG/zones, volume profile, pivots,
engine memory) from it. State is never precious — a restart **replays the log to now and resumes**.

Each tick already carries its exchange time (`fyers.py:321`: `exch_feed_time`/`last_traded_time`), so
derivation is **tick-time driven, never wall-clock** → deterministic and replayable. The engine already
supports injected-time replay (`engine.py:116` sim-mode uses `when`, not `now_ist()`). Wall-clock is used
**only** for "is the feed live right now?" liveness — never to derive data.

---

## 3. Target architecture (Kubernetes-native)
```
 web (Deployment) ──/api proxy──▶ scanner-service (Deployment)
                                    ├── reconciles ─▶ per-owner scan JOBS ──▶ ticks→OCI, derived→Oracle
                                    └── serves /internal ◀── reads ── STORE (Oracle + OCI)
 order-engine (Deployment, continuous) ── reads STORE · writes Orders→Oracle
 CronJobs: login-reminder · start-jobs · daily-P&L · EOD-cleanup · alert-sweep · journal-sweep
```

| Component | Kind | Responsibility |
|---|---|---|
| **per-owner scan job** | **K8s Job** (one per connected owner) | Open that owner's FYERS WS, capture ticks to a local `emptyDir`, continuously ship to OCI, derive bars/signals/state → write to Oracle. **Write-only producer.** Auto-terminates at session end (process exits). A crash → k8s restarts it → it **replays from the store to now** and resumes. |
| **scanner-service** | **Deployment** (always-on, thin) | (a) **Reconcile** "one scan Job per connected owner" — create on login, restart on daily token refresh, never double-run (the k8s-native evolution of `_supervise_scanners`). (b) **Serve `/internal/*`** by reading the store, with a small in-memory read-cache per owner (rebuildable from the store, not authoritative) for low-latency polls. |
| **web** | **Deployment** | Serves the UI/API; **proxies `/api/*` → scanner-service `/internal/*`** exactly as today. Never touches the DB directly — the API boundary stays. |
| **order-engine** | **Deployment** (continuous) | The trading loop (auto-trade, stop/target, square-off). Continuous (CronJob's 1-min floor is too coarse for stops). Reads signals/state from the store; writes Orders to Oracle. Independently deployable — a scanner roll no longer restarts trading. |
| **scheduled tasks** | **CronJobs** | login reminder, start-jobs (create per-owner Jobs at session open), daily P&L, EOD cleanup, alert sweep, journal sweep. k8s handles crashed-Job restarts, so the old in-process supervisor mostly disappears. |

The monolithic scanner pod **dissolves** into the above; what remains of it is the thin
scanner-service Deployment (reconcile + read-API).

---

## 4. The store (located)
| Data | Where | Why |
|---|---|---|
| **Raw tick logs** (full fidelity, append-only, bulk) | **OCI object storage** | cheap, durable, append-natural; job buffers today's ticks in `emptyDir` and continuously ships to OCI (**no per-job PVC**) |
| **Derived + queryable** — daily OHLCV (all Nifty-500), RVOL baselines, derived bars, per-symbol current state/signals | **Oracle ADB** | transactional, queryable, already in place |
| **Orders / trades** | **Oracle** (unchanged) | already durable |

**Retention N** (sized from the code): RVOL `rvol_length=10` (up to 20 sessions), SMC ≥101 five-min
candles (~2 sessions), selection `liquidity_lookback_days=30` (daily). → keep **~20 sessions intraday +
30 sessions daily**, with **full tick logs retained** for the window (max fidelity, user's call).

**FYERS REST = write-through cache fallback**, touched ONLY on a cache miss → fetch once → write to store
→ reused forever (disconnect gaps · cold-start bootstrap · a brand-new symbol · a missing day). After a
one-time bootstrap, **session start makes zero FYERS history calls** — the daily rate-limit pain is gone.

---

## 5. Data-integrity rules (first-class)
1. **Completeness / disconnect gaps.** The tick log captures what we *received*; a socket drop (network,
   FYERS restart, token expiry, pre-startup) = a true hole. A reconciler continuously checks expected
   coverage (session-open→now, per symbol) and **backfills from FYERS REST**, writing to the store. A
   **completeness gate** runs before trusting replay: an un-fillable gap (FYERS down) is surfaced loudly,
   never replayed silently.
2. **Immutability + settle window.** Prior-session data is **immutable** — stored once, **trusted
   forever, never re-fetched** (the self-sufficiency win). The just-closed current bar is
   **provisional-until-settled** for a brief window (a late trade / revised tick can still land); the REST
   reconcile finalizes it. Raw ticks are append-only — never rewritten; only the *derived current bar*
   settles.
3. **Corporate actions.** A split/bonus/consolidation re-scales a symbol's price & volume, making its
   cached history inconsistent with live (e.g. ₹2,000 pre-split vs ₹400 live). On a detected action for a
   symbol, **invalidate that symbol's cached history and refetch split-adjusted data** (others untouched).
   Source: **FYERS adjusted history + a flagged-for-review overnight-gap heuristic.** Rare, isolated.
4. **Idempotent / out-of-order writes.** Derived bars keyed by `(symbol, interval, bar_ts)`; a correction
   upserts, replay reads in timestamp order — no double-count.

---

## 6. Replay & verification
- **Replay-to-now on boot:** read the tick log (+ cached history) → derive state to the latest tick →
  resume. ~1–3s (CPU only, no FYERS). Mid-session deploys become non-destructive; a crashed Job resumes.
- **Fidelity gate before cutover:** replay a *completed* session's stored ticks and **diff the derived
  signals against that day's live `SignalLog`.** Flip replay to primary only when the diff is clean; the
  diff pinpoints any divergent bar/field. Replay is never trusted blind.

---

## 7. Phases (parallel to prod; each shippable)
- **P1 — Capture + store.** Append-only tick log (`emptyDir` → OCI object storage) + write-through FYERS
  fallback + disconnect-gap reconciler + completeness gate. No behavior change to the live engine yet.
- **P2 — Replay-to-now on boot** from the store → **mid-session deploys non-destructive** (keystone).
  Gate the cutover on the fidelity diff.
- **P3 — Live observability.** A **structured decision record** — *why* each symbol is in its state and
  *why* a signal/trade did or didn't fire (the reason + the failing condition + the numbers) — emitted
  across the ORB state machine, the SMC scorer and the order-engine gates (extends the existing
  `reason`/`timeline`). A **per-symbol drill-down UI** (extends the SMC-debug view #95 + Journal timeline
  to ORB + trade gates) and **replay-based inspection** ("replay symbol X on day D → full trail"). Data
  comes largely free from P1/P2; the work is instrumentation + UI. **← prerequisite for the strategy
  fixes** (issue #1 is an observability problem first).
- **→ the 7 strategy fixes** (ORB transitions, scoring, entry/target/SL, SMC).
- **P4 — Decouple execution** into the order-engine Deployment (independent of scanner rolls).
- **P5 — Kubernetes-native decomposition.** Subprocesses → per-owner **Jobs**; in-process scheduler →
  **CronJobs**; scanner pod → thin **scanner-service** Deployment (reconcile + `/internal` read-API).
  Only works cleanly *because of* P1/P2 (jobs replay from the store; readers read the store).
- **Deferred — shadow lane** (was P3): real-money only; the paper system is already a safe test lane.

Order: **P1 → P2 → P3 → strategy fixes**; **P4 → P5** (scale-out/decomposition) after or in parallel.

## 8. Cross-cutting concerns (also required — surfaced on review)
- **Futures instruments.** The trader's edge is **futures** ("future-timed trades are the only way to get
  best profit"); today's feed/store is equity (`NSE:*-EQ`). Decide whether to capture the matching
  futures series into the store — core to the strategy work, widens the instrument model. **OPEN.**
- **Scan all Nifty-500, not `today100`.** The only reason we scan ~100 is the rate-limited warm-up; the
  N-day store removes it, so the store makes scanning the **full 500** feasible — directly unblocks
  strategy issue #1 (correct state transitions across all 500).
- **Multi-resolution derivation.** Derive 1m + 5m + daily consistently from the one tick stream (RVOL
  slots, SMC's 101-candle minimum, pivots, volume profile each need a specific resolution).
- **Non-blocking capture / backpressure.** The tick tap must **never stall the live engine** if OCI/Oracle
  is slow: async write, bounded `emptyDir` buffer, degrade-to-backfill rather than block. Hard P1 rule.
- **Pipeline health observability (infra — distinct from P3).** Metrics + alerts for job up/down, WS
  connected, store completeness/lag, reconciler backfills, OCI sync status. P3 is *strategy* visibility;
  this is *pipeline* health — both are needed.
- **Trading-calendar guard.** CronJobs fire regardless of NSE holidays/special sessions — start-jobs /
  P&L / cleanup must consult the trading calendar (reuse the existing holiday logic in `radar/utils`).
- **Safe cutover + rollback.** Flip to replay-as-primary behind a **flag**, with a **dual-run compare**
  window (replay beside live, diff) and instant rollback to the current warm-up path.
- **Recorded-session regression tests.** Replay turns real captured sessions into **deterministic CI
  fixtures** — a big testing win for a system we iterate fast. Build a couple of golden-session tests.
- **Store lifecycle & schema.** Retention/lifecycle (hot N-day vs. cold OCI archive) and derived-table
  schema versioning via the existing additive-migration path.

---

## 9. Decisions
**Locked:** full tick history (max fidelity) · tick log = **newline-JSON** first (debuggable), compact
binary later if size demands · **emptyDir hot-buffer → periodic roll-up to OCI** (no per-job PVC) ·
corporate-action source = **FYERS adjusted + gap heuristic** · web keeps calling scanner-service
`/internal` (no direct DB access) · scanner-service = **Deployment** (not CronJob).

**Open:** OCI roll-up cadence (stream vs end-of-day) · per-owner Job RBAC/ServiceAccount scope · whether
the scanner-service read-cache tails Oracle or a lighter hot channel for sub-second live state.
