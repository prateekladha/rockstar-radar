# ORB Stop/Target Redesign — Scope

Last updated: **2026-12-08**
Status: **SCOPE / design — no code yet. Trading-logic change: phased, backtest-gated, user sign-off per phase.**

## 1. Problem (what's actually wrong)

ORB **entry** is correct and needs no change: on `RETEST_READY` it enters immediately
(`server/order_engine.py:733`) using the **ORB engine's own ticket** (`r['entry/stop/target']` from
radar_state) — **not** SMC (that was a misread; SMC has a separate path `_auto_trade_smc`).

ORB **stop/target** are the weak part (`radar/engine.py::_stop_target_rr`):
- **Stop** = structural (OR boundary / signal wick) **widened to an ATR floor** (`orb_stop_mode='atr_floor'`,
  `intraday_atr_stop_mult=0.5`). Backtest finding on record: **"ATR-floor HURTS ORB"** — the floor dilutes
  the structural edge (over-wide risk → worse R:R → setups hidden / over-wide stops → smaller edge).
- **Target** = nearest **prior-session S/R only** (`st.info.resistance/support`). Ignores the richer levels
  the trader actually uses (Fib pivots, Volume-Profile nodes, VWAP/EMAs, order blocks, EQH/EQL).

## UPDATE 2026-12-08 — most of this is ALREADY BUILT AND LIVE

Deeper read of `radar/engine.py:668–693` + config: **`use_level_engine=true`** and the ORB retest already
routes through **`_level_plan` → `level_engine.build_trade_plan`** (the full pool: Fib pivots, Volume
Profile, EMAs, EQH/EQL, OR, prior-session S/R, SMC order-blocks/FVGs). When a confluence plan exists it
**overrides** entry/stop/target (authoritative); it falls back to the old `_breakout_levels` formula only
when none is found. So **P0 + P2 are effectively done and live.** Revised remaining work:
- **P1 (stop):** `_breakout_levels` + the fallback still default `orb_stop_mode='atr_floor'`; test flipping
  to `'structure'` (ATR-floor-hurts-ORB finding). ← backtesting now.
- **VERIFY fire-rate:** how often does `_level_plan` actually return a plan for ORB vs fall back to the old
  formula? If it mostly falls back, the "full-indicator" targets are mostly theoretical in practice.
- **P3:** runner + RVOL-scaled target — confirm present, else add.
- The RR gate at `:682` rejects retests below `min_net_reward_risk` (→ RISK_FAIL, no entry). That + capital
  starvation (§6) is why ready-looking ORB setups don't all fire.

## 2. Key finding — the engine we need already exists

`radar/levels.py` already implements a full indicator **Level Engine**, currently **not wired into ORB**:
- `fib_pivots(prev H/L/C)` — classic pivot + R1/R2/R3 + S1/S2/S3
- `volume_profile(candles)` — POC + value-area edges
- `emas`, `eqh_eql`, `opening_range`, `mtf_levels`, `levels_from_order_blocks`, `levels_from_fvgs`
- `collect_levels(...)` — aggregates all of the above into one `list[Level]`
- `build_zones` → `price_trade` → `build_trade_plan(...)` — clusters levels into zones and prices a full
  entry/stop/target/RR plan (already behind an `enabled(config)` gate — the "Level Engine").

So the redesign is mostly **routing ORB's stop/target through `collect_levels`/`price_trade`**, plus flipping
the stop mode — **not building indicators from scratch.** This is a wiring + config + backtest job.

## 3. Proposed design

- **Entry — UNCHANGED.** Immediate on `RETEST_READY`. (Capital starvation, not entry logic, is why ready
  setups currently miss — see §6; the capital split is the separate fix for that.)
- **Stop:** structural (OR/wick) **without** the ATR floor (`orb_stop_mode='structure'`, already coded),
  optionally **snapped to the nearest Level-Engine level** just beyond the structure (VP node / Fib / EQL).
  Keep the existing **min-stop %/ATR floor** (`orb_min_stop_pct=0.4`) as the anti-hair-trigger guard — that
  guard is not the same as the full ATR *widening* floor that hurt ORB.
- **Target:** nearest **in-direction Level-Engine level** (Fib pivot / VP POC/VA / prev-session / EQH-EQL /
  order block) that clears `min_net_reward_risk` — via `collect_levels` fed with OR, prev_day, intraday
  candles, (optionally) order blocks. Optional **runner** to the *next* level instead of a fixed first target.
- **Optional RVOL scaling:** scale the chosen target distance by RVOL (high RVOL = trend = reach further).
- Everything **config-gated**, defaulting to current behavior until a phase's backtest clears it.

## 4. Phased plan (each phase: build → backtest → sign-off → enable; default OFF until then)

| Phase | Change | Backtest comparison |
|---|---|---|
| **P0** | Feed ORB a Level-Engine level pool: in `_stop_target_rr`, build `collect_levels(candles, prev_day, or_high, or_low, order_blocks=…)` behind flag `orb_levels_target` (default OFF). Old prior-session S/R stays as fallback. | Wiring only — no behavior change when flag OFF. |
| **P1** | **Stop:** default `orb_stop_mode='structure'` (drop ATR widening); keep min-stop guard. | structure vs atr_floor — the finding predicts structure wins. |
| **P2** | **Target:** nearest Level-Engine level ≥ min-RR (replaces prior-session-only). | levels-target vs prev-session-target. |
| **P3** | **Runner** and/or **RVOL-scaled** target. | runner vs fixed; rvol-scaled vs flat. |

## 5. Backtest gates

- Harness: the **tick-replay + cost-aware** pipeline built 2026-12-08 (`tools/backtest_replay.py` +
  the realistic-execution cost model: FYERS intraday charges + limit-fill slippage + leverage-capped sizing).
- Data: multi-day — the OCI durable tick archive (live since 2026-12-08) is now accumulating clean days;
  until it has a multi-week window, runs are **directional only** (current clean sample = 3 days).
- Metric: **net-of-cost avg R**, win %, total net — per strategy. Ship a phase only if it beats current
  **net of costs** and the user signs off.
- **Harness gap to close first:** the replay captures ORB entries off `st.entry/stop/target`; to test new
  stop/target it must recompute them from the Level Engine at entry. Small change to the replay capture hook.

## 6. Dependencies & open decisions (need user input)

- **Decisions:** (a) which level producers to prioritize for ORB targets (Fib vs VP vs order-blocks)?
  (b) drop the ATR floor outright, or keep it opt-in? (c) fixed target vs runner? (d) RVOL scaling yes/no?
- **Dependency:** the live ORB path must feed the Level Engine `prev_day` + OR + intraday candles (the engine
  already tracks these). Perf is fine — `collect_levels` runs only on `RETEST_READY` symbols, not every tick.
- **Related, separate:** ready ORB setups are currently **not firing due to capital starvation** (SMC committed
  ~₹124k of ~₹196k margin; `capital_split_enabled=False`). That's the **capital split**, not this redesign —
  but it must be resolved too, or better ORB stops/targets still won't get funded. See the split work + the
  cost-aware backtest showing SMC is the weaker net book.

## 7. Risk discipline

No phase ships to prod without: a net-of-cost backtest win vs current, user sign-off, and an off-market
scanner roll. Entry timing is unchanged, so this cannot make ORB enter *more* — only price its stop/target
better. All flags default OFF (current behavior) until their phase clears.
