# Analytics events

Last updated: **2026-12-19**

Product analytics is PostHog, wired in `web/src/analytics.js` and sent first-party through `/ingest/*`
(`server/routers/analytics_proxy.py`). With no `VITE_POSTHOG_KEY` at build time, all of it is a no-op.

Three things are sent:

1. **Page views** — `$pageview` on every SPA route change (`RouteTracker` in `App.jsx`), plus `$pageleave`.
2. **Autocapture** — PostHog's own click / input / form-submit capture.
3. **Named product events** — the `track(event, props)` calls listed below.

The static pages under `/blog` load no analytics script. Blog reads are not counted; clicks on a blog link
*from the landing page* are (`blog_link_clicked`).

**Server-side, separate from PostHog:** when configured, the server also sends five milestones (sign-up, first broker
connection, daily broker login, and the first paper / first live trade that actually opens) to OpenAI's Ads Conversions
API, with only a hashed email and a pseudonymous id. What is sent and how to switch it on: `docs/OPENAI_CONVERSIONS.md`.

## Privacy rules for `track()`

`track()` never throws and filters every prop before sending (`safeProps`). A prop is kept only if it is:

- a **boolean**;
- a **short plain word** (letters, digits, `_`, `-`, at most 40 characters) — an enum such as `orb`, `semi`, `need_login`;
- a **whole number from 0 to 1000 under a key ending in `_count`**.

Everything else is dropped. So these can never be sent through `track()`: emails, full names, tokens, lists,
prices, quantities, P&L, capital amounts.

A single plain word still passes the filter, so the caller must never pass a **stock symbol**, a **person's
name** or a **broker / app id** as a value. No call below does.

### Things outside `track()` to know about

- `identify()` (called from `App.jsx` on every `/api/me`) sends the user's **id, email, name, role and
  household id** as PostHog person properties. This predates the events below. The public FAQ states it.
  If you would rather not hold email and name in PostHog, remove those two fields in `identify()`.
- **IP address.** The `/ingest` proxy forwards the visitor's IP to PostHog so it can work out an approximate
  location. The public FAQ states it.
- **Session recording is off** by construction: `disable_session_recording: true` in `initAnalytics()`, whatever
  the PostHog project setting says. The public FAQ says so; change both together.
- **The pre-load queue is bounded.** Calls made before the PostHog chunk loads are buffered (at most 200); if the
  chunk fails to load, the buffer is cleared and nothing more is queued.
- **Autocapture** records the text of clicked elements. On the Radar that can include a stock symbol on a
  button or link. It does not record typed input values. Add the `ph-no-capture` class to an element to
  exclude it, or set `autocapture: false` in `initAnalytics()`.

## Events implemented

| Event | Where | Props | Fired when |
|---|---|---|---|
| `landing_cta_clicked` | `Landing.jsx` | `cta`: `nav_sign_in` \| `hero_get_started` \| `hero_how_it_works` \| `footer_sign_in` | A call-to-action on the landing page is clicked |
| `landing_faq_opened` | `Landing.jsx` | `question`: the FAQ id from `faq.json` (`what`, `brokers`, `cost`, `modes`, `exec`, `auto`, `login`, `squareoff`, `losslimit`, `stop`, `twoway`, `pnl`, `smc`, `privacy`, `advice`) | A FAQ entry is expanded |
| `blog_link_clicked` | `Landing.jsx` | `source`: `landing_nav` \| `landing_guides` \| `landing_footer`; `slug`: the post slug, or `index` | A link to the blog is clicked |
| `sign_in_started` | `Login.jsx` | `method`: `google` \| `dev` | The sign-in button is clicked |
| `sign_in_completed` | `App.jsx` (`loadMe`) | `method`: `google` \| `dev`; `new_user`: boolean (not yet onboarded) | First `/api/me` success after a sign-in started in this tab |
| `signed_out` | `App.jsx` | — | Log out is clicked |
| `onboarding_profile_done` | `App.jsx` (`Onboarding`) | — | Step 1 (name) is completed |
| `onboarding_completed` | `App.jsx` (`Onboarding`) | `broker`: `auto` \| `manual` \| `skipped` | Onboarding is finished |
| `broker_credentials_saved` | `Brokers.jsx` | `platform`: e.g. `fyers` | App ID / Secret saved |
| `broker_connection_tested` | `Brokers.jsx` | `ok`: boolean | "Test connection" returns |
| `broker_connect_started` | `Brokers.jsx`, `App.jsx` | `source`: `broker_page` \| `onboarding`; `mode`: `auto` \| `manual`; `kind`: `first` \| `daily` | The user starts the FYERS login |
| `broker_connect_completed` | `Brokers.jsx` | `mode`: `auto` \| `manual`; `kind`: `first` \| `daily` \| `unknown` | The login returns successfully. `kind: daily` is the **daily login done** event |
| `broker_connect_failed` | `Brokers.jsx` | `mode`; `reason`: `credentials` \| `unsupported` \| `session` \| `state` \| `manual` \| `exchange` \| `no_code` \| `other` | The login returns with an error |
| `radar_broker_prompt_clicked` | `Radar.jsx` | `reason`: `need_broker` \| `need_login` | The "Connect broker" / "Log in for today" prompt on the Radar is clicked |
| `radar_ticket_opened` | `Radar.jsx`, `SMCRadar.jsx` | `strategy`: `orb` \| `smc`; `side`: `LONG` \| `SHORT`; ORB only `state`: `RETEST_READY` \| `CONFIRMED`; SMC only `zone`: `PREMIUM` \| `DISCOUNT` | "Trade" is clicked on a ticket or SMC row (opens the order form; no order is placed by this click) |
| `chart_opened` | `Radar.jsx`, `SMCRadar.jsx`, `Watchlist.jsx`, `Journal.jsx`, `Swing.jsx` | `source`: `radar` \| `smc_radar` \| `watchlist` \| `journal` \| `swing` | A chart is opened |
| `replay_opened` | `Radar.jsx`, `SMCRadar.jsx`, `Journal.jsx` | `source`: `radar_ticket` \| `radar_row` \| `smc_radar` \| `journal` | A replay is opened |
| `watchlist_changed` | `Watchlist.jsx` | `action`: `pin_added` \| `pin_removed`; `pin_count`: number of pins afterwards | A stock is pinned or unpinned (the symbol is not sent) |
| `journal_timeline_opened` | `Journal.jsx` | — | A journal row's timeline is expanded |
| `practice_simulation_toggled` | `Preferences.jsx` | `enabled`: boolean | The practice simulation feed is switched on or off |
| `simulation_reset` | `Preferences.jsx` | — | The practice simulation is reset |
| `simulation_started` | `Simulation.jsx` | `kind`: `historical`; `strategy`: `orb` \| `smc`; `auto_trade`: boolean | A historical simulation run is created |
| `login_reminder_saved` | `Preferences.jsx` | `enabled`: boolean (a chat id is set; the id is not sent) | The Telegram reminder setting is saved |
| `alerts_toggled` | `Alerts.jsx` | `enabled`: boolean | Alerts are switched on or off |
| `alerts_saved` | `Alerts.jsx` | `smc_alerts`: boolean | Any alert settings panel is saved |
| `alerts_test_sent` | `Alerts.jsx` | `ok`: boolean | "Send test" returns |
| `swing_order_decided` | `Swing.jsx` | `action`: `confirm` \| `skip`; `mode`: `paper` \| `live` | A prepared swing order is confirmed or skipped |
| `swing_refresh_started` | `Swing.jsx` | — | An admin starts a swing refresh |
| `team_member_invited` | `Family.jsx` | `role`: `admin` \| `trader` | A member is invited (the email is not sent) |
| `team_trading_mode_changed` | `Family.jsx` | `mode`: `paper` \| `live` | A member is switched between paper and live |
| `team_role_changed` | `Family.jsx` | `role`: `admin` \| `trader` | A member's role is changed |
| `team_member_removed` | `Family.jsx` | — | A member is removed |
| `support_opened` | `App.jsx` | — | "Contact & support" is opened |
| `support_message_sent` | `Support.jsx` | `kind`: `question` \| `issue` \| `feature` | A support message is sent (the text is not sent) |

