// Thin API client.
//
// "Not signed in" (HTTP 401) is never handed to a page as if it were data. Pages put whatever a call
// returns straight on screen, so a bare {__unauth:true} object used to be drawn as an empty state (the
// radar's Feed tile said "Demo", lists went blank) until the app noticed the session was gone. Now:
//   * the one call that ASKS who is signed in (/api/me) still gets {__unauth:true};
//   * every other call throws - pages keep what they were showing - and tells the app to re-check the
//     session at once ('rr-me-changed'), so the signed-in screens come down within one round trip.
export async function api(path, opts = {}) {
  const init = { credentials: 'same-origin', ...opts }
  if (opts.body && typeof opts.body !== 'string') {
    init.headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) }
    init.body = JSON.stringify(opts.body)
  }
  const r = await fetch(path, init)
  if (r.status === 401) {
    if (String(path).split('?')[0] === '/api/me') return { __unauth: true }
    try { window.dispatchEvent(new Event('rr-me-changed')) } catch { /* non-browser context */ }
    const e = new Error('You are signed out. Please sign in again.')
    e.unauth = true
    throw e
  }
  let j = {}
  try { j = await r.json() } catch (e) { /* no body */ }
  if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`)
  return j
}

export const fmt = (x) =>
  typeof x === 'number' ? x.toLocaleString('en-IN', { maximumFractionDigits: 2 }) : '—'
export const bare = (s) => (s || '').replace('NSE:', '').replace('-EQ', '')

// Treat a backend timestamp as UTC. The API sends naive UTC (datetime.utcnow().isoformat(), no 'Z'/offset),
// which `new Date()` would otherwise mis-read as LOCAL time — so order history showed the UTC clock value
// instead of the viewer's time. Append 'Z' when no timezone marker is present.
function _asUtc(iso) {
  return new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : iso + 'Z')
}

// Readable date-time in the VIEWER'S OWN timezone (browser-local), e.g. "5 Nov, 18:07".
export function fmtDateTime(iso) {
  if (!iso) return '—'
  const d = _asUtc(iso)
  if (isNaN(d)) return iso
  // No `timeZone` option → toLocaleString uses the browser's local timezone (IST for us).
  return d.toLocaleString('en-IN', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', hour12: false })
}

// Rupee amounts everywhere (P&L of every kind, capital, margin, risk, charges): always 2 decimals, Indian grouping.
export const money = (x) => {
  if (x == null || x === '' || isNaN(Number(x))) return '—'
  const n = Math.round(Number(x) * 100) / 100        // round first, so -0.004 is ₹0.00, not -₹0.00
  // A true minus sign joined to the rupee sign with a WORD JOINER: a line can never break between them.
  return (n < 0 ? '\u2212\u2060₹' : '₹') + Math.abs(n).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}
