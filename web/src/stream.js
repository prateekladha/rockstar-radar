import { useEffect, useRef } from 'react'

// Subscribe to a server SSE channel (/api/stream). Calls onData(payload) on each pushed snapshot.
// 2nd arg is either a mode string (shorthand for { mode }) or a params object (e.g. Journal's filters);
// the subscription re-opens whenever any param changes. Robust: EventSource auto-reconnects on transient
// drops; if SSE never delivers (e.g. a proxy strips it), falls back to the supplied polling function.
export function useStream(channel, modeOrParams, onData, { fallback, fallbackMs = 6000, connectMs = 8000 } = {}) {
  const params = typeof modeOrParams === 'string' ? { mode: modeOrParams } : (modeOrParams || {})
  const qs = new URLSearchParams(
    Object.entries({ channel, ...params })
      .filter(([, v]) => v !== undefined && v !== null && v !== '')
      .map(([k, v]) => [k, String(v)])
  ).toString()
  const dataRef = useRef(onData)
  dataRef.current = onData
  useEffect(() => {
    let es = null
    let pollTimer = null
    let gotMessage = false
    const stopPoll = () => { if (pollTimer) { clearInterval(pollTimer); pollTimer = null } }
    const startPoll = () => {
      if (!fallback || pollTimer) return
      fallback()
      pollTimer = setInterval(() => fallback(), fallbackMs)
    }
    try {
      es = new EventSource(`/api/stream?${qs}`)
      es.onmessage = (e) => {
        gotMessage = true
        stopPoll()
        try { dataRef.current(JSON.parse(e.data)) } catch { /* ignore malformed frame */ }
      }
      es.onerror = () => { /* EventSource retries on its own; fallback covers a total failure */ }
    } catch {
      startPoll()
    }
    const t = setTimeout(() => { if (!gotMessage) startPoll() }, connectMs)
    return () => { clearTimeout(t); stopPoll(); if (es) es.close() }
  }, [qs])  // re-subscribe when the channel or any param changes
}
