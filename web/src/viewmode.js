// Global Paper/Actual view toggle — every screen scopes its data to this so paper, live and
// simulation data never mix. Persisted across reloads; broadcast to all subscribers on change.
import { useEffect, useState } from 'react'

const _stored = (() => { try { return localStorage.getItem('viewMode') } catch { return null } })()
let _mode = _stored === 'live' ? 'live' : 'paper'
// Has this browser ever CHOSEN a view? Only then is the stored value kept; otherwise the account decides.
let _explicit = _stored === 'live' || _stored === 'paper'
const subs = new Set()

// A new browser (no earlier choice): a LIVE account opens in Actual, a paper account in Paper. Called once the
// signed-in user is known. Not persisted - only a click on the toggle is remembered as a choice.
export function initViewMode(tradingMode) {
  if (_explicit) return
  const m = tradingMode === 'live' ? 'live' : 'paper'
  if (m !== _mode) { _mode = m; subs.forEach(f => f(_mode)) }
}

export function getViewMode() { return _mode }
export function setViewMode(m) {
  _mode = m === 'live' ? 'live' : 'paper'
  _explicit = true
  try { localStorage.setItem('viewMode', _mode) } catch { /* private mode: the choice lasts for this tab */ }
  subs.forEach(f => f(_mode))
}
export function useViewMode() {
  const [m, setM] = useState(_mode)
  useEffect(() => { const f = (x) => setM(x); subs.add(f); return () => subs.delete(f) }, [])
  return m
}
