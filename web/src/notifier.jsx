// Browser (desktop) notifications for trade events: a new ticket waiting for your Confirm, a fill, a close.
// They work while the site is open in ANY tab of this browser (also a background tab or a minimised window); nothing is
// sent when the site is closed - that is what the Telegram alerts are for. Opt-in per browser (Preferences).
import { useEffect, useRef, useState } from 'react'
import { useStream } from './stream.js'
import { bare, fmt, money } from './api.js'

const KEY = 'rr_browser_notify'
const EVT = 'rr-notify-changed'
export const notifySupported = () => typeof window !== 'undefined' && 'Notification' in window
const wanted = () => { try { return localStorage.getItem(KEY) === '1' } catch { return false } }
export const notifyOn = () => notifySupported() && Notification.permission === 'granted' && wanted()
export const notifyBlocked = () => notifySupported() && Notification.permission === 'denied'

export async function enableNotify() {
  if (!notifySupported()) return false
  let p = Notification.permission
  if (p === 'default') {
    // Old Safari takes a callback and returns nothing; newer browsers return a promise. Wait for whichever answers.
    p = await new Promise((res) => {
      try {
        const r = Notification.requestPermission((v) => res(v || Notification.permission))   // callback form
        if (r && r.then) r.then((v) => res(v || Notification.permission), () => res(Notification.permission))
      } catch { res(Notification.permission) }
      setTimeout(() => res(Notification.permission), 60000)     // a browser that never answers: never hang the button
    })
  }
  if (p !== 'granted') return false
  try { localStorage.setItem(KEY, '1') } catch { /* private window: stays on for this page only */ }
  window.dispatchEvent(new Event(EVT))
  return true
}
export function disableNotify() {
  try { localStorage.removeItem(KEY) } catch { /* nothing stored */ }
  window.dispatchEvent(new Event(EVT))
}
export function showNotification(title, body, tag) {
  if (!notifySupported() || Notification.permission !== 'granted') return false
  try {
    // `tag`: the same event raised by several open tabs shows once (a later one replaces the earlier).
    const n = new Notification(title, { body, tag, icon: '/favicon.svg' })
    n.onclick = () => { try { window.focus(); if (location.pathname !== '/trades') location.assign('/trades') } catch { /* ignore */ } n.close() }
    return true
  } catch { return false }
}

const sideWord = (s) => (s === 'LONG' ? 'Long' : 'Short')
const WHY = { stop: 'stop hit', target: 'target hit', square_off: 'squared off at the end of the session',
              manual: 'closed by you', killswitch: 'closed with all positions', loss_limit: 'daily loss limit reached', loss_limit_manual: 'daily loss limit reached', reversal: 'closed on an opposite signal' }

// What changed between two reads of today's orders: [{title, body, tag}]. `prev` is {id: status}; null on the first
// read, which only sets the baseline (orders that already existed when the page opened are never announced).
export function orderEvents(prev, items) {
  const out = []
  if (!prev) return out
  for (const o of items || []) {
    const was = prev[o.id], sym = bare(o.symbol || ''), side = sideWord(o.side)
    if (was === o.status) continue
    if (o.status === 'awaiting') {
      out.push({ tag: 'rr-await-' + o.id, title: `Confirm? ${sym} ${side}`,
                 body: `Entry ${fmt(o.entry)} · Stop ${fmt(o.stop)} · Qty ${o.qty}. Open Trades to confirm or skip.` })
    } else if (o.status === 'open') {
      const px = `${o.fill_price != null ? 'At ' + fmt(o.fill_price) : 'Entry filled'}${o.stop != null ? ' · stop ' + fmt(o.stop) : ''}.`
      // A position you opened in the FYERS app and the platform took over is not "a fill of ours".
      out.push(o.source === 'fyers'
        ? { tag: 'rr-fill-' + o.id, title: `Now managed: ${sym} ${side} ${o.qty}`, body: 'Placed in FYERS; the platform is managing it. ' + px }
        : { tag: 'rr-fill-' + o.id, title: `Filled: ${sym} ${side} ${o.qty}`, body: px })
    } else if (o.status === 'closed' && was !== 'cancelled' && was !== 'rejected') {
      // also a working order that filled AND closed between two reads (was 'pending'), or one first seen closed
      const why = WHY[o.exit_reason] || 'position closed'
      // live P&L is before charges (FYERS's actual charges come later); paper P&L already has the modelled charges off
      const pl = o.pnl != null ? ' · P&L ' + money(o.pnl) + (o.mode === 'live' ? ' before charges' : ' after charges') : ''
      out.push({ tag: 'rr-close-' + o.id, title: `Closed: ${sym} ${side}`, body: `${why[0].toUpperCase() + why.slice(1)}${pl}.` })
    } else if (o.status === 'cancelled' && was === 'awaiting') {
      out.push({ tag: 'rr-await-' + o.id, title: `Ticket withdrawn: ${sym} ${side}`,
                 body: 'It was skipped, or the signal changed before it was confirmed.' })
    } else if (o.status === 'rejected') {
      out.push({ tag: 'rr-fill-' + o.id, title: `Rejected: ${sym} ${side}`, body: 'The broker refused the order. Nothing was opened.' })
    }
  }
  return out
}

// Mounted once in the app shell while notifications are on.
function Watcher() {
  const prev = useRef(null)
  const ctx = useRef(null)
  useStream('notify', '', (snap) => {
    if (!snap || !Array.isArray(snap.items)) return
    // A different set of orders (practice switched on/off, trading mode changed): new baseline, nothing announced.
    if (ctx.current !== (snap.ctx ?? null)) { ctx.current = snap.ctx ?? null; prev.current = null }
    for (const e of orderEvents(prev.current, snap.items)) showNotification(e.title, e.body, e.tag)
    const next = {}
    for (const o of snap.items) next[o.id] = o.status
    prev.current = next
  })
  return null
}
export function BrowserNotifier() {
  const [on, setOn] = useState(notifyOn())
  useEffect(() => {
    const f = () => setOn(notifyOn())
    window.addEventListener(EVT, f); window.addEventListener('storage', f)
    return () => { window.removeEventListener(EVT, f); window.removeEventListener('storage', f) }
  }, [])
  return on ? <Watcher /> : null
}
