// PostHog product analytics — async, non-blocking, privacy-proxied.
//   * posthog-js is DYNAMICALLY imported (its own chunk) so it never sits in the critical path
//     or delays first paint.
//   * Events are sent to our own /ingest path (server/routers/analytics_proxy.py forwards it to PostHog) — first-party,
//     so ad-blockers don't drop them and no third-party host is hit directly.
//   * Fully env-gated: with no VITE_POSTHOG_KEY it is a complete no-op (zero network, zero cost).
// Autocapture records clicks/inputs; capture_pageleave records scroll depth; SPA page views are
// sent manually on route change (see App.jsx). identify() attaches user attributes.

const KEY = import.meta.env.VITE_POSTHOG_KEY
const HOST = import.meta.env.VITE_POSTHOG_HOST || '/ingest'

let ph = null
let queue = []
let failed = false            // the posthog chunk could not be loaded: stop buffering, drop everything
const QUEUE_MAX = 200         // calls buffered while the chunk loads; beyond this the oldest are dropped

export function initAnalytics() {
  if (!KEY || ph) return
  import('posthog-js').then(({ default: posthog }) => {
    posthog.init(KEY, {
      api_host: HOST,
      ui_host: 'https://us.posthog.com',
      capture_pageview: false,       // we send $pageview on SPA route change
      capture_pageleave: true,       // scroll depth + time on page
      autocapture: true,             // clicks, inputs, form submits
      person_profiles: 'identified_only',
      disable_session_recording: true,   // no session replay, whatever the PostHog project setting says (public FAQ)
    })
    ph = posthog
    queue.forEach((fn) => { try { fn(posthog) } catch { /* ignore */ } })
    queue = []
  }).catch(() => { failed = true; queue = [] /* analytics must never break the app - nor grow without bound */ })
}

function withPH(fn) {
  if (ph) { try { fn(ph) } catch { /* ignore */ } }
  else if (KEY && !failed) {     // buffer until posthog finishes loading (bounded; nothing once loading failed)
    if (queue.length >= QUEUE_MAX) queue.shift()
    queue.push(fn)
  }
}

export function identify(u) {
  if (!u) return
  withPH((p) => p.identify(String(u.id), {
    email: u.email, name: u.name, role: u.role, household_id: u.household_id,
  }))
}

export function resetIdentity() { withPH((p) => p.reset()) }
export function capture(event, props) { withPH((p) => p.capture(event, props)) }
export function pageview() { withPH((p) => p.capture('$pageview')) }

// ---- Product events ------------------------------------------------------------------------------------------------
// track('radar_ticket_opened', { strategy: 'orb', side: 'LONG' }) - one named product event.
//   * A complete no-op without VITE_POSTHOG_KEY, and it never throws: analytics must never break a click.
//   * PRIVACY, enforced here and not just by convention: a prop is sent only when it is a boolean, a short plain
//     word (an enum such as 'orb' / 'semi' / 'need_login'), or a whole number under a key ending in `_count`.
//     Anything else is DROPPED - so an email, a full name, a token, a list, a price, a quantity, a P&L or a capital
//     figure cannot be sent by mistake. A single plain word still passes, so callers must never pass a stock
//     symbol, a person's name or a broker/app id as a value. Every event and its props: docs/ANALYTICS_EVENTS.md.
const EVENT_NAME = /^[a-z][a-z0-9_]{1,48}$/
const PROP_KEY = /^[a-z][a-z0-9_]{0,31}$/
const PROP_WORD = /^[A-Za-z0-9_-]{1,40}$/

export function safeProps(props) {
  const out = {}
  if (!props || typeof props !== 'object') return out
  for (const k of Object.keys(props)) {
    const v = props[k]
    if (!PROP_KEY.test(k)) continue
    if (typeof v === 'boolean') out[k] = v
    else if (typeof v === 'string' && PROP_WORD.test(v)) out[k] = v
    else if (typeof v === 'number' && Number.isInteger(v) && v >= 0 && v <= 1000 && k.endsWith('_count')) out[k] = v
  }
  return out
}

export function track(event, props) {
  try {
    if (!KEY || typeof event !== 'string' || !EVENT_NAME.test(event)) return
    const clean = safeProps(props)
    withPH((p) => p.capture(event, clean))
  } catch { /* never let analytics break the app */ }
}

// A one-shot note that survives a full-page redirect in the same tab (Google sign-in, the FYERS login), so the page
// we come back to can report "completed". Holds an enum word only. Storage can be blocked: then nothing is reported.
export function markPending(name, value) {
  try { sessionStorage.setItem('rr_evt_' + name, String(value || '1')) } catch { /* blocked */ }
}
export function takePending(name) {
  try {
    const v = sessionStorage.getItem('rr_evt_' + name)
    if (v != null) sessionStorage.removeItem('rr_evt_' + name)
    return v
  } catch { return null }
}