### How "completed" events survive a redirect

Google sign-in and the FYERS login both leave the page. `markPending(name, word)` stores one enum word in
`sessionStorage` before the redirect and `takePending(name)` reads and clears it on return. If storage is
blocked, the "completed" event is not sent (sign-in) or is sent with `kind: unknown` (broker).

## Events to add later (files that were off-limits for this change)

These belong in files other work was editing. Same rules: enums and booleans only.

| Event | File | Suggested props | Fire when |
|---|---|---|---|
| `order_confirmed` | `Trades.jsx` (`confirmOrder`) | `mode`: `paper` \| `live`; `strategy`: `orb` \| `smc`; `ok`: boolean; on failure `reason`: `stale` \| `funds` \| `cap` \| `other` | A Semi ticket's Confirm returns |
| `order_skipped` | `Trades.jsx` (`skipOrder`) | `mode`; `strategy` | A Semi ticket is skipped |
| `order_placed` | `Trades.jsx` (`PlaceOrder` submit) | `mode`; `source`: `radar` \| `smc_radar` \| `manual`; `order_type`: `market` \| `limit`; `ok`: boolean | The order form is submitted. **Never** send symbol, quantity or prices |
| `position_closed_manually` | `Trades.jsx` | `mode`; `scope`: `one` \| `all` | A position, or all positions, are closed by hand |
| `trading_stop_toggled` | `Trades.jsx` and `AutoTrade.jsx` (the Stop / Resume button) | `halted`: boolean; `source`: `trades` \| `settings` | Stop trading / Resume trading is clicked |
| `view_mode_changed` | `App.jsx` (`ViewModeToggle`) — allowed file, left out to keep this change small | `mode`: `paper` \| `live` | The Paper / Actual pill is switched |
| `settings_saved` | `AutoTrade.jsx` (`TradingSettings.save`) | `changed_count`: number of fields changed; booleans `risk_changed`, `modes_changed`, `times_changed` | Trading settings are saved. **Never** send the values (capital, percentages) |
| `exec_mode_changed` | `AutoTrade.jsx` | `strategy`: `orb` \| `smc` \| `swing`; `mode`: `manual` \| `semi` \| `auto` | An execution mode is saved with a new value |
| `two_way_sync_toggled` | `AutoTrade.jsx` | `enabled`: boolean | `fyers_one_book` is saved with a new value |
| `scan_universe_changed` | `AutoTrade.jsx` (`ScanUniverse`) | `universe`: the index id, e.g. `nifty500` | The scan group is changed |
| `prerequisites_saved` | `AutoTrade.jsx` | `rvol_enabled`: boolean | Pre-requisite checks are saved |
| `insights_day_opened` | `Insights.jsx` | `mode`: `paper` \| `live` | A day is opened in Insights (do not send the date's P&L) |
| `insights_range_changed` | `Insights.jsx` | `range`: an enum of the period chosen | The Insights period is changed |

## Checking it

- No key: `track()` returns before touching the network. Build with `VITE_POSTHOG_KEY` unset and confirm no
  request goes to `/ingest`.
- With a key: open PostHog → Activity, click through the flows above, and check each event's properties
  contain only the enums listed here.
