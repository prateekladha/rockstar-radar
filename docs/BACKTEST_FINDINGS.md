# Backtest Findings — SMC auto-trade + exit engine

Last updated: **2026-11-21**
Harness: `tools/backtest.py` · Data: prod SMC history cache `smc_history_2026-11-20_5m.json`

## Method
Replays the **real strategy** bar-by-bar over cached 5-minute candles: `SMCEngine`
(zones/OBs/FVG/structure) → score gate → `derive_smc_trade_plan` (score-driven, both directions) →
exits. Position sizing = ₹196,000 × 1% = **₹1,960 risk/trade**; entry gate = net R:R ≥ 2.0; re-entry
cap 4/day/symbol, 1 concurrent; square-off 15:15. Runs **adaptive** exits vs a **static** stop/target
baseline so the exit engine's impact is isolable.

**Data window:** 100 symbols, **Nov 16–19 2026** (4 trading days; ~101-bar warmup leaves ~2.5 days of
entries). **This is a tiny sample dominated by one trend day (Nov 19) — directional, not conclusive.**

## Results

### Score threshold × total P&L (adaptive vs static)
| min_score | trades (adaptive) | win% | **adaptive P&L** | static P&L |
|---|---|---|---|---|
| 70 | 290 | 70% | **−₹2,763** | **+₹51,947** |
| 80 | 79 | 72% | **−₹6,855** | −₹18,964 |
| 85 | 29 | 72% | −₹1,658 | −₹9,003 |
| 90 | 11 | 64% | −₹4,714 | −₹2,958 |

### Exit-component isolation (which layer helps / hurts)
| config | score 70 | score 80 |
|---|---|---|
| **Static** (stop/target only, let winners run) | **+₹51,947** | −₹18,964 |
| Breakeven only | +₹9,960 | −₹35,797 |
| Breakeven + partial | +₹21,669 | −₹27,624 |
| Full adaptive (BE + partial + velocity) | −₹2,763 | −₹6,855 |

### Day-level (static @70) — note the single trend day
Nov 17 **+₹14,745** · Nov 18 **−₹15,819** · Nov 19 **+₹53,021**

## Findings
1. **The strategy's edge, when present, is letting 2:1 winners run.** On the Nov 19 trend day, static
   exits captured +₹53k; every layer of exit-management booked those winners early and gave it back.
