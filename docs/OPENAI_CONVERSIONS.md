# OpenAI Ads Conversions API

Last updated: **2026-12-19**

The server forwards a handful of product milestones to OpenAI's Conversions API. This runs entirely server-side, with
no browser pixel. It is **OFF** until both the API key and the pixel id are present in the pods. The code is in
`server/openai_conversions.py`, and the tests are in `tests/test_openai_conversions.py` (they use a local fake server).

## What the official docs say (checked 2026-12-19)

- [developers.openai.com/ads/conversions-api](https://developers.openai.com/ads/conversions-api):
  - `POST https://bzr.openai.com/v1/events?pid=<PIXEL-ID>` with `Authorization: Bearer <API-KEY>` and the JSON body
    `{"validate_only": bool, "events": [...]}`. Send from your server only.
  - At most 1,000 events per request. If one event fails, the whole batch fails.
  - Each event needs `id`, `type`, `timestamp_ms` (within the last 7 days), `data.type`, and for web events
    `action_source: "web"` plus `source_url`.
  - The optional `user` object holds SHA-256 hashes of normalized identifiers. For email that means trimmed and
    lowercased. Raw emails are never sent.
  - OpenAI dedups on pixel id + event name + `id`: "uses the first event it receives … and ignores later duplicates".
  - `validate_only: true` validates without storing.
- [Supported events](https://developers.openai.com/ads/supported-events): `registration_completed` takes
  `customer_action` data. `custom` needs a `custom_event_name` (1–64 characters).
- [Conversion tracking](https://developers.openai.com/ads/conversion-tracking): the Conversions API key is separate from
  the Advertiser API key. Keep both on the server.
- [Troubleshooting](https://developers.openai.com/ads/troubleshooting): retry temporary failures with bounded, increasing
  delays, and follow any retry guidance the service returns. No numeric rate limit is published for the events
  endpoint.
- A browser pixel is **not** required. The pixel and the Conversions API are alternatives, or can be used together.

## What is sent

| Milestone | OpenAI event | When | Event id (dedup) |
|---|---|---|---|
| Sign-up | `registration_completed` | first Google sign-in of a new user, or an invited member's first sign-in | `signup-<p>` |
| Broker connected | `custom` / `broker_connected` | the first time a broker token is saved for the user | `broker_connected-<p>` |
| Daily broker login | `custom` / `broker_daily_login` | each day (IST) the user logs in to FYERS from the Broker page | `broker_daily_login-<p>-<YYYYMMDD>` |
| First paper trade | `custom` / `first_paper_trade` | the user's first paper trade that actually **opens** (fills) | `first_paper_trade-<p>` |
| First live trade | `custom` / `first_live_trade` | the user's first live trade that actually **opens** (fills) | `first_live_trade-<p>` |

`<p>` is the first 24 hex characters of the user's pseudonym, which is HMAC-SHA256 of the user id keyed with this
deployment's `SESSION_SECRET`. The raw user id is never sent. Without `SESSION_SECRET` no event is sent at all
(logged once per process) - never an unkeyed hash of the user id.

"Opens" means the order's status becomes `open` (a fill), or the row is written directly as `closed`. These do **not**
count: an unconfirmed semi-auto ticket (`awaiting`), a working order (`pending`), a rejected or cancelled order, a
practice-simulation row (`sim=1`), and a trade placed by hand in the FYERS app and adopted into the book
(`source='fyers'`).

The app has no paid plan or subscription, so there is no `subscription_created` event.

Each event carries **only** the event name, its time, a fixed app URL (`https://intraday.live/`, `/brokers` or
`/trades`), `emails_sha256` (the SHA-256 of the trimmed, lowercased email) and `external_ids_sha256` (the SHA-256 of
the pseudonym above). Without `SESSION_SECRET`, no external id is sent. If that secret is rotated, the pseudonyms
change. It **never** carries a name, IP address, user agent, symbol, price, quantity, P&L, capital,
token, or broker or app id. The public FAQ says the same in `web/src/faq.json`, `web/index.html` (JSON-LD) and
`web/public/llms-full.txt`. Change all three together.

There is no `oppref` click-id capture, because no ads are running. If ads start later, see
[Preserve OpenAI click IDs](https://developers.openai.com/ads/conversions-api/preserve-click-ids). That work needs
consent handling and is a separate change.

## How it behaves

- A request never waits on OpenAI. `track()` puts the event on a bounded in-memory queue of 1,000 (when the queue is
  full, the event is dropped and counted), and one daemon thread does all the network calls, in batches of up to 50.
- It never raises into the app, and the worker thread never dies.
- 429, 5xx and network errors are retried with exponential backoff (1 s up to 60 s, 6 attempts, and `Retry-After`
  is honoured) using the **same** event id. A 400 on a batch is retried one event at a time, so a single bad event
  can't sink the others.
- A 401 or 403 means the key or pixel id is wrong. It is logged **once**, the batch is not split, and sending pauses
  for an hour. `/readyz` (public) then shows only `"openai_conversions": {"state": "auth_failed"}`; this is informational
  and never affects readiness. The counters (`openai_conversions.health()`) are not exposed over HTTP.
  Any other 4xx is logged (the status and OpenAI's message, never the key)
  and dropped.
- On graceful shutdown, queued events get up to 5 seconds to go out.
- Duplicates are stopped twice: by stable ids (OpenAI's dedup also covers several pods sending the same milestone)
  and by a bounded in-process "already queued" set.
- First-trade detection (`after_flush` → after the outermost commit → worker thread):
  - each flush notes the orders whose status became `open`, or that were inserted as `open` or `closed`;
  - after the **outermost** commit, `after_commit` only records the ids in memory and puts a check on the bounded
    queue. It does no database access and takes no pool connection on the committing thread (that thread may be
    handling the live-fill commit right before the protective stop is placed);
  - the worker thread runs one small query on its own short-lived connection. The milestone is reported when the
    user's opened order with the lowest id in that mode is one this process noted;
  - several trades opened in one commit, or in commits that land before the worker runs, give exactly one event. A
    row committed at the same time by another pod can't change the answer, so exactly one process reports it;
  - race-proof against a **lower-id** order (placed earlier) opening while the check runs. Its note is compared after
    the query. If its note arrives only after the verdict, the id is remembered and that note triggers a re-check.
    Only the ids actually evaluated are dropped;
  - a savepoint rollback only loses its own rows (they are simply not found), and an outer rollback sends nothing;
  - `(user, mode)` pairs known to have an opened trade are remembered in-process, so the check runs about once per
    user and mode per process lifetime;
  - edge case: an order placed earlier but filled after the user's first opened trade has a lower id. After a restart
    it could be reported again, with the **same** event id, which OpenAI dedups (first one wins).
  When the feature is OFF, nothing is noted or queued.

## Owner's steps: turn it on without pasting the key anywhere

The key and the pixel id are stored in **OCI Vault**. External Secrets copies them into the cluster secret
`rockstar-secrets`, and the pods read them as env vars. Never put them in chat, the repo, a values file or a GitHub
variable.

1. In OpenAI **Ads Manager → Conversions**, create a pixel / data source and a **Conversions API key**. Leave the
   page open.
2. On your machine, with the OCI CLI logged in, run `./deploy/scripts/put-secrets.sh`. Press Enter to skip the
   existing prompts. At **"OpenAI Conversions API key"** and **"OpenAI Pixel ID"**, paste each value; the input is
   hidden. This creates the Vault secrets `rockstar-radar-openai-conversions-api-key` and
   `rockstar-radar-openai-pixel-id`.
3. In `deploy/helm/values-shared.yaml`, add:
   ```yaml
   openaiConversions:
     enabled: true
     validateOnly: true     # test mode first: OpenAI validates every event and stores nothing
   ```
   The env goes **only on the pods that emit events**: `web` (sign-up, broker login, trades placed or confirmed in the
   app) and the `order-engine` Deployment (fills that open a trade). If `orderEngine.enabled=false`, the scanner gets
   it instead, because it then runs the engine. The sim-worker never gets it.
   **Enabling the flag, or flipping `validateOnly`, changes the web and order-engine pod templates.** So merge and
   deploy that values change **off-market only**, using "Run workflow" with `deploy_scanner=true`. The order-engine
   Deployment is never touched by a routine deploy (it carries `helm.sh/resource-policy: keep` and is rendered only on a
   `deploy_scanner=true` run): a routine deploy with the flag on gives the env to `web` only, and the deploy log shows a
   `::warning::` that the order-engine pod template (annotation `rockstar/pod-template-sha256`) differs from the running
   one - fills are then not reported until the off-market `deploy_scanner=true` run applies it (and restarts the order
   engine). With `orderEngine.enabled=false` the env goes on the scanner, which also only rolls on a
   `deploy_scanner=true` run. With the flag OFF, the rendered chart - the order-engine pod template included - is
   byte-identical to before, so the first deploy of this code restarts nothing. Create the Vault secrets **before**
   enabling: if ESO can't find a key, the secret sync fails.
4. Check it from the cluster:
   `kubectl -n rockstar-radar exec deploy/web -- python -m server.openai_conversions check`
   This sends one sample event with `validate_only=true` and prints only the HTTP status. `OK` means the key, the
   pixel id and the event format were accepted. While `validateOnly: true` is set, real milestones are also sent in
   validate-only mode, and failures show up in the pod logs as `openai conversions: HTTP ...`.
5. Set `validateOnly: false` and deploy again, off-market, the same way. Within about 15 minutes of a real sign-up, the events show up
   in Ads Manager's conversion events, or with
   `GET https://api.ads.openai.com/v1/conversions/events?pid=...` and the Advertiser API key. Server events show the
   channel `server_to_server`.

To turn it off, set `openaiConversions.enabled: false` and deploy (off-market). Only after that may the two Vault secrets be deleted. To rotate the key,
re-run `put-secrets.sh`; ESO picks up the new version within a minute, and the pods use it after their next restart.
