# Strategy Solution — the 7 Issues

**Last updated: 2026-12-07**
Companion to `docs/SCANNER_ARCHITECTURE_V2.md` (the infra/backbone) and `docs/V2_BUILD_STATUS.md`.
This doc is the **strategy-logic** half: how each of the 7 issues is solved.

> **Update 2026-12-07** — the ground has shifted since this was written; read the per-issue states
> below against these facts:
> - **The Level Engine (the shared foundation, §0) is BUILT and default-ON in prod** (`use_level_engine`,
>   confluence pricing + the faithful LuxAlgo SMC port). So the §2/§3/§4/§6/§7 items are no longer
>   blocked on "the Level Engine doesn't exist" — they're now *weight-derivation + validation* work.
> - **Backtest↔live SMC fidelity is SOLVED.** The OHLC harness under-generated SMC ~10× (close-only
>   sampling missed intrabar OB-taps); the fix is the **tick-replay backtest** (`tools/backtest_replay.py`
>   on `radar.replay.replay_stream`, now SMC-tick-faithful) which reproduces realistic density. Combined
>   capital is modeled by `tools/backtest_combined.py`'s `allocate`/`allocate_split_da`.
> - **Durable, off-node tick data is wired** (OCI PAR archive; `read_ticks(store=)`), so the weight
>   derivation can finally run on clean MULTI-DAY data instead of a truncating `kubectl exec`.
> - **Capital allocation (§4, the ORB-vs-SMC budget half) is built** — a demand-aware per-strategy
>   split (`capital_split_enabled`, default OFF). The §4 *correlation / combined-risk* rules remain open.
>
> So the honest remaining strategy work is: **derive the confluence weights [#2,#3,#6,#7] from the
> now-faithful multi-day tick-replay, specify the §4 cross-strategy risk rules, and validate — all
> gated by a backtest + sign-off.** The pipeline to do it now exists; the analysis + decisions don't.

> Honest status legend — only three states, no inflation:
> - ✅ **SHIPPED** — code merged on prod. (This is almost nothing — see below.)
> - 💬 **DECIDED-ONLY** — we agreed the approach in conversation. **Nothing is built.** No code, no buildable design, nothing beyond the words in this doc. Every "solution" below is this unless marked ✅.
> - ❓ **OPEN** — not even decided; needs a deep-dive or a decision.
>
> **Reality check:** the *only* things that exist as code are the two ✅ items (PR #94 + the health-marker fix). Everything else is a decision waiting to be built and then validated against captured data. Do not read this doc as "mostly done."

---

## 0. The shared foundation — the Level Engine

**Five of the seven issues (#2, #3, #4, #6, #7) are the same problem wearing different hats: "turn many indicators into entry/stop/target/qty/score."** We solve it once, with a **confluence-based Level Engine**, and reuse it for both ORB and SMC.

**Indicator pool (per stock, per bar):**
Fib pivots (PP, R1–R3, S1–S3) · SMC order blocks · FVG · EQH/EQL · VAH/VAL/POC (session + Fixed-Range VP) · OR high/low · MTF prev day/week/month high-low · **EMA 5 · EMA 20**.

**Method (5 steps):**
1. **Collect** every level, tagged `(price, support/resistance, type, weight)`.
2. **Cluster** levels within an **ATR-scaled band** into *confluence zones*; `zone strength = Σ weights`.
3. **Price the trade off the zones:** **Entry** = limit at the reaction zone · **Stop** = just beyond the nearest **invalidating** zone behind entry (ATR-buffered) · **Target** = next strong **opposing** zone ahead.
4. **Score** the trade: `entry-zone strength + target-zone strength + real R:R + volume conviction + trend (VWAP/EMA)`.
5. **Size:** `qty = (capital × risk%) / (entry − stop)`, scaled by confidence; **averaging** only to the *next pre-planned confluence* within one risk cap.

**Weights:** the user has **no subjective weights** — he reads confluence on the chart. So weights are **not elicited; they are derived from the backtest** (which indicators' levels actually held vs. failed on captured data). Start equal (confluence *count*), let data assign weights. Weights are *dynamic* = `base × context modifiers` (freshness/unmitigated OB, recency, volume-at-level, structure agreement, EMA slope).

**EMA 5/20 dual role:** (a) dynamic levels in the pool (slope-weighted: flat = real level, steep = momentum guide); (b) direction/momentum term in the score (EMA5 vs EMA20 + price vs EMAs). User doesn't trade EMAs himself — backtest validates their edge, but they are **in** the set.

**BUILD STATUS (2026-12-02): the Level Engine is BUILT and WIRED, default ON.**
- `radar/levels.py` + `tests/test_levels.py` + `tests/test_level_wiring.py` — pure, deterministic, 23 tests; full suite 424 green.
- **Wired into ORB** (`engine._evaluate_retest` → `_level_plan`) and **SMC** (`derive_smc_trade_plan`). Full ORB pool now includes **Fib pivots** (prior-day OHLC added to `Instrument`) and the **SMC engine's order blocks/FVGs** (cross-fed via `engine.smc_provider`).
- **Behaviour (per user, 2026-12-02): BOTH ORB and SMC are AUTHORITATIVE** — when the flag is ON, a trade fires **only** where levels stack; **no confluence ⇒ no trade** (ORB retest → RISK_FAIL; SMC setup → surfaced but untradeable). When the flag is OFF, the original formula pricing runs (ORB retest ticket, SMC zone fade) unchanged.
- **Flag `use_level_engine` default ON**, exposed as a per-user toggle on the `/auto-trade` settings page (`EDITABLE_CONFIG` + `AutoTrade.jsx`). `level_engine_authoritative` was removed (the behaviour is built in).
- **Still untuned:** weights start EQUAL; real weights come from the backtest on captured ticks.

---

## 1. ORB state transitions work for all Nifty 500 — 💬 DECIDED-ONLY (+ 2 fixes ✅ SHIPPED)

**Problem:** very few / no `RETEST_READY`; unclear if the state machine is correct across the whole universe.

**Root causes found (this session):**
- Only **100** symbols scanned, not 500 — a FYERS rate-limit workaround, not a trading choice.
- Retest detection too strict: **0.16% tolerance**, keys off the **raw OR level only**, **5-min OR** is noisy → only **2 of 37** CONFIRMED reached RETEST_READY on a sample day.
- **Cumulative RVOL** is the wrong metric for a breakout bar; its thresholds (1.0/1.1/1.2) are near-no-ops.
- Stale **rate-limit health markers** could silently block a scanner (fixed — see below).
- **CONFIRMED carried no ticket**, so it never entered on the breakout (PR #94).

**Solution:**
- **Scan all Nifty 500** — v2 removes the 100-cap; delete `selection_score` ranking + per-industry cap; keep only the **liquidity floor** (price ≥ ₹200, median turnover ≥ ₹15cr, ATR 0.65–6%). "Which to trade" moves to the intraday Level-Engine score, not yesterday's turnover.
- **ORB = per-bar RVOL** (remove the single `rvol_mode` toggle; SMC stays cumulative).
- **Fix retest detection:** ATR-normalize the tolerance; allow retest to a **confluence level** (OR level *or* a nearby order block / pivot / VAL), not just the raw OR level; backtest **5 vs 15-min OR**.
- **Trade RETEST_READY-only** (remove the CONFIRMED/RETEST toggle) — *paired with the retest fix above*, else it starves to ~2 trades/day.
- **Validate the state machine** via the v2 replay + fidelity gate against captured ticks (deterministic replay-vs-live diff).

✅ **SHIPPED under this issue:** stale rate-limit health marker fix (`radar/health.py` session-open boundary); CONFIRMED-no-ticket fix + user-selectable trigger (**PR #94 — MERGED on prod**, commit `6cb25cc`).

**Everything else here is DECIDED-ONLY** (all-500 scan, per-bar RVOL, retest fix, RETEST_READY-only, fidelity validation) — not built. **Dependencies:** v2 all-500 enablement + captured data.

---

## 2. ORB ranking / scoring — 💬 DECIDED-ONLY

**Problem:** with limited capital, we must trade the *best* setups, not all of them.

**Solution:** the Level Engine's **composite trade score** (§0 step 4) = entry/target confluence strength + real R:R + per-bar RVOL conviction + trend (VWAP/EMA). **Rank all candidates, take the top N** that fit capital + risk limits.

**Dependencies:** Level Engine (not built); weights from backtest (no data yet). **Status: 💬 DECIDED-ONLY.**

---

## 3. Entry / target / SL (weighted multi-factor) + qty + averaging — 💬 DECIDED-ONLY (the core)

**Problem:** stops come from a crude code formula (OR level + buffer; target = prior-day high/low), so stocks hit naive stops; R:R is built on sand.

**Solution:** **this is the Level Engine (§0) in full.** Entry/stop/target anchored to real confluence zones; qty risk-based × confidence; averaging only to the next pre-planned confluence within one risk cap. Replaces every crude formula.

**Dependencies:** Level Engine build + backtest-derived weights + captured data (none exist yet). **Status: 💬 DECIDED-ONLY — highest-leverage build, not started.**

---

## 4. ORB vs SMC prioritization — 💬 DECIDED-ONLY (❓ cross-strategy risk rules open)

**Problem:** when both ORB and SMC produce a trade, which fires?

**Solution:** both engines emit trades scored on the **same composite scale** (§0 step 4), so they're **directly comparable**. Take the highest-scoring across both, subject to: capital, the per-trade risk cap, and a **correlation guard** (don't stack two highly-correlated names / same sector move).

**Dependencies:** Level Engine feeding *both* engines (not built). **The correlation / combined-risk-budget rules are not yet specified — see §"What's still left".** **Status: 💬 DECIDED-ONLY, ❓ risk rules open.**

---

## 5. Live CONFIRMED orders missing entry/target/SL — 🚫 N/A (dropped by decision 2026-12-01)

**Dropped.** We trade **RETEST_READY-only**, so CONFIRMED is never a trade trigger — the "CONFIRMED missing entry/target/SL" problem no longer exists. The `auto_trade_trigger` (CONFIRMED vs RETEST_READY) **setting is removed** too; nothing selects CONFIRMED anymore.

Nothing is lost: factor-based entry/stop/target for the RETEST_READY trade is handled by **#3 (Level Engine)**. The PR #94 code that attached a ticket at CONFIRMED is now dead weight behind the removed toggle — can be cleaned up when the toggle is removed (low priority, not a blocker).

**Status: 🚫 N/A — no longer required.**

---

## 6. SMC scoring recheck + all Nifty 500 — ❓ OPEN (least specified)

**Problem:** SMC score correctness + logic is unverified; confirm all 500 scanned.

**What we found:** `radar/smc_engine.py` computes swing structure (BOS/CHoCH), order blocks + mitigation, FVG, premium/discount/equilibrium zones, strong/weak highs, trend — **but is missing EQH/EQL, MTF prev-day/week/month levels, and internal-structure BOS/CHoCH.**

**Solution (direction set, detail open):**
- **Add the gaps:** EQH/EQL (liquidity targets), MTF levels (major reference), internal structure.
- **Re-derive the SMC score** using the same confluence approach as ORB (so #4's comparability holds). **But** `calculate_smc_score` has *not* been dissected line-by-line the way ORB was — that audit is still to do.
- **Scan all 500** (same v2 enablement as #1).
- **SMC = cumulative RVOL** (per the per-strategy split).

**Status: ❓ OPEN — needs the SMC score deep-dive (the ORB-style audit) before the solution is final.**

---

## 7. SMC entry / target / SL — 💬 DECIDED-ONLY

**Problem:** SMC needs the same factor-based entry/target/SL as ORB.

**Solution:** **SMC uses the same Level Engine (§0).** The level pool already contains the SMC levels plus pivots / VP / EMA, so SMC entry/stop/target/qty come from the identical confluence machinery — only the *trigger* (SMC setup vs ORB breakout-retest) and the *volume metric* (cumulative) differ.

**Status: 💬 DECIDED-ONLY — unified with ORB via the Level Engine (not built).**

---

## What's still left (the honest gaps)

**A. Nothing below ✅ is built, let alone validated.** Every DECIDED-ONLY item is still just words here — it has to be *built*, then validated against captured ticks: (a) derive the confluence weights [#2,#3,#4,#6,#7], (b) tune the retest fix [#1], (c) validate the state machine via the fidelity gate [#1], (d) backtest the limit-entry change. Tick capture is **armed**; first real data = next session.

**B. Issue #6 (SMC scoring) is the least-solved.** We've identified the *gaps* (EQH/EQL, MTF, internal structure) but have **not** audited `calculate_smc_score` the way we dissected ORB. That deep-dive is outstanding.

**C. Issue #4's cross-strategy risk rules are undefined** — the *comparison* (same score scale) is designed, but the correlation guard + combined risk-budget across simultaneous ORB+SMC positions needs specifying.

**D. Futures-timed trades — unmapped.** The user's stated best-profit path ("futures-timed trades") is in the factor list but **not yet placed in any issue's solution.** Open question: is this a *timing gate* (only take entries when futures confirm), a *separate signal*, or an *execution venue*? Needs a decision.

**E. EMA usage detail — deferred to backtest.** EMAs are *in*; whether EMA5>EMA20 is a hard directional gate vs. a soft score input is left for the data to settle.

**F. Enabler ordering.** The architecture (v2: all-500 scan, replay, fidelity gate) must land first — it's what makes the strategy iterable during live sessions. See `docs/V2_BUILD_STATUS.md`.

---

## Build sequence (proposed)

1. **v2 enablers** — all-500 scan, replay/fidelity gate verified on captured data (`docs/V2_BUILD_STATUS.md`).
2. **Level Engine** — the shared §0 machinery (level computation + confluence clustering), flag-gated off. Solves the backbone of #2/#3/#7.
3. **Capture + backtest** — derive weights, tune retest [#1], backtest limit-entry.
4. **Wire ORB** to the Level Engine (#1/#2/#3), RETEST_READY-only + per-bar RVOL.
5. **SMC deep-dive** [#6] — audit the score, add the gaps, then wire SMC to the Level Engine [#7].
6. **Unified prioritization** [#4] — same-scale scoring + correlation/risk rules.
7. **Futures-timed trades** [open D] — decide and integrate.

Every trading-logic change above is **backtest-gated + user sign-off** before it touches real auto-trading (paper now; see `[[fyers-pilot-no-auto-commit-pr]]`).