2. **The adaptive exit engine (from PR #28) HURTS in the profitable regime.** At score 70 it turns
   static's +₹52k into −₹3k. The **velocity governor is the biggest winner-cutter** and also inflates
   churn (freeing symbols to re-enter → more net-negative trades: 163 → 290).
3. **Breakeven@1R also hurts** here — it stops out trades at entry on a pullback that would have gone
   on to hit the 2:1 target.
4. The adaptive exits only "help" at the high threshold (≥80) where the raw strategy *loses anyway* —
   they just lose less. That is not an edge.
5. **Mechanising the trader's discretionary "book early" (APL Apollo) as a blanket velocity rule was
   wrong.** The trader books early on a *real level rejection* he reads; a time/velocity formula books
   good trades indiscriminately.

## Decisions taken
- **Exit-engine extras defaulted OFF** (`config.json`: `exit_velocity_governor=false`,
  `exit_partial_frac=0`, `exit_breakeven_at_r=0`) → live paper reverts to **let-winners-run** static
  stop/target, which the evidence supports. The machinery stays, fully tunable, dormant until a larger
  backtest justifies turning it on.

## Next
- **Get more data** (2+ weeks) before trusting any magnitude — 2.5 days + one trend day is not enough.
- **Rebuild "smart early exit" around actual structure/level rejection** (the ≥3-rejection + VP/pivot
  levels), not a velocity formula, then re-backtest.
- Add ORB and confluence-gated entries to the harness to compare entry quality.

---

# UPDATE — 22-day backtest on real NSE data (Oct 21 – Nov 20 2026)

Fetched ~1 month of real NSE 5-minute history for 98 symbols from Yahoo (public tickers, no token;
`tools/fetch_yahoo.py`). **This overturns the 4-day conclusions — the small sample was luck.**

### Native runs (static let-winners-run; weekly P&L in brackets)
| config | trades | win% | TOTAL | weekly swings |
|---|---|---|---|---|
| score≥60 raw | 2604 | 31% | **+₹133,260** | W45 **−₹132k**, W46 +₹123k — unusable variance |
| score≥70 raw | 1359 | 31% | **−₹28,314** | −8/−47/−117/+88/+56 k |
| **score≥70 + confluence≥50** | 120 | 30% | **+₹1,421** | **+2/−16/−9/+16/+8 k** (tame) |
| score≥60 + confluence≥50 | 140 | 30% | −₹991 | similar tame profile |

### Findings (robust)
1. **The raw SMC strategy is NOT a reliable edge.** Win% is ~30–31% at *every* score threshold
   (50→90) — a higher score does **not** mean a better trade. Totals are dominated by **variance**,
   not edge: score≥60 "+₹133k" comes with a **−₹132k single week**. Not deployable for real money.
2. **Adaptive exits hurt — confirmed on 22 days** (score≥70: static −₹44k vs adaptive −₹125k; 72% win
   but big loss = winners cut, losers full). The exit-defaults-OFF decision holds.
3. **The confluence layer's real value is RISK CONTROL, not higher return.** `confluence≥50` collapses
   the weekly swings from ±₹130k to ±₹16k and nudges the month to ~break-even (+₹1.4k). On the small
   4-day sample confluence looked anti-predictive; on a month it clearly tames variance.
4. So the hand-weighted confluence already helps consistency. **Learning the weights from logged
   outcomes (Phase 2) is the lever to turn break-even into positive** — with a proper train/test split.

### Bottom line
As configured, the strategy is **break-even at best after variance control, not yet profitable.** Do
NOT put real money on it. The path: confluence-gate for consistency → **learn the confluence weights on
real outcomes (train/test)** → re-backtest. The harness + the month of data make that measurable now.

---

# FULL EXPERIMENT CAMPAIGN (22 days real data) — honest verdict

Every main lever tested on the month of real NSE data:

| experiment | result | verdict |
|---|---|---|
| Score threshold 50→90 (static) | win% flat ~30% at **every** threshold; totals are variance (+133k w/ a −132k week) | score is **not** a quality filter |
| Adaptive exits (velocity/partial/BE) | −125k vs −44k static; 72% win but winners cut | **hurts** — defaulted off |
| Hand-weighted confluence gate | collapses weekly swing ±130k → ±16k, ~break-even | **risk control only**, no return |
| Learned weights (logreg, train/test) | only durable signal is `is_long` (regime-fit); SMC score **−0.17** (anti-predictive) | **no learnable edge** in these features |
| Nearest-level targets (trader's exit) | win% 31→44% but **−164k** (small reward, full stop) | **worse** mechanically |

## The honest conclusion
**No mechanical configuration of the current SMC feature set has a durable edge over a month of real
data.** Win rate sits at ~30% regardless of filters; P&L is dominated by **market regime and variance**,
not signal. The SMC score is slightly anti-predictive. The trader is profitable *manually* because of
**discretionary skill** these mechanical features don't capture — specific multi-indicator confluence
read in real time, tight adaptive stops (not wide structure/ATR stops), and level-rejection exits.

**What this rules out:** more parameter tuning on this feature set. **What the data still supports:**
confluence gating for *consistency* (not profit). **Realistic forks (fundamentally different, need a
decision):** (1) encode the trader's execution far more faithfully — 1-minute timing + tight stops +
exact confluence — and re-test; (2) ship this as a **scanner/alert** tool (surface setups, trader
executes) rather than an auto-trader; (3) richer data/features (order flow, more indicators) for ML.
The harness + Yahoo fetcher make any of these measurable.

## Follow-up: tight stops + regime filters (exhaustive) — still beta, not edge
- **Tight ATR stops** flip per-trade expectancy positive (0.3×ATR + nearest target: +₹345k, avg
  +₹133/trade) — BUT a train/test split exposes it as pure beta: **1st half −₹73k, 2nd half +₹419k**.
  All the profit is the bull fortnight (W46–47); choppy/down weeks lose in every config.
- **Intraday regime filter** (trade only strong-trend days): non-monotonic, overfit; the one "good"
  threshold (+₹80k) concentrates entirely in W46–47 too.
- **Market-regime trend-following** (trade with the universe's prior-3-day trend — the principled lever
  that *should* capture the good beta): **−₹65,921, BOTH halves negative.** It destroyed the beta
  rather than capturing it — intraday regime does not persist usefully here.

## FINAL VERDICT
Across entries (score, hand + learned confluence), exits (adaptive, nearest-level), stops (wide, tight),
and regime filters (intraday, market trend) — **no durable, regime-independent mechanical edge exists in
this data.** Winning configs are unpredictable long-beta. **A mechanical auto-trader on these features
should not trade real money.**

### The honest path to the real goal (auto-trade on real money)
The edge that exists is the **trader's discretionary skill**. The way to eventually automate it is to
**learn from the trader, not from mechanical labels**:
1. **Scanner/decision-support** — compute the full confluence stack and show it on the radar so the
   trader acts faster and better (plays to the real edge). *(Being built.)*
2. **Log the trader's ACTUAL trades + reasoning + outcomes** (the `Order.features` + feature-logging
   plumbing already exists) — this is real labelled data of *what actually works*, far richer than the
   ~30%-win mechanical signals.
3. **Learn a model on that human-generated data** once enough accumulates (weeks/months), then and only
   then consider auto-trading what's been proven to work. This reaches the goal *through* the trader's
   edge instead of pretending a mechanical edge exists where the data says it doesn't.

---

## Addendum (2026-11-23): static risk:reward — does structure stops / no-2:1-gate / let-run help?

The trader flagged that the **static R:R** (fixed ATR stops + a hard 2:1 reward:risk reject + a fixed
target) causes frequent stop-outs and caps profit, and that they never use those parameters manually.
We built reversible flags for all three (`smc_stop_mode`, `smc_enforce_min_rr`, `smc_runner_target`) and
backtested every combination on the 22-day real dataset (98 symbols, score≥80, ₹1,000/trade), split
first-half / second-half to catch regime luck:

| config | trades | win% | total | 1st-half | 2nd-half |
|---|---:|---:|---:|---:|---:|
| CURRENT (plan stop, fixed target, 2:1 gate) | 254 | 28% | −54,673 | −47,860 | −6,814 |
| No 2:1 gate | 255 | 28% | −52,655 | −45,841 | −6,814 |
| Structure stop only | 271 | 26% | −51,922 | −39,471 | −12,452 |
| Let-run only (no cap) | 255 | 28% | −51,466 | −45,841 | −5,625 |
| TRADER-FAITHFUL (structure + run + no gate) | 275 | 26% | −55,914 | −42,468 | −13,445 |

**Verdict: no mechanical improvement.** All five land within ~₹4k of each other (noise), every variant
loses on this (bear-leaning) stretch, and the full trader-faithful combo is marginally the *worst*. This
is consistent with the main campaign: the P&L is driven by regime, not by the stop/target/R:R rule. The
trader's manual edge is real-time discretion — *where* structure actually sits and *when* to exit — which
a fixed swing-level + hold-to-square-off approximation does not reproduce. **Decision: ship the flags
default-OFF** (so the trader can still experiment live in paper/sim, where their timing differs from a
mechanical replay), do **not** flip defaults, and keep the real path = learn from the trader's own logged
discretionary trades.

---

## Addendum (2026-11-23): the ORB radar was hiding ~92% of retests (ATR-floor stop + 2:1 gate)

Running pytest in CI for the first time surfaced two long-failing `test_radar` cases. Root cause: the
ORB retest stop was `max(structure, intraday_atr_stop_mult × daily-ATR)` — the ATR "floor" (default
0.5 × ~1.8% ≈ 0.9% risk) over-widens risk on a nearby target, so the hard 2:1 net-R:R gate marks the
setup `RISK_FAIL` and **hides it from the radar**. Backtest on the 22-day set (98 symbols, RETEST_READY
trigger, per-bar RVOL), 1st-half/2nd-half split:

| orb_stop_mode / gate | trades | win% | total | 1st | 2nd |
|---|---:|---:|---:|---:|---:|
| atr_floor m0.5, gate 2.0 (OLD default) | **10** | 20% | −7,796 | −8,369 | 573 |
| atr_floor m0.35, gate 2.0 | 22 | 40% | −6,793 | −11,968 | 5,175 |
| atr_floor m0.25, gate 2.0 | 42 | 33% | −14,558 | −13,255 | −1,303 |
| **structure, gate 2.0 (NEW default)** | **128** | 25% | +94,043 | −33,901 | +127,945 |
| structure, gate 1.5 | 152 | 30% | +139,879 | −9,071 | +148,950 |

**Robust finding (regime-independent): ATR-floor at any multiple yields ~10–74 signals/month and loses;
`structure` yields 128+ — the thin ORB radar was this.** **Honest caveat:** the positive P&L is
regime-dependent (2nd half, a trend, dominates; win% only ~25–30%) — NOT a mechanical edge, same as the
main campaign. So the value is **decision-support visibility** (the trader sees the retests and applies
their own entries/exits/stops, which the displayed stop explicitly flags as "ESTIMATE ONLY"), not
auto-trading this. **Change: `orb_stop_mode` config flag; default flipped `atr_floor` → `structure`**
(reversible). Do NOT read this as a signal to auto-trade ORB.

---

## Live auto-paper run — 2026-11-23 (first real study of a logged run)

Studied the day's real auto-paper trades from prod (read-only). 66 closed, **+₹16k realised**
(~₹26k incl. 2 still-open), **win% 22%**, **payoff 3.45:1** (avg win +7,146 / avg loss −2,072) —
a positive-skew day.

| cut | trades | P&L |
|---|---:|---:|
| exit = square-off (let-run to 15:15) | 21 | **+63,761** |
| exit = stop | 43 | **−35,897** |
| SHORT | 41 | +34,641 |
| LONG | 25 | −18,605 |
| source = `auto_smc` | 64 | +27,864 |
| source = `auto` (ORB) | 2 | **−11,827** |

**Insights → changes shipped (config + order_engine):**
1. **Let-winners-run is the entire profit engine** (+63.8k square-off vs −35.9k stop) → `smc_runner_target` ON.
2. **Re-entry churn was the main bleed** — same-symbol repeat stop-outs (KALYANKJIL ×4 ≈ −7.8k, SOLARINDS ×3, NTPC/TCS/TECHM/RELIANCE/BHARTIARTL ×2) → NEW `smc_block_reentry_after_stop` (default on) + `max_trades_per_symbol` 4→2. On today's data this avoids ~15+ of the −1R stops (~−25-30k) for the cost of one re-entry winner (CUPID +2.7k).
3. The confluence **score did not separate winners (34) from losers (32)** — don't tighten on score.
4. **Regime, not edge:** shorts won / longs lost → it was a down day; the skew partly rode the trend. One session is a single sample.
5. **ORB `auto` lost −₹11.8k on 2 trades**, incl. MARUTI **−₹9,950 (~5R, exit≠stop)** — ORB auto risk-sizing / stop-trigger needs review before relying on it. **Flagged, not changed.**

Also enabled `smc_stop_mode=structure` and `smc_enforce_min_rr=false` (the trader's requested flags) —
reversible; **tomorrow's paper run is their evaluation** (the honest-path learn-from-real-trades loop).

## 2026-12-14 — The backtest now sees the same price levels as live, and what that changes

**What was wrong.** The ORB research harness built each stock as a bare instrument. The live scanner gives
every stock its prior-session levels each morning (previous high/low/close, the last 20 sessions' highs and
lows as resistance/support, last week's and month's range). Those levels set the retest's target, and so
its reward-to-risk test. Without them the harness could not see most targets: on 2026-12-14 it judged 10 of
the day's 18 breakouts differently from the live engine and missed the one trade live would have taken.
`tools/backtest_orb.py` now builds the same instrument (`live_levels=True`, from sessions strictly before
the day). Rebuilt levels matched the live selection's exactly for about 70% of stocks and within one level
for the rest (official daily candle vs. 5-minute aggregate).

**Earlier numbers in this file from the old harness understate both trade count and drawdown.** Full year
(225 sessions, 496 stocks, scanner's top-100 list rebuilt each day), deployed rule (far-side stop, hold to
square-off, RVOL >= 2.5), ₹10,00,000, 1.5% risk, 12 positions, entries before 14:30, 1.5 bps slippage:

| Auto-trade list | Reward-to-risk test | Trades | Per week | Net | % of capital | Max drawdown | Worst day | Months + |
|---|---|---|---|---|---|---|---|---|
| Top 100 | old harness, >= 2.0 | 406 | 9.0 | ₹4,12,926 | 41.3% | −₹1,70,633 | −₹46,597 | 9/12 |
| Top 100 | **live levels, >= 2.0 (deployed)** | 860 | 19.1 | ₹3,53,470 | 35.3% | −₹3,70,130 | −₹53,100 | 6/12 |
| Top 100 | live levels, >= 1.5 | 1,026 | 22.8 | ₹5,45,401 | 54.5% | −₹3,08,120 | −₹80,175 | 7/12 |
| Top 100 | live levels, >= 1.0 | 1,297 | 28.8 | ₹7,41,635 | 74.2% | −₹1,86,075 | −₹70,674 | 8/12 |
| Top 100 | live levels, >= 0.5 | 1,722 | 38.3 | ₹9,67,539 | 96.8% | −₹1,98,924 | −₹80,126 | 10/12 |
| Top 100 | live levels, any target | 2,206 | 49.0 | ₹13,96,391 | 139.6% | −₹2,63,420 | −₹1,22,503 | 9/12 |
| Top 25 | old harness, >= 2.0 | 107 | 2.4 | ₹3,12,907 | 31.3% | −₹62,233 | −₹15,589 | 6/12 |
| Top 25 | **live levels, >= 2.0** | 235 | 5.2 | ₹2,25,366 | 22.5% | −₹1,83,119 | −₹26,826 | 7/12 |
| Top 25 | live levels, >= 1.0 | 357 | 7.9 | ₹3,24,480 | 32.4% | −₹1,82,830 | −₹35,949 | 8/12 |

**Readings.**
- The reward-to-risk test at 2.0 does not earn its keep in this data: every lower threshold made more, and
  1.0 and 0.5 did so with a SMALLER drawdown. It rejects about 85% of retests, and the rejected ones are no
  worse than the accepted ones. The trade has no profit target (it is held to the square-off), so "is the
  nearest level two risks away" was only ever a filter - and not a useful one here.
- The edge per trade is small: about +0.02 to +0.03 R after costs, and not statistically firm in any one
  reward-to-risk bucket (t about 1.3-1.5). More trades multiply a thin edge; they also multiply the
  swings. The result is sensitive to the cost assumptions.
- "Top 25 has a small drawdown" (said on 2026-12-11) was an artefact of the old harness: with live levels
  its drawdown is −18% of capital, the same order as top 100 at a threshold of 1.0.
- Not modelled: the account's daily loss limit (3%), which would cap the worst days shown.

Scripts (git-ignored): `data/history_5m/scripts/rrstudy.py`, `rr_analyse.py`, `selstats.py`.

## 2026-12-14 — SMC with the structure-break rule

Owner's rule: an SMC auto-trade only after a structure break (BOS/CHoCH) in the trade's direction, today,
from a candle at or after 09:30. Event study (54,042 setups, 125 stocks, one year; move in the trade's
direction to the close, measured from the setup bar's close; costs about 10 bps a round trip):

| Setups | Count | Move to close | After ~10 bps cost |
|---|---|---|---|
| All | 54,042 | −1.4 bps | −11.4 |
| Last break AGAINST the trade | 37,380 | −3.4 | −13.4 |
| Last break with the trade, from an earlier day | 2,139 | −2.7 | −12.7 |
| Last break with the trade, today, 09:15-09:25 candles | 2,764 | +2.4 | −7.6 |
| **The rule: with the trade, today, from 09:30** | 11,759 | **+4.3** (every quarter positive) | −5.7 |
| The rule + reward-to-risk >= 2 (what auto-trade needs) | 1,155 | +3.3 | −6.7 |
| The rule + with VWAP | 7,552 | +6.9 (every quarter positive) | −3.1 |

The rule picks the right setups - it is the best single filter found, and both of its conditions (today,
not the opening candles) matter - but on this measure it still does not clear costs. Paper-trade it before
any real money. Script: `data/history_5m/scripts/smc_events.py` (now records the break's time).

## 2026-12-15 — SMC: minimum reward-to-risk × moving/fixed target ("let winners run" off)

Full year (225 sessions, 9 Jan – 9 Dec 2026), 125 stocks filtered to each day's top 100, ₹10,00,000, risk 1.5%,
5 positions, entries 10:00–14:30, production SMC rules (structure break from 09:30, re-entry blocked after a stop),
charges + 1.5 bps slippage each side. Script: `data/history_5m/scripts/smc_rrstudy.py` / `smc_rr_analyse.py`.

| Min R:R | Trades | Moving target | Fixed target | Max DD (fixed) |
|---|---|---|---|---|
| 0.5 | 1,150 | −64.6% | −57.6% | −₹7.65 lakh |
| 1.0 | 827 | −33.6% | −26.2% | −₹5.30 lakh |
| 1.5 | 476 | −30.5% | −23.9% | −₹3.57 lakh |
| 2.0 | 266 | −15.0% | −7.9% | −₹2.21 lakh |
| 2.5 | 160 | −13.9% | −8.4% | −₹1.76 lakh |
| 3.0 | 100 | −5.3% | −1.0% | −₹0.84 lakh |

- SMC auto-trade loses money at every minimum and with either target. Per-trade result is ≤ 0R after costs in all twelve.
- A fixed target beats the moving target at every minimum → `smc_dynamic_target` set to false (2026-12-15).
- A higher minimum loses less mainly because it takes fewer trades, not because the trades are good.
- An interim read on the first 54 stocks looked positive (+10% at 2.0 fixed); the full 125 did not. Subsets mislead.

## 2026-12-15 — Trendlines (15-minute and daily): no edge, not built

Mechanical trendlines (pivots k=3/5, line through the two latest rising lows / falling highs, no look-ahead), lookbacks
15 days, 1 month, 3 months (15m bars) and 6 months / 1 year (daily bars — the 5m history is too short for 15m
lines that long). Events: bounce, break, retest after break; entry at the next bar's real open; 10 bps round trip.
Scripts: `data/history_5m/scripts/trend_events.py`, `trend_analyse.py`, `trend_tags.py`.

- Every lookback and event type is net-negative in every quarter (125 stocks and the full 496). Breaks ≈ +2..5 bps
  gross, bounces negative: price tends to run through lines, by far less than costs.
- Of ~4,900 eligible combinations, 2 passed "positive in all quarters" — one nested short-only slice, t ≈ 1.4–1.9:
  what chance produces. Treated as noise.
- Nothing beyond VWAP: trendline events on the VWAP side do no better than any bar on the VWAP side.
- Tagging the year's ORB and SMC trades by trendline context: no bucket separates consistently (±0.03R, flips between halves).
- Verdict: do not build trendlines into entries, stops, targets or filters.
