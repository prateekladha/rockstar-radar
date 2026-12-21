import React, { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

// Human labels for enums (code/CSS keep the enum key; the UI shows these).
const LABELS = {
  RETEST_READY: 'Retest ready', CONFIRMED: 'Confirmed', BREAKOUT_PENDING: 'Breakout pending',
  RETEST_WITHDRAWN: 'Retest withdrawn', WITHDRAWN: 'Withdrawn',
  WATCH: 'Watch', READY: 'Ready', RETEST_CANDIDATE: 'Retest candidate', RISK_FAIL: 'Risk rejected',
  FAILED: 'Failed', EXPIRED: 'Expired', RETRACTED: 'Retracted', NONE: 'No setup',
  WAIT_OR: 'Waiting for range', NO_SETUP: 'No setup', WAIT_VOLUME: 'Low volume',
  RECOVERING: 'Recovering', SESSION_CLOSED: 'Closed', FILTERED: 'Filtered', HALTED: 'Paused',
  STALE: 'Stale', LONG: 'Long', SHORT: 'Short',
  open: 'Open', closed: 'Closed', cancelled: 'Cancelled',
  target: 'Target hit', stop: 'Stopped out',
  long: 'Long', short: 'Short', both: 'Two-way', avoid: 'Avoid',
}
export const label = (k) => (k == null ? '—' : (LABELS[k] ?? String(k)))

export const Chip = ({ state, prov, children }) => (
  <span className={'chip ' + state}>{children ?? label(state)}
    {prov ? <span className="prov">LIVE</span> : null}</span>
)

// Fully-styled dropdown (custom menu so options are themed, unlike native <select>).
export function Select({ value, onChange, options, placeholder = 'Select', width, disabled = false }) {
  const [open, setOpen] = useState(false)
  const [pos, setPos] = useState(null)
  const ref = useRef(null)
  const menuRef = useRef(null)

  // Capture-phase listener so it closes even inside a modal that stops click propagation.
  useEffect(() => {
    if (!open) return
    const close = (e) => {
      if (ref.current && ref.current.contains(e.target)) return
      if (menuRef.current && menuRef.current.contains(e.target)) return
      setOpen(false)
    }
    const onScroll = (e) => {
      if (menuRef.current && e.target instanceof Node && menuRef.current.contains(e.target)) return   // scrolling the list itself
      setOpen(false)
    }
    document.addEventListener('mousedown', close, true)
    window.addEventListener('resize', onScroll)
    window.addEventListener('scroll', onScroll, true)
    return () => {
      document.removeEventListener('mousedown', close, true)
      window.removeEventListener('resize', onScroll)
      window.removeEventListener('scroll', onScroll, true)
    }
  }, [open])

  useLayoutEffect(() => {
    if (!open) { setPos(null); return }
    if (!ref.current || !menuRef.current) return
    // Below the button when the whole list fits there; otherwise on the side with more room, scrolling if still too tall.
    const r = ref.current.getBoundingClientRect(), GAP = 6, EDGE = 8
    const need = Math.min(menuRef.current.scrollHeight + 2, 260)
    const below = window.innerHeight - r.bottom - GAP - EDGE, above = r.top - GAP - EDGE
    const up = below < need && above > below
    const left = Math.max(EDGE, Math.min(r.left, window.innerWidth - Math.max(menuRef.current.offsetWidth, r.width) - EDGE))
    setPos({ left, minWidth: r.width, maxHeight: Math.max(80, Math.min(260, up ? above : below)),
      ...(up ? { top: 'auto', bottom: window.innerHeight - r.top + GAP } : { top: r.bottom + GAP }) })
  }, [open, options.length])

  const cur = options.find(o => String(o.value) === String(value))
  return (
    <div className="sel" ref={ref} style={width ? { width } : undefined}>
      <button type="button" className={'sel-btn' + (open ? ' open' : '')} disabled={disabled}
        style={disabled ? { opacity: 0.5, cursor: 'not-allowed' } : undefined} onClick={() => { if (!disabled) setOpen(!open) }}>
        <span className={cur ? '' : 'faint'}>{cur ? cur.label : placeholder}</span>
        <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M4 6l4 4 4-4" /></svg>
      </button>
      {open && !disabled && createPortal(
        // Rendered to <body> with fixed positioning so it never gets clipped by table/modal overflow.
        <div className="sel-menu" ref={menuRef} style={{
          position: 'fixed', boxSizing: 'border-box', zIndex: 9999, ...(pos || { top: 0, left: 0, minWidth: 0, visibility: 'hidden' }) }}>
          {options.map(o => (
            <button type="button" key={o.value} disabled={o.disabled}
              className={'sel-opt' + (String(o.value) === String(value) ? ' active' : '')}
              onClick={() => { if (!o.disabled) { onChange(o.value); setOpen(false) } }}>
              {o.label}{o.disabled ? <span className="faint" style={{ marginLeft: 6 }}>soon</span> : null}
            </button>
          ))}
        </div>, document.body)}
    </div>
  )
}

// Returns the set of row keys that just APPEARED since the previous load, so a table can briefly
// blink them (class `row-new`). Never blinks on first load (establishes a baseline) nor when
// `resetKey` changes (a new day / filter / tab is a fresh list, not "new activity"). The highlight
// auto-clears after `ms`. Shared by Journal and Trades.
export function useNewRowHighlight(items, { getKey = (x) => x.id, resetKey = '', ms = 2600 } = {}) {
  const seen = useRef(null)
  const lastReset = useRef(resetKey)
  const [hot, setHot] = useState(() => new Set())
  useEffect(() => {
    if (!items) return
    const keys = items.map(getKey)
    if (seen.current === null || lastReset.current !== resetKey) {
      seen.current = new Set(keys); lastReset.current = resetKey; setHot(new Set()); return
    }
    const fresh = keys.filter(k => !seen.current.has(k))
    keys.forEach(k => seen.current.add(k))
    if (!fresh.length) return
    setHot(new Set(fresh))
    const t = setTimeout(() => setHot(new Set()), ms)
    return () => clearTimeout(t)
  }, [items, resetKey])
  return hot
}

// A small, auto-dismissing toast. `msg` is a string (''/null hides it); `err` styles it as an error.
// Floats bottom-center so it's visible no matter which Save button (top or bottom of the page) fired.
export function Toast({ msg, err }) {
  if (!msg) return null
  return createPortal(
    <div className={'app-toast ' + (err ? 'err' : 'ok')} role="status" aria-live="polite">{msg}</div>,
    document.body)
}

export function Checkbox({ checked, onChange, children }) {
  return (
    <label className="cbx">
      <input type="checkbox" checked={!!checked} onChange={e => onChange(e.target.checked)} />
      <span className="cbx-box"><svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round"><path d="M3 8l3.5 3.5L13 4" /></svg></span>
      {children && <span>{children}</span>}
    </label>
  )
}

export function SearchInput({ value, onChange, placeholder = 'Search…', width }) {
  return (
    <div className="searchbox" style={width ? { width } : undefined}>
      <svg className="s-ico" width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2"><circle cx="7" cy="7" r="5" /><path d="M11 11l3 3" strokeLinecap="round" /></svg>
      <input value={value} onChange={e => onChange(e.target.value)} placeholder={placeholder} />
      {value && <button type="button" className="s-clear" onClick={() => onChange('')} aria-label="Clear">×</button>}
    </div>
  )
}
