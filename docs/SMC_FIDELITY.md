# SMC Fidelity — our implementation vs. LuxAlgo (Issue #6)

**Started 2026-12-02.** Decision sheet for aligning `radar/smc_engine.py` + `radar/smc_detection.py`
with the LuxAlgo "Smart Money Concepts" Pine script the user trades from.

> **Honest framing:** our SMC is an *independent, SMC-inspired* implementation, **not** a port. The
> concepts overlap; the algorithms and thresholds diverge. This sheet lists every divergence, its
> trading impact, and a recommendation. **Each item that changes trade behaviour needs the user's
> decision (✅ keep ours / 🔁 match LuxAlgo / ⚙️ make configurable) and is backtest-gated before it
> goes live.** Nothing here is changed until decided.

## Build progress (decision: **faithful port**, 2026-12-02)
New module **`radar/smc_luxalgo.py`** (+ `tests/test_smc_luxalgo.py`, 8 tests) ports the detectors faithfully;
wired into `SMCEngine._analyze_symbol` behind **`smc_faithful_detectors`** (default ON). **434 tests green.**
- ✅ **Zones** → 50% split (`calculate_zones`).
- ✅ **Pivots** → LuxAlgo leg method (`leg_series`/`pivots`), swing 50 / internal 5.
- ✅ **Order blocks** → extreme parsed-bar in the structure-break leg + LuxAlgo mitigation.
- ✅ **FVG** → 3-bar + momentum close + auto threshold (cum-mean |Δ| ×2).
- ✅ **Swing BOS/CHoCH** → leg-based `structure_breaks`.
- ✅ **Volatility parsing** → `parsed_highs_lows` (ta.atr(200) RMA; swap on range ≥ 2×ATR).
- ✅ **Internal-structure breaks** (size-5) now emitted (with LuxAlgo's internal≠swing guard).
- ✅ **EQH/EQL in the score** — `equal_highs_lows` computed per bar → state; new 0–10 liquidity component.
- ✅ **MTF levels** — prev week/month high-low on `Instrument` (computed in `compute_daily_profile`), fed into the Level Engine for ORB + SMC via `mtf_from_instrument`.
- ✅ **Scoring audit fixes A + B** — A: recency ages against the latest *candle* time, not the wall clock (was wrong in replay/backtest); B: credit the *best* FVG, not the first (mirrors the OB max() fix). Tests: `tests/test_smc_score_audit.py`.
- ⏳ **Scoring — still open (your call, see audit §4):** C rescale (components sum ~145, capped at 100 → top saturates); D rebalance location-vs-confluence (~65/100 is location); E validate empirically with `score_bucket_report` once paper data accumulates. Not rewritten — needs sign-off.

## Two layers to keep straight
Since the Level Engine (default ON, authoritative) now prices the trade, the SMC engine's job narrowed to:
1. **Identify the setup** — the **zone** (discount→LONG / premium→SHORT) that gates direction, + the score that ranks it.
2. **Supply levels** — order blocks, FVGs, structure — into the Level Engine's confluence.

So fidelity matters most where it changes (1) *which setups exist and their direction* and (2) *the quality of the levels fed to pricing*.

---

## Divergence table (prioritised by trading impact)

### 1. Premium / Discount / Equilibrium zones — ✅ DONE (match LuxAlgo, 2026-12-02)
**Decision: match LuxAlgo (50% split).** Implemented: `calculate_zones` now splits at the 50% midline —
premium above, discount below, equilibrium a thin band at the midline (`eq_band_pct`, default 0.05 = 5%,
configurable). Replaces the old 25/50/25. Effect: SMC now identifies discount/premium across most of the
range (not just the outer 25%), so **more setups** — the Level Engine's confluence gate still filters
them. Test: `tests/test_smc_zones.py`. The analysis below is kept for the record.


- **Ours** (`calculate_zones`): **25 / 50 / 25** — premium = top 25% of the dealing range, equilibrium = middle **50%**, discount = bottom 25%. SMC trades **only** when price is in the outer 25%.
- **LuxAlgo:** split at the **50% equilibrium midline** — premium = *upper half*, discount = *lower half* (the drawn bands are thin 5% ribbons, but the trade concept is the half you're in). Equilibrium is just the midline.
- **Impact:** this defines **when SMC fires and its direction.** Ours is far stricter (only the extreme 25%), so it produces **fewer** setups than reading LuxAlgo would.
- **Recommendation:** this is *your* trading call. Options:
  - 🔁 **Match LuxAlgo:** discount = below 50%, premium = above 50% (more setups).
  - ✅ **Keep ours:** only the extreme 25% (fewer, higher-conviction) — the Level-Engine confluence gate then does the quality filtering anyway.
  - ⚙️ **Configurable band** (`smc_zone_edge_pct`, default yours 25%) so you can tune 50% vs 25% from settings.
  - *My lean:* ⚙️ configurable, defaulting to **match LuxAlgo (50% split)** since that's your reference, and let the Level Engine's confluence do the conviction filtering.

### 2. Pivot / swing detection — **MEDIUM impact** 🔑 DECISION NEEDED
- **Ours** (`detect_pivot`): **symmetric fractal** — a pivot needs `size` bars on *both* sides that don't exceed it. Swing uses **size 50**, internal **size 5**. A size-50 swing is only confirmed **50 bars (≈250 min) later** — very laggy on 5-min intraday.
- **LuxAlgo:** one-sided **leg** detection (`ta.highest/lowest(size)` + `ta.change(leg)`); swing len **50**, internal **5** (same params).
- **Impact:** different swings → different OBs, zone extremes, structure. The **lag** is the real problem for intraday.
- **Recommendation:** 🔁 match LuxAlgo's leg method (less lag), **and/or** lower the intraday swing size. *My lean:* match the leg method + expose swing length (LuxAlgo default 50, but tunable for intraday).

### 3. Order blocks — **MEDIUM impact** 🔑 DECISION NEEDED
- **Ours** (`detect_order_block_enhanced`): the **last opposite-colour candle** before the pivot (body > 40% of range); OB zone = that candle's high/low; strength from body ratio + size-vs-ATR.
- **LuxAlgo:** the **extreme bar within the leg** (max `parsedHigh` for bearish / min `parsedLow` for bullish), with **volatility parsing** (a bar whose range ≥ 2×ATR(200) contributes its *opposite* extreme).
- **Impact:** often a *different candle* becomes the OB → different support/resistance fed to the Level Engine, different SMC stop.
- **Recommendation:** 🔁 match LuxAlgo's extreme-bar-in-leg + volatility parsing for fidelity.

### 4. Fair Value Gaps — **LOW–MEDIUM impact** 🔑 DECISION NEEDED
- **Ours** (`detect_fair_value_gaps`): 3-bar gap (`c0.high < c2.low`) + **fixed 0.1%** size threshold.
- **LuxAlgo:** 3-bar gap **+ a momentum condition** (`lastClose > last2High`) **+ an auto threshold** = cumulative mean |bar Δ%| × 2.
- **Impact:** we flag **more / different** FVGs (no momentum filter, static threshold).
- **Recommendation:** 🔁 add the momentum condition + auto threshold to match.

### 5. Equal Highs / Equal Lows (EQH/EQL) — **MEDIUM impact** — ADDITIVE
- **Ours:** **not in the SMC engine.** (The Level Engine *does* compute `eqh_eql` from candles and already feeds it into SMC trade pricing.)
- **LuxAlgo:** yes (liquidity pools).
- **Recommendation:** ➕ already covered for *pricing* via the Level Engine. Add to the SMC engine proper only if we want EQH/EQL in the **score**. Low-risk.

### 6. MTF levels (prev day / week / month H-L) — **MEDIUM impact** — ADDITIVE
- **Ours:** **not computed** anywhere for SMC. (Level Engine has an `mtf_levels` producer but SMC's `build_trade_plan` call doesn't pass an `mtf` dict yet.)
- **LuxAlgo:** yes.
- **Recommendation:** ➕ compute prev D/W/M H-L (we have daily data) and pass into the Level Engine for both ORB and SMC. Low-risk, high-value reference levels.

### 7. Internal structure BOS/CHoCH — **LOW–MEDIUM impact** 🔑 DECISION NEEDED
- **Ours:** internal pivots are tracked, but internal **BOS/CHoCH breaks are not emitted** — only swing structure fires.
- **LuxAlgo:** both internal and swing structure.
- **Recommendation:** 🔁 emit internal structure (earlier shift-of-character signal).

### 8. Volatility parsing of bars — **LOW impact** 🔑 DECISION NEEDED
- **Ours:** none — raw highs/lows everywhere.
- **LuxAlgo:** `parsedHigh/parsedLow` swap on high-volatility bars (range ≥ 2×ATR(200)) for structure/OB detection.
- **Recommendation:** 🔁 adopt (it's a prerequisite for faithful OBs/structure).

---

## Separate from LuxAlgo: our SMC **score** (`calculate_smc_score`)
LuxAlgo **does not score** — the 0–100 score + confluence stack are *our own* invention. So "recheck SMC
scoring" (part of issue #6) is a **correctness audit of our logic**, not a LuxAlgo match. To be done as
its own pass after the detectors above are aligned (a wrong score on top of wrong levels is noise).

---

## What I need from you to proceed (in priority order)
1. **Zones (#1):** 50% split (match LuxAlgo) · keep 25% extremes · or configurable (my lean)? — *this is the keystone; it changes which setups exist.*
2. **Overall intent:** a **faithful LuxAlgo port** of the detectors (#2/#3/#4/#7/#8), or **"match where it matters, keep reasonable divergences"**?
3. **Additive items (#5/#6):** OK to just add EQH/EQL-in-score + MTF levels (low-risk)?

Once you decide #1 and #2, I implement each agreed item **behind a flag, with tests, then backtest**
before it ever auto-trades.
