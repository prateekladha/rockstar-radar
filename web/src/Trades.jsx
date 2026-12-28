import React, { useEffect, useRef, useState } from 'react'
import { api, fmt, bare, fmtDateTime, money } from './api.js'
import { Pager } from './Watchlist.jsx'
import { Select, SearchInput, label, useNewRowHighlight } from './ui.jsx'
import { useViewMode } from './viewmode.js'
import { useStream } from './stream.js'
import Chart from './Chart.jsx'

// Price-vs-your-levels view for a working/open order: entry (or fill), stop, target.
const orderLevels = (o) => ({ entry: o.fill_price != null ? o.fill_price : o.entry, stop: o.stop, target: o.target })
// The session an order belongs to (IST date), so the chart of an older trade shows THAT day, not today.
const istDay = (iso) => {
  if (!iso) return ''
  const d = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : iso + 'Z')
  return isNaN(d) ? '' : d.toLocaleDateString('en-CA', { timeZone: 'Asia/Kolkata' })
}

// A semi ticket's risk and reward-to-risk IF it filled at the current price (Confirm sends a market order, so the
// fill is near CMP, not the prepared Entry). The stop and target are fixed levels: a fill closer to the stop risks
// less but can be stopped by ordinary noise; a fill further away risks more than the ticket planned.
export function nowRisk(o) {
  const { stop, target, qty, entry, side } = o
  const limit = o.order_type === 'limit'
  const ltp = limit ? entry : o.ltp            // a limit ticket fills at its own price (or better), not at CMP
  if (ltp == null || stop == null || !qty) return null
  const long = side === 'LONG'
  // Confirm refuses any ticket whose stop or target the CURRENT price has already passed - also a limit ticket.
  if (o.ltp != null && (long ? o.ltp <= stop : o.ltp >= stop)) return { past: 'stop' }
  if (o.ltp != null && target != null && (long ? o.ltp >= target : o.ltp <= target)) return { past: 'target' }
  const perShare = long ? ltp - stop : stop - ltp
  if (perShare <= 0) return { past: 'stop' }
  const reward = target != null ? (long ? target - ltp : ltp - target) : null
  if (reward != null && reward <= 0) return { past: 'target' }
  const planned = entry != null ? Math.abs(entry - stop) * qty : null
  return { risk: perShare * qty, rr: reward != null ? reward / perShare : null, planned: limit ? null : planned,
           stopPct: perShare / ltp * 100, limit }
}
// The Entry of a semi ticket: MKT (Confirm sends a market order; the figure is the signal's level) or LMT (your own
// price: Confirm places a limit order there). Editing the figure makes it LMT; "use market" turns it back.
function TicketEntryCell({ o, onSaved, live }) {
  const limit = o.order_type === 'limit'
  // An ORB ticket is a LIMIT at the opening-range edge and is never sent at the market (owner's rule, 2026-12-19).
  const orb = o.source === 'auto' && limit
  const [editing, setEditing] = useState(false)
  const [val, setVal] = useState('')
  const [err, setErr] = useState('')
  const post = async (body) => {
    try { await api(`/api/orders/${o.id}/entry`, { method: 'POST', body }); setErr(''); setEditing(false); onSaved && onSaved() }
    catch (e) { setErr(e.message || 'Error') }
  }
  if (editing) {
    return (
      <td className="num">
        <div style={{ display: 'flex', gap: 4, alignItems: 'center', justifyContent: 'flex-end' }}>
          <input value={val} autoFocus placeholder="limit price" onChange={e => setVal(e.target.value.replace(/[^\d.]/g, ''))}
            style={{ width: 76, textAlign: 'right', padding: '3px 5px' }} />
          <button className="btn primary" style={{ padding: '3px 7px' }} title="Make it a limit order at this price"
            onClick={() => post({ entry: Number(val) })}>✓</button>
          <button className="btn" style={{ padding: '3px 7px' }} onClick={() => { setEditing(false); setErr('') }}>✕</button>
        </div>
        {err && <div className="err-txt cell-err">{err}</div>}
      </td>)
  }
  return (
    <td className="num">
      <span>{fmt(o.entry)}</span>{' '}
      {live && <><span className="srcchip" title={limit ? 'Confirm places a limit order at this price' : 'Confirm sends a market order; this figure is only a reference level'}>{limit ? 'LMT' : 'MKT'}</span>{' '}</>}
      <button className="btn" title="Set your own entry price (limit order)" style={{ padding: '2px 6px', fontSize: 11 }}
        onClick={() => { setErr(''); setVal(!orb && o.ltp != null ? String(o.ltp) : (o.entry != null ? String(Math.round(o.entry * 100) / 100) : '')); setEditing(true) }}>✎</button>
      {live && limit && !orb && <>{' '}<button className="btn" title="Back to a market order (the risk is re-checked at the current price)" style={{ padding: '2px 6px', fontSize: 11 }}
        onClick={() => post({ market: true })}>MKT</button></>}
      {err && <div className="err-txt cell-err">{err}</div>}
    </td>)
}

// What we have learned, on the row itself: how often such a target is really reached, a trade that is too big, and what a
// finished trade teaches. Facts only; nothing is refused or changed by it.
const REACH_TIP = 'Measured on a year of prices: how often a stock moved this far before the stop, by 3 pm, from this time of day, given its normal daily range. The rest are not all full losses: some hit the stop, others reach neither level by 3 pm. R:R only compares two distances; this says how often it happens.'
// Our model's card for the stock (server/model_view.py), in plain sentences: its pick at 9:20 today, what the app's own ORB/SMC
// signals on the stock really made, how the stock behaved after a 1% opening jump over five years, and its latest pick. The model
// is on a no-orders test: information, not a tip; nothing is allowed, refused or sized by it.
const rs = (v) => (v > 0 ? '+' : v < 0 ? '−' : '') + '₹' + Math.abs(Math.round(v)).toLocaleString('en-IN')
const dayLabel = (d) => d ? new Date(d + 'T00:00:00').toLocaleDateString('en-IN', { day: 'numeric', month: 'short' }) : ''
const call = (side) => side === 'SHORT' ? 'SELL' : 'BUY'
const pct = (v) => (v > 0 ? '+' : '') + v.toFixed(2) + '%'
function modelLines(m, o, history) {
  const t = history ? null : m.today   // a finished trade: today's call is in the picks box, not here
  const today = t ? `Model today (testing${t.side_test ? ', weak side' : ''}): ${call(t.side)}${t.sure ? '' : ' (low confidence)'}` : null
  const which = o.source === 'auto' ? [['ORB', m.orb]] : o.source === 'auto_smc' ? [['SMC', m.smc]] : [['ORB', m.orb], ['SMC', m.smc]]
  const sig = which.filter(([, x]) => x && x.n).map(([n, x]) => `${n} on this stock: ${x.won} won, ${x.n - x.won} lost (${rs(x.net)})`)
  const g = o.side === 'SHORT' ? m.gap_up : m.gap_down, base = o.side === 'SHORT' ? m.base?.faded : m.base?.rose
  const gap = g && g.n ? (o.side === 'SHORT' ? 'Opens 1%+ up → falls by 3 pm: ' : 'Opens 1%+ down → rises by 3 pm: ')
    + (g.n < 20 ? `too few days to say (${g.n})` : `${Math.round(100 * (o.side === 'SHORT' ? g.faded : g.rose) / g.n)}% of days (usual ${base}%)`) : null
  const pick = m.pick ? `Model's last call${m.pick.side_test ? ' (weak side)' : ''}: ${dayLabel(m.pick.day)} ${call(m.pick.side)} → ${pct(m.pick.net_pct)}` : null
  return { today, sig, gap, pick }
}
function modelTip(m) {
  const t = m.test || {}
  return `Our model learned from prices up to ${dayLabel(m.as_of)}. It is on day ${t.days ?? 0} of a ${t.of ?? 60}-day test with no orders`
    + ` (so far ${(t.avg ?? 0).toFixed(2)}% a day on the ${t.confident_days ?? 0} days it was sure). Until it passes, treat this as information, not a tip.`
    + `\n\nThe app's signals are counted since ${dayLabel(m.since)}, each at ₹2,000 risk, after charges.`
    + (m.gap_up?.n ? `\nOver 5 years: ${m.gap_up.n} days it opened 1%+ higher, ended below the 9:20 price on ${m.gap_up.faded}.` : '')
    + (m.gap_down?.n ? `\nOver 5 years: ${m.gap_down.n} days it opened 1%+ lower, ended above the 9:20 price on ${m.gap_down.rose}.` : '')
}
function ModelCard({ m, o, history }) {
  // One line on the row (the most useful one); a tap opens the rest, another tap closes it.
  const [open, setOpen] = useState(false)
  const { today, sig, gap, pick } = modelLines(m, o, history)
  const lines = [today, ...sig, pick, gap].filter(Boolean)
  if (!lines.length) return null
  const [first, ...rest] = lines
  const toggle = (e) => { e.stopPropagation(); if (rest.length) setOpen(v => !v) }
  return (
    <div title={modelTip(m)} onClick={toggle} role={rest.length ? 'button' : undefined} aria-expanded={rest.length ? open : undefined}
      style={{ marginTop: 4, borderLeft: '2px solid var(--border)', paddingLeft: 6, cursor: rest.length ? 'pointer' : undefined }}>
      <div style={today && first === today ? { color: 'var(--accent-2)', fontWeight: 600 } : undefined} className={today && first === today ? undefined : 'dim'}>
        {first}{rest.length > 0 && <span className="faint" style={{ fontWeight: 400 }}> {open ? '▴ less' : `▾ ${rest.length} more`}</span>}
      </div>
      {open && rest.map(x => <div key={x} className="dim">{x}</div>)}
      {open && <div className="faint">Model is being tested · not a tip</div>}
    </div>)
}
// The model's morning picks on their own (owner 2026-12-23): 3 to SELL, 3 to BUY (the weak side under test), picked at
// 9:20, and how its last finished day of picks went. Display only: the model is on a no-orders test.
function ModelPicks() {
  const [d, setD] = useState(null)
  useEffect(() => {
    const load = () => api('/api/model/picks').then(setD).catch(() => {})
    load(); const t = setInterval(load, 120000); return () => clearInterval(t)
  }, [])
  if (!d || (!d.today && !d.last && !d.jobs)) return null
  const t = d.today, names = (side) => (t ? t.picks.filter(p => p.side === side) : []).map(p => p.stock)
  const sell = names('SHORT'), buy = names('LONG')
  const res = (v) => <span className={v > 0 ? 'up' : v < 0 ? 'down' : undefined}>{pct(v)}</span>
  return (
    <div className="panel" style={{ marginBottom: 16 }}>
      <div className="panel-h"><h2>Model's picks today</h2>
        <span className="hint">Our model, on test{d.test ? ` (day ${d.test.days} of ${d.test.of})` : ''} · not a tip · no orders placed</span></div>
      <div style={{ padding: '0 14px 12px', lineHeight: 1.6 }}>
        {t ? <>
          {sell.length > 0 && <div><b className="down">SELL</b> {sell.join(' · ')}</div>}
          {buy.length > 0 && <div><b className="up">BUY</b> {buy.join(' · ')} <span className="faint">(weak side, being tested)</span></div>}
          <div className="faint">Picked at {(t.at || '').slice(0, 5)}{t.sure ? '' : ' · low confidence today'}</div>
        </> : <div className="dim">Today's picks come at 9:20 on market days.</div>}
        <JobLine jobs={d.jobs} />
        {d.last && d.last.picks.length > 0 && (
          <div className="dim" style={{ marginTop: 4 }}>Last picks ({dayLabel(d.last.day)}, in at 9:20, out by 3 pm):{' '}
            {d.last.picks.map((p, i) => <span key={p.stock}>{i ? ' · ' : ''}{p.stock} {call(p.side)} {p.net_pct != null ? res(p.net_pct) : ''}</span>)}
          </div>)}
      </div>
    </div>)
}
// The model's two daily jobs run in the cloud (owner 2026-12-28): a failed or missed run says so here, never in silence.
function JobLine({ jobs }) {
  if (!jobs) return null
  const today = new Date(Date.now() + 330 * 60000).toISOString().slice(0, 10)
  const bad = ['morning', 'evening'].map(k => [k, jobs[k]]).filter(([, j]) => j && !j.ok && j.day === today)
  const m = jobs.morning, e = jobs.evening
  return (<>
    {bad.map(([k, j]) => <div key={k} className="down">{k === 'morning' ? "Today's 9:20 pick" : "This evening's learning run"} failed: {j.error || 'no reason given'}</div>)}
    {(jobs.missed || []).map(k => <div key={'missed-' + k} className="down">{k === 'morning' ? "Today's 9:20 pick" : "This evening's learning run"} did not run.</div>)}
    {e && e.ok && <div className="faint">Learning updated {dayLabel(e.day)}{e.ended ? ` at ${e.ended}` : ''}{m && m.ok && m.day === today ? ' · morning pick ran' : ''}</div>}
  </>)
}
function Learned({ o, from, history }) {
  const big = o.too_big, r = o.reach, said = o.learned || [], m = o.model
  if (!big && !r && !said.length && !m) return null
  return (
    <div style={{ fontSize: 11.5, fontWeight: 400, lineHeight: 1.35, marginTop: 2, whiteSpace: 'normal', width: m ? 176 : 112 }}>
      {r && <div className="dim" title={REACH_TIP}>{r.what === 'target' ? 'Reaches target' : 'Gains what it risks'}: <b>{r.n < 1 ? 'less than 1' : r.n} in 100</b>{from}</div>}
      {big && <div className="down" title="What it loses if the stop is hit, against your limit for one trade">Too big: can lose ₹{big.risk.toLocaleString('en-IN')} (limit ₹{big.limit.toLocaleString('en-IN')})</div>}
      {said.length > 0 && <div className="faint">{said.join(' · ')}</div>}
      {m && <ModelCard m={m} o={o} history={history} />}
    </div>)
}
function NowRisk({ o, live }) {
  const n = nowRisk(o)
  if (!n) return <span className="faint">—</span>
  if (n.past) return <span className="down" title={live ? 'Confirm will refuse this ticket' : 'The price has already gone through this level'}>price is past the {n.past}</span>
  const more = n.planned != null && n.risk > n.planned * 1.1
  return (
    <div style={{ lineHeight: 1.35 }}>
      <div className={more ? 'down' : undefined}>{money(n.risk)} risk{n.rr != null ? <> · R:R {n.rr.toFixed(2)}</> : ''}</div>
      <div className="faint" style={{ fontSize: 11.5 }}>{n.limit ? 'at the limit price · ' : ''}stop {n.stopPct.toFixed(2)}% away{n.planned != null ? <> · planned {money(n.planned)}</> : ''}</div>
    </div>)
}

export default function Trades() {
  const [pnl, setPnl] = useState(null)
  const [positions, setPositions] = useState([])
  const [working, setWorking] = useState([])
  const [orders, setOrders] = useState(null)
  const [f, setF] = useState({ q: '', status: '', side: '' })
  const [sort, setSort] = useState('time')   // server-side: time (newest) | pnl | rr
  const [page, setPage] = useState(1)
  const [place, setPlace] = useState(false)
  const [chartFor, setChartFor] = useState(null)
  const [brokerHealth, setBrokerHealth] = useState(null)   // #12: FYERS circuit state for the banner
  const prevPosIds = useRef(new Set())   // open-position ids seen last poll — to detect a close
  const loadOrdersRef = useRef()         // always the latest loadOrders (current filters/page)

  const [awaiting, setAwaiting] = useState([])
  const halt = useTradingHalt()
  const [lastBroker, setLastBroker] = useState(null)   // last FYERS P&L shown: never blink it away between refreshes
  const mode = useViewMode()   // global Paper/Actual toggle — scopes every number on this page
  // Self-updating via SSE push (/api/stream?channel=trades): running P&L and auto fills/closes show up on
  // their own. applySnap renders one consolidated {pnl, positions, working} snapshot.
  const applySnap = (snap) => {
    if (!snap || snap.error) return            // a failed refresh: keep what is shown, the next one comes in seconds
    // (the kept figure remembers which SESSION it is for: it must never be shown for another one)
    if (snap.pnl) { setPnl(snap.pnl); if (snap.pnl.broker_pnl) setLastBroker({ ...snap.pnl.broker_pnl, _session: snap.pnl.session_day }) }
    const items = (snap.positions && snap.positions.items) || []
    setPositions(items)
    if (snap.working) setWorking(snap.working.items || [])
    if (snap.awaiting) setAwaiting(snap.awaiting.items || [])   // semi tickets arrive with the live push
    // A position that disappeared since the last snapshot just closed (auto-exit, stop/target, square-off,
    // or a manual Close) → its row is now in Order history. Refresh history (current filters/page via ref).
    const ids = new Set(items.map(o => o.id))
    let aClosed = false
    prevPosIds.current.forEach(id => { if (!ids.has(id)) aClosed = true })
    prevPosIds.current = ids
    if (aClosed && loadOrdersRef.current) loadOrdersRef.current()
  }
  // Fallback fetch: instant first paint, and the polling path if SSE never connects (proxy strips it).
  const refreshLive = async () => {
    const [pnlR, posR, wrkR] = await Promise.all([
      api('/api/pnl?mode=' + mode), api('/api/positions?mode=' + mode),
      api('/api/working-orders?mode=' + mode)])
    applySnap({ pnl: pnlR, positions: posR, working: wrkR })
    loadAwaiting()                       // the polling fallback keeps semi tickets current too
  }
  const loadOrders = async () => {
    const p = new URLSearchParams({ ...f, sort, mode, page, page_size: 10 })
    setOrders(await api('/api/orders?' + p.toString()))
  }
  loadOrdersRef.current = loadOrders
  const [awaitMsg, setAwaitMsg] = useState('')   // stale-ticket / funds / cap errors from confirm
  const [placedMsg, setPlacedMsg] = useState('') // placed, but with a smaller quantity than the ticket showed
  const loadAwaiting = async () => {
    try {
      const r = await api('/api/orders?' + new URLSearchParams({ status: 'awaiting', mode, page_size: 50 }))
      setAwaiting((r && r.items) || [])
    } catch { setAwaiting([]) }
  }
  useEffect(() => { loadAwaiting() }, [mode])
  useEffect(() => {   // #12: poll the broker circuit state so the user sees a FYERS outage/throttle
    const load = () => api('/api/broker/health').then(setBrokerHealth).catch(() => {})
    load(); const t = setInterval(load, 15000); return () => clearInterval(t)
  }, [])
  useEffect(() => { setLastBroker(null) }, [mode])                 // the other book: start clean
  useEffect(() => { refreshLive() }, [mode])                        // instant first paint
  useStream('trades', mode, applySnap, { fallback: refreshLive })   // then live server push (SSE)
  useEffect(() => { const t = setTimeout(loadOrders, 250); return () => clearTimeout(t) }, [f, sort, page, mode])

  // Blink a position the moment it opens (the 5s live poll surfaces new auto-trades) and a new order row.
  const hotPos = useNewRowHighlight(positions, { resetKey: mode })
  const hotOrders = useNewRowHighlight(orders && orders.items,
    { resetKey: `${mode}|${f.status}|${f.side}|${f.q}|${page}` })

  // Close CTA: exit the position at CMP (the backend uses the live price when no exit_price is sent).
  const [closeErr, setCloseErr] = useState('')
  const close = async (id) => {
    setCloseErr('')
    try { await api(`/api/orders/${id}/close`, { method: 'POST', body: {} }) }
    catch (e) { setCloseErr(e.message || 'Could not close the position') }
    refreshLive(); loadOrders()
  }
  const [closingAll, setClosingAll] = useState(false)
  const closeAll = async () => {
    if (!positions.length || closingAll) return
    if (!window.confirm(`Close all ${positions.length} open position(s) at market now? This cannot be undone.`)) return
    setClosingAll(true)
    for (const p of positions) {
      try { await api(`/api/orders/${p.id}/close`, { method: 'POST', body: {} }) } catch (e) { console.error('close', p.id, e) }
    }
    setClosingAll(false); refreshLive(); loadOrders()
  }
  const onTargetSaved = () => { refreshLive(); loadOrders() }
  const cancel = async (id) => {
    setWorkMsg('')
    try { await api(`/api/orders/${id}/cancel`, { method: 'POST' }) } catch (e) { setWorkMsg(e.message || 'Could not cancel') }
    finally { refreshLive(); loadOrders() }
  }
  // Orders placed in the FYERS app: changed and cancelled at FYERS through their own endpoint.
  const fy = (o) => '/api/fyers-orders/' + o.broker_order_id
  const can = (o, f) => (o.editable || []).includes(f)
  const [cancelling, setCancelling] = useState(null)
  const [workMsg, setWorkMsg] = useState('')
  const cancelFyers = async (o) => {
    setCancelling(o.id); setWorkMsg('')
    try { await api(fy(o) + '/cancel', { method: 'POST' }) } catch (e) { setWorkMsg(e.message || 'Could not cancel') }
    finally { setCancelling(null); refreshLive(); loadOrders() }
  }
  // Semi mode: the engine prepared these (awaiting); the user fires or drops them.
  const confirmOrder = async (id) => {
    try {
      setAwaitMsg(''); setPlacedMsg('')
      const r = await api(`/api/orders/${id}/confirm`, { method: 'POST' })
      if (r && r.notice) setPlacedMsg(r.notice)
      loadAwaiting(); refreshLive(); loadOrders()
    }
    catch (e) { setAwaitMsg(e.message || 'Could not confirm'); loadAwaiting() }
  }
  const skipOrder = async (id) => {
    try { setAwaitMsg(''); await api(`/api/orders/${id}/skip`, { method: 'POST' }); loadAwaiting(); loadOrders() }
    catch (e) { setAwaitMsg(e.message || 'Could not skip') }
  }
  const afterPlace = () => { setPlace(false); refreshLive(); loadOrders() }
  if (!pnl || !orders) return <div className="empty">Loading…</div>
  const pages = Math.max(1, Math.ceil(orders.total / orders.page_size))

  return (
    <div>
      <TradingSwitch {...halt} />
      {brokerHealth && brokerHealth.state === 'open' && (
        <div className="banner err" style={{ marginBottom: 12 }}>
          ⚠️ Broker connection paused ({brokerHealth.reason || 'repeated errors'}) — new auto entries are
          held{brokerHealth.retry_in ? ` for ~${brokerHealth.retry_in}s` : ''}. Open positions stay protected
          (stop at the broker + session square-off). This clears automatically when FYERS recovers.
        </div>
      )}
      {brokerHealth && brokerHealth.state === 'degraded' && (
        <div className="banner toast" style={{ marginBottom: 12 }}>
          FYERS responding slowly/erroring — retrying. Trading continues; watch for the paused banner.
        </div>
      )}
      {(() => {
        // LIVE (owner's rule): FYERS's account figures are THE numbers; the app's own trades are a part of them.
        // The page is about the current SESSION (pnl.session_day): the last trading day until the next one opens, so
        // after midnight, before the open and at weekends it still shows the session that just traded.
        // A figure kept from an earlier poll is used only for the session it was read for.
        const b = pnl.broker_pnl || (lastBroker && lastBroker._session === pnl.session_day ? lastBroker : null)
        const ink = (v) => ({ color: v >= 0 ? 'var(--long-ink)' : 'var(--short-ink)' })
        const past = pnl.live_view && pnl.session_is_today === false && pnl.session_day     // not today's session
        const sess = past ? new Date(pnl.session_day + 'T00:00:00').toLocaleDateString('en-IN', { day: '2-digit', month: 'short' }) : null
        const when = past ? `· ${sess} session` : 'today'                // "Realised today" / "Realised · 17 Dec session"
        const tail = (
          <>
            <div className="kpi accent" title="Share of this book's closed trades that made money after charges. All of them, not only today's."><div className="label">Win rate</div><div className="val">{pnl.win_rate}%</div><div className="sub multi">{pnl.wins} of {pnl.trades} · {pnl.sim ? 'practice trades · after charges'
              : mode === 'live' ? 'all time · app trades · after est. charges' : 'all time · paper trades · after charges'}</div></div>
            <div className="kpi"><div className="label">Working</div><div className="val">{pnl.working}</div><div className="sub">orders not yet filled</div></div>
          </>)
        const ft = pnl.fyers_today
        const hhmm = (iso) => iso ? new Date(iso + 'Z').toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata', hour12: false }) : null
        const bStale = !b || (b.as_of && (Date.now() - new Date(b.as_of + 'Z').getTime()) > 15 * 60000)
        if (pnl.live_view && bStale && ft && ft.gross != null && ft.source === 'positions') {
          // No recent positions read, FYERS's report not published yet: the figure kept from FYERS's positions after
          // the close (provisional) - shown even when the login has expired or FYERS has cleared its positions.
          return (
            <>
              <div className="kpis k5">
                <div className="kpi"><div className="label">Realised {when} <span className="srcchip">FYERS · provisional</span></div><div className="val" style={ink(ft.realized ?? ft.gross)}>{money(ft.realized ?? ft.gross)}</div>
                  <div className="sub multi">of which app trades: <b>{money(pnl.app_realised_today ?? 0)}</b></div></div>
                <div className="kpi"><div className="label">Unrealised <span className="srcchip">FYERS · provisional</span></div><div className="val" style={ink(ft.unrealized ?? 0)}>{money(ft.unrealized ?? 0)}</div>
                  <div className="sub multi">of which app trades: <b>{money(pnl.app_unrealised ?? 0)}</b></div></div>
                <div className="kpi"><div className="label">Total P&L {when} <span className="srcchip">FYERS · provisional</span></div><div className="val" style={ink(ft.gross)}>{money(ft.gross)}</div>
                  <div className="sub multi">before charges · {ft.charges != null
                    ? <>FYERS's charges for the day: <b>{money(ft.charges)}</b> (all trades in its report)</>
                    : <>app trades' charges ≈ {money(pnl.app_charges_est ?? 0)} (estimate)</>}</div></div>
                {tail}
              </div>
              <div className="fyline">
                FYERS account figures {past ? <>for the <b>{sess} session</b></> : 'for today'}, kept from FYERS's positions after the close —
                <b> provisional</b> until FYERS publishes its report for the day (usually the next morning). Intraday equity positions,
                including trades you placed in the FYERS app; swing delivery holdings are not included.
              </div>
            </>)
        }
        if (pnl.live_view && bStale && ft && ft.gross != null) {
          // No recent positions read (after hours): FYERS's own report for the session, read after the close.
          return (
            <>
              <div className="kpis k5">
                <div className="kpi"><div className="label">Gross P&L {when} <span className="srcchip">FYERS report</span></div><div className="val" style={ink(ft.gross)}>{money(ft.gross)}</div>
                  <div className="sub multi">realised · of which app trades: <b>{money(pnl.app_realised_today ?? 0)}</b></div></div>
                <div className="kpi"><div className="label">Charges {when} <span className="srcchip">FYERS report</span></div><div className="val">{ft.charges != null ? money(ft.charges) : '—'}</div>
                  <div className="sub multi">{ft.charges != null ? 'actual, as FYERS reports them' : "not in FYERS's charges report yet"}</div></div>
                <div className="kpi"><div className="label">Net P&L {when} <span className="srcchip">FYERS report</span></div><div className="val" style={ft.net != null ? ink(ft.net) : undefined}>{ft.net != null ? money(ft.net) : '—'}</div>
                  <div className="sub multi">gross − charges{ft.final ? '' : ' · provisional'}</div></div>
                {tail}
              </div>
              <div className="fyline">
                From FYERS's realised P&L and charges reports{ft.fetched_at ? <>, read at <b>{hhmm(ft.fetched_at)} IST</b></> : ''} ·
                every trade in FYERS's report {past ? <>for the <b>{sess} session</b></> : 'for today'} — intraday equity, delivery (swing) sells and any F&amp;O — including trades you placed in the FYERS app.
              </div>
            </>)
        }
        if (pnl.live_view && b) {
          const eq = b.eq_realized != null                  // cash-equity intraday figures (newer snapshots)
          const re = eq ? b.eq_realized : b.realized, un = eq ? b.eq_unrealized : b.unrealized
          const to = eq ? (b.eq_realized + b.eq_unrealized) : b.total
          const asOf = hhmm(b.as_of)
          const stale = b.as_of && (Date.now() - new Date(b.as_of + 'Z').getTime()) > 15 * 60000
          return (
            <>
              <div className="kpis k5">
                <div className="kpi live"><div className="label">Realised {when} <span className="srcchip">FYERS</span></div><div className="val" style={ink(re)}>{money(re)}</div>
                  <div className="sub multi">of which app trades: <b>{money(pnl.app_realised_today ?? 0)}</b></div></div>
                <div className="kpi live"><div className="label">Unrealised <span className="srcchip">FYERS</span>{!stale && !past && <> <span className="livedot" /></>}</div><div className="val" style={ink(un)}>{money(un)}</div>
                  <div className="sub multi">of which app trades: <b>{money(pnl.app_unrealised ?? 0)}</b></div></div>
                <div className="kpi live"><div className="label">Total P&L {when} <span className="srcchip">FYERS</span></div><div className="val" style={ink(to)}>{money(to)}</div>
                  <div className="sub multi">before charges · {ft && ft.charges != null
                    ? <>FYERS's charges for the day: <b>{money(ft.charges)}</b> (all trades in its report)</>
                    : <>app trades' charges ≈ {money(pnl.app_charges_est ?? 0)} (estimate)</>}</div></div>
                {tail}
              </div>
              <div className={'fyline' + (stale ? ' stale' : '')}>
                {stale ? '⚠️ ' : ''}FYERS account figures{past ? <> for the <b>{sess} session</b></> : ''}{asOf ? <>{past ? ',' : ''} as of <b>{stale ? new Date(b.as_of + 'Z').toLocaleDateString('en-IN', { timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short' }) + ', ' : ''}{asOf} IST</b></> : ''}{stale ? ' — older than 15 minutes, may be out of date' : ''} ·
                {past ? " that session's " : " today's "}<b>intraday</b> equity positions, including trades you placed in the FYERS app; swing delivery holdings are not included.
                {!(ft && ft.charges != null) && (past
                  ? " FYERS publishes its report for the day (with the actual charges) the next morning; per-trade charges below are estimates."
                  : " FYERS's actual charges for the day appear here once its report has them (after the close); per-trade charges below are estimates.")}
              </div>
            </>)
        }
        return (
          <>
            {pnl.live_view && (
              <div className="banner warn" style={{ marginBottom: 12 }}>
                <b>App trades only — FYERS figure unavailable.</b> {pnl.fyers_state === 'cleared'
                  ? <>FYERS no longer lists the positions of {past ? <>the <b>{sess} session</b></> : 'the session'}, and its report for the day is
                    not published yet (usually the next morning). Until then these</>
                  : pnl.fyers_error
                  ? <>FYERS's figures could not be prepared just now (a server error — it is retried on the next refresh), so these</>
                  : pnl.broker === 'ok'
                  ? <>FYERS's figure{past ? <> for the <b>{sess} session</b></> : ''} is being read — this page will update. Until then these</>
                  : pnl.broker === 'no_login'
                    ? (past ? <>FYERS's figure for the <b>{sess} session</b> was not kept and you are not logged in to FYERS now, so these</>
                      : <>FYERS's account P&L has <b>not been read yet today</b> (log in to FYERS to start), so these</>)
                    : pnl.broker === 'no_broker' ? <>No FYERS account of your own is connected, so these</>
                      : <>FYERS's account P&L could not be read just now, so these</>}
                {' '}tiles add up only the trades placed through the app {past ? <>in the {sess} session</> : 'today'}. Trades you placed in the FYERS app are not included.
              </div>)}
            <div className="kpis k5">
              {pnl.live_view ? (
                <>
                  <div className="kpi"><div className="label">Realised {when} · app only</div><div className="val" style={ink(pnl.app_realised_today ?? 0)}>{money(pnl.app_realised_today ?? 0)}</div><div className="sub multi">{past ? 'closed in that session' : 'closed today'} · before charges</div></div>
                  <div className="kpi"><div className="label">Gross P&L {when} · app only</div><div className="val" style={ink(pnl.app_today_gross ?? 0)}>{money(pnl.app_today_gross ?? 0)}</div><div className="sub multi">{pnl.open} open · before charges</div></div>
                  <div className="kpi"><div className="label">Net P&L {when} · app only</div><div className="val" style={ink(pnl.app_today_net ?? 0)}>{money(pnl.app_today_net ?? 0)}</div><div className="sub multi">after charges (estimated)</div></div>
                </>
              ) : (
                <>
              <div className="kpi"><div className="label">Realised P&L</div><div className="val" style={ink(pnl.realised)}>{money(pnl.realised)}</div><div className="sub">booked · ended sessions</div></div>
              <div className="kpi live"><div className="label">Gross P&L <span className="livedot" /></div><div className="val" style={ink(pnl.running_pnl_gross ?? pnl.running_pnl)}>{money(pnl.running_pnl_gross ?? pnl.running_pnl)}</div><div className="sub">{pnl.sim ? 'practice' : 'this session'} · before charges</div></div>
              <div className="kpi live"><div className="label">Net P&L <span className="livedot" /></div><div className="val" style={ink(pnl.running_pnl_net ?? pnl.running_pnl)}>{money(pnl.running_pnl_net ?? pnl.running_pnl)}</div><div className="sub multi">{pnl.open} open · after charges{mode === 'live' ? ' (estimated)' : ''}</div></div>
                </>
              )}
              {tail}
            </div>
          </>)
      })()}
      {pnl.capital && (
        <div className="capbar" title="Margin is what the broker blocks for an order. The first figure is FYERS's own free balance, read at most once a minute: it counts every position, also the ones you opened in the FYERS app. The app's own orders are shown beside it. Each new order is also checked against FYERS's margin when it is sent. Positions are counted the way the auto-trader counts them for your limit: its open, working and waiting orders, plus positions you hold in the FYERS app.">
          <div className="capbar-top">
            {pnl.capital.broker_free != null
              ? <span><b className={pnl.capital.broker_free <= 0 ? 'down' : undefined}>{money(pnl.capital.broker_free)}</b> free in FYERS now <span className="muted">(all positions, also the ones opened in the FYERS app)</span>
                  {pnl.capital.broker_free <= 0 && <span className="down"> · margin fully used: no new trade can be placed</span>}</span>
              : <span><b>{money(pnl.capital.free)}</b> free for new trades today <span className="muted">(intraday capital less margin on app-placed orders · FYERS not readable just now)</span></span>}
            <span className="muted">{pnl.capital.broker_used != null ? `${money(pnl.capital.broker_used)} margin in use at FYERS · ` : ''}{money(pnl.capital.used)} of it on app-placed orders, of {money(pnl.capital.capital)} intraday capital
              {pnl.capital.max_positions && pnl.capital.positions != null
                ? ` · ${pnl.capital.positions} of ${pnl.capital.max_positions} positions${pnl.capital.positions_full ? ' (limit reached)' : ''}${pnl.capital.positions_excl_manual ? ' · positions opened in the FYERS app not counted just now' : ''}` : ''}</span>
          </div>
          <div className="capbar-acct muted">
            Account {money(pnl.capital.account_total)} ({pnl.capital.source === 'fyers' ? 'FYERS, this morning' : 'paper'})
            {pnl.capital.swing_share_pct > 0
              ? ` · swing share ${pnl.capital.swing_share_pct}%: target ${money(pnl.capital.swing_target)}, held ${money(pnl.capital.swing_value)}, cash kept for swing ${money(pnl.capital.swing_reserved)}`
              : ' · no swing share: all of it is intraday capital'}
          </div>
          <div className="capbar-track"><div className="capbar-fill" style={{ width: Math.min(100, 100 * (pnl.capital.broker_used != null ? pnl.capital.broker_used / (pnl.capital.cash_sod || 1) : pnl.capital.used / (pnl.capital.capital || 1))) + '%' }} /></div>
        </div>
      )}

      {placedMsg && (
        <div className="banner toast" style={{ marginBottom: 12, display: 'flex', gap: 10, alignItems: 'center' }}>
          <span style={{ flex: 1, minWidth: 0 }}>{placedMsg}</span>
          <button className="btn" onClick={() => setPlacedMsg('')}>OK</button>
        </div>)}
      <ModelPicks />
      {awaiting.length > 0 && (
        <div className="panel" style={{ marginBottom: 16 }}>
          <div className="panel-h"><h2>Awaiting your confirmation</h2>
            <span className="hint">Semi mode — the engine prepared these. Confirm to fire, Skip to drop.</span></div>
          {awaitMsg && <div className="banner err" style={{ margin: '0 0 12px' }}>{awaitMsg}</div>}
          {mode === 'live' && (
            <div className="banner warn" style={{ margin: '0 0 12px' }}>
              <b>A ticket marked MKT is sent as a market order.</b> It fills at the price available at that moment (see{' '}
              <b>CMP</b>), which can differ from the <b>Entry</b> shown — and your risk in rupees changes with the fill.
              On an <b>SMC</b> ticket you have not edited, Confirm lowers the quantity if needed to keep that risk within
              your limit. To choose your own price, edit <b>Entry</b>: the ticket becomes a <b>limit order (LMT)</b> that Confirm
              places at FYERS at that price; it fills there or better, or waits in Working orders until it does (cancel
              it there if the trade no longer makes sense). <b>ORB tickets</b> are always <b>LMT</b> at the opening-range
              edge and cannot be switched to a market order: the order waits there for the price to come back; it is
              cancelled if the setup is withdrawn or it is still unfilled at your new-trade cutoff (no Confirm after it).
            </div>)}
          <div className="tbl-wrap" style={{ maxHeight: 'none' }}>
            <table>
              <thead><tr><th>Symbol</th><th>Via</th><th>Side</th><th className="num">Qty</th><th className="num" title="MKT: Confirm sends a market order, Entry is only the signal's level. LMT: Confirm places a limit order at this price.">Entry</th>
                <th className="num" title="Current market price">CMP</th><th className="num">Stop</th><th className="num">Target</th>
                <th className="num" title="What the trade would look like if it filled at the current price: rupees at risk down to the stop, and reward-to-risk up to the target. The ticket's own figures are for a fill at Entry.">If confirmed now</th><th></th></tr></thead>
              <tbody>
                {awaiting.map(o => <tr key={o.id}>
                  <td className="sym-cell">{bare(o.symbol)}<Learned o={o} from={o.order_type === 'limit' ? ' (if it fills)' : ''} /></td><td><SourceTag src={o.source} /></td>
                  <td className={o.side === 'LONG' ? 'up' : 'down'}>{label(o.side)}</td>
                  <EditLevelCell o={o} field="qty" onSaved={onTargetSaved} />
                  <TicketEntryCell o={o} onSaved={onTargetSaved} live={mode === 'live'} />
                  <td className="num">{o.ltp != null ? fmt(o.ltp) : '—'}</td>
                  <EditLevelCell o={o} field="stop" onSaved={onTargetSaved} /><td className="num">{o.target != null ? fmt(o.target) : '—'}</td>
                  <td className="num"><NowRisk o={o} live={mode === 'live'} /></td>
                  <td><div style={{ display: 'flex', gap: 6, justifyContent: 'flex-end' }}>
                    <button className="btn primary" disabled={!!(halt.halted || halt.globalHalt)} title={halt.globalHalt ? 'Trading is halted by the administrator' : halt.halted ? 'Trading is stopped' : undefined}
                      onClick={() => confirmOrder(o.id)}>Confirm</button>
                    <button className="btn" onClick={() => skipOrder(o.id)}>Skip</button>
                    <button className="btn" onClick={() => setChartFor(o)}>Chart</button></div></td>
                </tr>)}
              </tbody>
            </table>
          </div>
        </div>
      )}
      {workMsg && (
        <div className="banner err" role="alert" style={{ marginBottom: 12, display: 'flex', gap: 10, alignItems: 'center' }}>
          <span style={{ flex: 1, minWidth: 0 }}>{workMsg}</span>
          <button className="btn" onClick={() => setWorkMsg('')}>OK</button>
        </div>)}
      {working.length > 0 && (
        <div className="panel" style={{ marginBottom: 16 }}>
          <div className="panel-h"><h2>Working orders</h2>
            <span className="hint">Not filled yet. Change (✎) or cancel any time; changes go straight to FYERS on live orders.</span></div>
          <div className="tbl-wrap" style={{ maxHeight: 'none' }}>
            <table>
              <thead><tr><th>Symbol</th><th>Via</th><th>Side</th><th className="num">Qty</th><th className="num">Entry</th>
                <th className="num">CMP</th><th className="num">Stop</th><th className="num">Target</th><th>Mode</th><th></th></tr></thead>
              <tbody>
                {working.map(o => o.readonly ? (
                  <tr key={o.id}><td className="sym-cell">{bare(o.symbol)}<Learned o={o} from=" (if it fills)" /></td>
                    <td><SourceTag src="fyers" /></td>
                    <td className={o.side === 'LONG' ? 'up' : 'down'}>{label(o.side)}</td>
                    {can(o, 'qty') ? <EditLevelCell key="qty" o={o} field="qty" base={fy(o)} onSaved={onTargetSaved} /> : <td className="num">{o.qty}</td>}
                    {can(o, 'entry') ? <EditLevelCell key="entry" o={o} field="entry" base={fy(o)} onSaved={onTargetSaved} />
                      : can(o, 'trigger') && o.kind !== 'exit' ? <EditLevelCell key="trigger" o={o} field="trigger" base={fy(o)} onSaved={onTargetSaved} />
                      : <td className="num">{o.entry != null && o.entry !== 0 ? fmt(o.entry) : o.type}</td>}
                    <td className="num">{o.ltp != null ? fmt(o.ltp) : '—'}</td>
                    {can(o, 'stop') ? <EditLevelCell key="stop" o={o} field="stop" base={fy(o)} onSaved={onTargetSaved}
                        hint={o.stop_auto ? 'The stop the platform will place when this order fills. Change it with ✎.' : undefined} />
                      : can(o, 'trigger') && o.kind === 'exit' ? <EditLevelCell key="trigger" o={o} field="trigger" base={fy(o)} onSaved={onTargetSaved} />
                      : <td className="num">—</td>}
                    {can(o, 'target') ? <EditLevelCell key="target" o={o} field="target" base={fy(o)} onSaved={onTargetSaved} /> : <td className="num">—</td>}
                    <td><span className="chip WATCH" title={o.kind === 'exit'
                      ? 'Your own exit order, placed in the FYERS app, for a position the platform manages. The platform\'s stop and target cover only what it does not.'
                      : 'Placed in the FYERS app. Once it fills, the platform manages the position with the stop and target shown here.'}>
                      {o.kind === 'exit' ? 'FYERS exit order' : 'Placed in FYERS'}</span></td>
                    <td className="num"><div className="row" style={{ gap: 6, justifyContent: 'flex-end', flexWrap: 'nowrap' }}>
                      <button className="btn" onClick={() => setChartFor(o)}>Chart</button>
                      {o.editable && <button className="btn" disabled={cancelling === o.id} onClick={() => cancelFyers(o)}>{cancelling === o.id ? 'Cancelling…' : 'Cancel'}</button>}</div></td></tr>
                ) : (
                  <tr key={o.id}><td className="sym-cell">{bare(o.symbol)}<Learned o={o} from=" (if it fills)" /></td>
                    <td><SourceTag src={o.source} /></td>
                    <td className={o.side === 'LONG' ? 'up' : 'down'}>{label(o.side)}</td>
                    <EditLevelCell o={o} field="qty" onSaved={onTargetSaved} />
                    <EditLevelCell o={o} field="entry" onSaved={onTargetSaved} />
                    <td className="num">{o.ltp != null ? fmt(o.ltp) : '—'}</td>
                    <EditLevelCell o={o} field="stop" onSaved={onTargetSaved} />
                    <EditLevelCell o={o} field="target" onSaved={onTargetSaved} />
                    <td><span className="chip WATCH">{o.mode === 'live' ? 'Live · working' : 'Paper · working'}</span></td>
                    <td className="num"><div className="row" style={{ gap: 6, justifyContent: 'flex-end', flexWrap: 'nowrap' }}>
                      <button className="btn" onClick={() => setChartFor(o)}>Chart</button>
                      <button className="btn" onClick={() => cancel(o.id)}>Cancel</button></div></td></tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      <div className="panel" style={{ marginBottom: 16 }}>
        <div className="panel-h"><h2>Open positions</h2>
          <span className="hint">Filled · P&L updates live</span><span className="spring" />
          {positions.length > 0 && <button className="btn danger" onClick={closeAll} disabled={closingAll}
            style={{ marginRight: 8 }}>{closingAll ? 'Closing…' : `Close all (${positions.length})`}</button>}
          <button className="btn primary" onClick={() => setPlace(true)}>+ New order</button></div>
        {closeErr && <div className="hint" role="alert" style={{ color: 'var(--red, #d33)', padding: '6px 14px' }}>{closeErr}</div>}
        <div className="tbl-wrap" style={{ maxHeight: 'none' }}>
          <table>
            <thead><tr><th>Symbol</th><th>Via</th><th>Side</th><th className="num">Qty</th><th className="num">Fill</th>
              <th className="num">LTP</th><th className="num">Stop</th><th className="num">Target</th><th className="num">Running P&L</th><th></th></tr></thead>
            <tbody>
              {positions.length ? positions.map(o => (
                <tr key={o.id} className={hotPos.has(o.id) ? 'row-new' : undefined}><td className="sym-cell">{bare(o.symbol)}<Learned o={o} from=" from here" /></td>
                  <td><SourceTag src={o.source} />{o.source !== 'fyers' && (o.note || '').includes('FYERS-PLACED QTY') &&
                    <span title="Includes shares you added in the FYERS app; the stop and target cover all of them"
                      style={{ marginLeft: 4, fontSize: 10, fontWeight: 700, color: '#c39bff' }}>+FYERS</span>}</td>
                  <td className={o.side === 'LONG' ? 'up' : 'down'}>{label(o.side)}</td>
                  <td className="num">{o.qty}</td><td className="num">{fmt(o.fill_price != null ? o.fill_price : o.entry)}</td>
                  <td className="num">{o.ltp != null ? fmt(o.ltp) : '—'}</td>
                  <EditLevelCell o={o} field="stop" onSaved={onTargetSaved} /><EditLevelCell o={o} field="target" onSaved={onTargetSaved} />
                  <td className={'num ' + (o.unrealized != null ? (o.unrealized >= 0 ? 'up' : 'down') : '')}>{o.unrealized != null ? money(o.unrealized) : '—'}</td>
                  <td className="num"><div className="row" style={{ gap: 6, justifyContent: 'flex-end', flexWrap: 'nowrap' }}>
                    <button className="btn" onClick={() => setChartFor(o)}>Chart</button>
                    <button className="btn danger" disabled={!!o.closing} title={o.closing ? 'Exit order sent; waiting for the broker fill' : ''} onClick={() => close(o.id)}>{o.closing ? 'Closing…' : 'Close'}</button></div></td></tr>
              )) : <tr><td colSpan="10"><div className="empty">No open positions. Place an order or act on a radar signal.</div></td></tr>}
            </tbody>
          </table>
        </div>
      </div>

      <div className="panel">
        <div className="panel-h"><h2>Order history</h2><span className="spring" />
          <a className="btn" href={'/api/audit.csv?mode=' + mode} title={`Exports this view only (${pnl.sim ? 'practice' : mode === 'live' ? 'actual' : 'paper'} trades); each row names its book.`}>Export CSV</a></div>
        <div className="filterbar">
          <SearchInput value={f.q} onChange={v => { setPage(1); setF({ ...f, q: v }) }} placeholder="Search symbol…" />
          <Select value={f.side} onChange={v => { setPage(1); setF({ ...f, side: v }) }} options={[
            { value: '', label: 'Any side' }, { value: 'LONG', label: 'Long' }, { value: 'SHORT', label: 'Short' }]} />
          <Select value={f.status} onChange={v => { setPage(1); setF({ ...f, status: v }) }} options={[
            { value: '', label: 'All statuses' }, { value: 'pending', label: 'Working' },
            { value: 'open', label: 'Open' }, { value: 'closed', label: 'Closed' },
            { value: 'cancelled', label: 'Cancelled' }, { value: 'rejected', label: 'Rejected' }]} />
          <Select value={sort} onChange={v => { setPage(1); setSort(v) }} width={170} options={[
            { value: 'time', label: 'Placed (newest)' }, { value: 'time_asc', label: 'Placed (oldest)' },
            { value: 'exit', label: 'Exit (newest)' }, { value: 'exit_asc', label: 'Exit (oldest)' },
            { value: 'pnl', label: 'P&L' }, { value: 'rr', label: 'R multiple' }]} />
          <span className="spring" /><span className="hint">{orders.total} orders</span>
        </div>
        <div className="tbl-wrap">
          <table>
            <thead><tr><th>Placed</th><th>Exit</th><th>Symbol</th><th>Via</th><th>Side</th><th className="num">Qty</th>
              <th className="num">Entry → Exit</th><th className="num" title="Stop-loss as originally set">Stop</th>
              <th className="num">Target</th><th>Status</th>
              <th className="num" title="Realised P&L before trading costs">Gross</th>
              <th className="num" title={mode === 'live' && !pnl.sim
                ? "ESTIMATED brokerage + statutory charges for the trade (marked est.). FYERS reports no charges per trade; its actual charges for the whole day are the day figure above."
                : "Brokerage + statutory charges modelled for a real FYERS intraday round-trip"}>{mode === 'live' && !pnl.sim ? 'Est. charges' : 'Charges'}</th>
              <th className="num" title={mode === 'live' && !pnl.sim
                ? "Gross less the ESTIMATED charges (marked est.) — not FYERS's figure. FYERS's actual net for the day is the day figure above."
                : "P&L after the modelled costs — what a live trade would have netted"}>{mode === 'live' && !pnl.sim ? 'Est. net' : 'Net P&L'}</th>
              <th className="num">R</th></tr></thead>
            <tbody>
              {orders.items.map(o => (
                <tr key={o.id} className={hotOrders.has(o.id) ? 'row-new' : undefined}><td className="dim">{fmtDateTime(o.created_at)}</td>
                  <td className="dim">{o.closed_at ? fmtDateTime(o.closed_at) : '—'}</td>
                  <td className="sym-cell">{bare(o.symbol)}<Learned o={o} history /></td>
                  <td><SourceTag src={o.source} /></td>
                  <td className={o.side === 'LONG' ? 'up' : 'down'}>{label(o.side)}</td>
                  <td className="num">{o.qty}</td>
                  <td className="num">{fmt(o.fill_price != null ? o.fill_price : o.entry)} → {o.exit_price != null ? fmt(o.exit_price) : '—'}</td>
                  <td className="num">{fmt(o.init_stop != null ? o.init_stop : o.stop)}</td>
                  <td className="num">{fmt(o.target)}</td>
                  <td><span className={'chip ' + statusChip(o)} title={o.exit_reason ? 'exit: ' + o.exit_reason : undefined}>{statusLabel(o.status)}</span></td>
                  <td className="num dim">{o.gross_pnl != null ? money(o.gross_pnl) : '—'}</td>
                  <td className="num down">{o.charges ? money(-o.charges)
                    : o.charges_est != null ? <span title="Estimated: FYERS reports no charges per trade">{money(-o.charges_est)}</span>
                    : (o.status === 'closed' && o.mode !== 'live' ? '₹0' : '—')}</td>
                  {o.net_est != null
                    ? <td className={'num ' + (o.net_est >= 0 ? 'up' : 'down')} title="Estimated: gross less estimated charges">{money(o.net_est)}</td>
                    : <td className={'num ' + (o.pnl >= 0 ? 'up' : 'down')}>{o.pnl != null ? money(o.pnl) : '—'}</td>}
                  <td className={'num ' + ((o.result_r || 0) >= 0 ? 'up' : 'down')}>{o.result_r != null ? o.result_r + 'R' : '—'}</td></tr>
              ))}
              {!orders.items.length && <tr><td colSpan="14"><div className="empty">{f.q || f.side || f.status ? 'No orders match these filters.' : 'No orders yet.'}</div></td></tr>}
            </tbody>
          </table>
        </div>
        {pages > 1 && <Pager page={orders.page} pages={pages} onPage={setPage} />}
      </div>

      {place && <PlaceOrder onClose={() => setPlace(false)} onDone={afterPlace} />}
      {chartFor && <Chart symbol={chartFor.symbol} levels={orderLevels(chartFor)}
        day={istDay(chartFor.filled_at || chartFor.created_at)} onClose={() => setChartFor(null)} />}
    </div>
  )
}

// Editable level cell on an open position — a dedicated CTA to CHANGE the stop or the target (separate
// from Close, which exits at CMP). Saving POSTs the new value; the auto-exit then uses it.
function EditLevelCell({ o, field, onSaved, base, hint }) {
  const isQty = field === 'qty'
  const [editing, setEditing] = useState(false)
  const [val, setVal] = useState(o[field] != null ? String(o[field]) : '')
  const [err, setErr] = useState('')
  const show = (v) => (v == null ? '—' : (isQty ? v : fmt(v)))
  const save = async () => {
    try {
      await api(`${base || '/api/orders/' + o.id}/${field}`, { method: 'POST',
        body: { [field]: isQty ? Math.round(Number(val)) : Number(val) } })
      setErr(''); setEditing(false); onSaved && onSaved()
    } catch (e) { setErr(e.message || 'Error') }
  }
  if (!editing) {
    return (
      <td className="num">
        <span title={hint} className={hint ? 'dim' : undefined}>{show(o[field])}</span>{' '}
        <button className="btn" title={'Change ' + field} style={{ padding: '2px 6px', fontSize: 11 }}
          onClick={() => { setVal(o[field] != null ? String(o[field]) : ''); setEditing(true) }}>✎</button>
      </td>
    )
  }
  return (
    <td className="num">
      <div style={{ display: 'flex', gap: 4, alignItems: 'center', justifyContent: 'flex-end' }}>
        <input value={val} autoFocus onChange={e => setVal(e.target.value.replace(isQty ? /[^\d]/g : /[^\d.]/g, ''))}
          style={{ width: 62, textAlign: 'right', padding: '3px 5px' }} />
        <button className="btn primary" style={{ padding: '3px 7px' }} onClick={save}>✓</button>
        <button className="btn" style={{ padding: '3px 7px' }}
          onClick={() => { setEditing(false); setErr('') }}>✕</button>
      </div>
      {err && <div className="err-txt cell-err">{err}</div>}
    </td>
  )
}

const statusLabel = (s) => ({ pending: 'Working', open: 'Open', closed: 'Closed',
  cancelled: 'Cancelled', rejected: 'Rejected' }[s] || s)

// Which strategy placed this order (Order.source). Lets you tell SMC vs ORB vs your own trades apart.
const SOURCE_META = {
  auto_smc: { lbl: 'SMC', color: '#8fb6ff', tip: 'Auto-traded by the SMC strategy' },
  auto: { lbl: 'ORB', color: '#e9c46a', tip: 'Auto-traded by the ORB radar' },
  signal: { lbl: 'Signal', color: '#48d3a4', tip: 'You placed this from a radar signal' },
  manual: { lbl: 'Manual', color: '#93a0b6', tip: 'You placed this manually' },
  fyers: { lbl: 'FYERS', color: '#c39bff', tip: 'Placed directly in the FYERS app; managed by the platform (stop, square-off, loss limit)' },
}
const SourceTag = ({ src }) => {
  const m = SOURCE_META[src] || SOURCE_META.manual
  return <span title={m.tip} style={{ padding: '2px 7px', borderRadius: 6, fontSize: 11, fontWeight: 700,
    color: m.color, background: m.color + '22', border: `1px solid ${m.color}44`, whiteSpace: 'nowrap' }}>{m.lbl}</span>
}
function statusChip(o) {
  if (o.status === 'closed') return (o.pnl >= 0 ? 'CONFIRMED' : 'FAILED')
  if (o.status === 'open') return 'READY'
  if (o.status === 'cancelled' || o.status === 'rejected') return 'STALE'
  return 'WATCH'  // pending / working
}

// Module-level so its identity is stable across PlaceOrder re-renders — otherwise React remounts the
// <input> on every keystroke and the field loses focus (the bug this fixes).
function NumField({ lbl, ph, value, bad, onChange, onBlur }) {
  return (
    <div className="field" style={{ flex: 1 }}>
      <label>{lbl}</label>
      <input inputMode="decimal" className={bad ? 'input-bad' : ''} value={value}
        onChange={e => onChange(e.target.value.replace(/[^\d.]/g, ''))} onBlur={onBlur} placeholder={ph} />
      {typeof bad === 'string' && bad && <div className="err-txt">{bad}</div>}
    </div>
  )
}

// The manual kill switch (the user's own `trading_halted` setting, also on My settings): stops NEW trades only.
// `globalHalt` = the administrator's halt (`trading_halted_global`), which stops everyone whatever the own switch says.
function useTradingHalt() {
  const [halted, setHalted] = useState(null)
  const [globalHalt, setGlobalHalt] = useState(false)
  const [loadErr, setLoadErr] = useState('')
  const load = () => api('/api/settings').then(r => { setHalted(!!r.trading_halted); setGlobalHalt(!!r.trading_halted_global); setLoadErr('') })
    .catch(e => setLoadErr(e.message || 'could not load'))
  useEffect(() => { load(); const t = setInterval(load, 30000); return () => clearInterval(t) }, [])
  return { halted, setHalted, globalHalt, setGlobalHalt, loadErr, reload: load }
}

function TradingSwitch({ halted, setHalted, globalHalt, setGlobalHalt, loadErr, reload }) {
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  if (halted === null) return loadErr ? (
    <div className="banner err" style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 12 }}>
      <span style={{ flex: 1 }}>Could not load the trading switch ({loadErr}). You can also stop trading from My settings.</span>
      <button className="btn" onClick={reload}>Retry</button>
    </div>) : null
  const flip = async () => {
    setBusy(true); setErr('')
    try {
      const r = await api('/api/settings', { method: 'PATCH', body: { trading_halted: !halted } })
      setHalted(r && r.trading_halted != null ? !!r.trading_halted : !halted)
      if (r && r.trading_halted_global != null) setGlobalHalt(!!r.trading_halted_global)
    } catch (e) { setErr(e.message) } finally { setBusy(false) }
  }
  if (globalHalt) return (
    <div className="banner err" style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 12 }}>
      <span style={{ flex: 1 }}><b>Trading is halted by the administrator</b> for all accounts. The app opens no new
        trades; open positions keep their stops and are squared off as usual.</span>
      <button className="btn primary" disabled title="Only the administrator can lift this halt">Resume trading</button>
    </div>
  )
  return (
    <div className={'banner ' + (halted ? 'err' : 'ok')} style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 12 }}>
      <span style={{ flex: 1 }}>{halted
        ? <><b>Trading is STOPPED.</b> The app opens no new trades: no auto entries, no Confirm, and live orders from this page are refused. Open positions keep their stops and are squared off as usual.</>
        : <><b>Your trading switch is on.</b> Stop it any time: open positions stay protected. (The daily loss limit and
          the other safety limits can still pause new trades on their own.)</>}
        {err && <span className="err-txt"> {err}</span>}</span>
      <button className={'btn ' + (halted ? 'primary' : 'danger')} disabled={busy} onClick={flip}>
        {busy ? '…' : halted ? 'Resume trading' : 'Stop trading'}</button>
    </div>
  )
}

export function PlaceOrder({ preset, onClose, onDone }) {
  const [o, setO] = useState({ symbol: preset?.symbol || '', side: preset?.side || 'LONG',
    qty: preset?.qty ? String(preset.qty) : '', entry: preset?.entry != null ? String(preset.entry) : '',
    stop: preset?.stop != null ? String(preset.stop) : '', target: preset?.target != null ? String(preset.target) : '' })
  const [touched, setTouched] = useState({})
  // Suggested stop (the platform's default-stop rule): filled in from the entry until the user types their own stop.
  const [stopAuto, setStopAuto] = useState(!(preset && preset.stop != null))
  const [stopHow, setStopHow] = useState('')
  const [mode, setMode] = useState('paper')   // read-only; set at household level by the admin
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  useEffect(() => { api('/api/me').then(m => setMode(m?.sim_enabled ? 'paper' : (m?.trading_mode || 'paper'))).catch(() => {}) }, [])
  const set = (k, v) => setO(prev => ({ ...prev, [k]: v }))
  const mark = (k) => setTouched(prev => ({ ...prev, [k]: true }))
  useEffect(() => {
    if (!stopAuto) return
    // The stock, side or entry changed: the old suggestion no longer applies - clear it at once, so a stale stop (e.g.
    // a long's stop after switching to short) can never be submitted while the new one is on its way.
    set('stop', ''); setStopHow('')
    const e = Number(o.entry)
    if (!o.symbol.trim() || !(e > 0)) return
    let live = true
    const t = setTimeout(() => {
      api('/api/stop-suggestion?' + new URLSearchParams({ symbol: o.symbol, side: o.side, entry: String(e) }))
        .then(r => { if (!live) return; if (r && r.stop) { set('stop', String(r.stop)); setStopHow(r.how || '') } else setStopAuto(false) })
        .catch(() => { if (live) { setStopHow(''); setStopAuto(false) } })   // no suggestion: the user types the stop
    }, 300)
    return () => { live = false; clearTimeout(t) }
  }, [o.symbol, o.side, o.entry, stopAuto])

  const isNum = (v) => v !== '' && !isNaN(Number(v))
  const errs = {
    symbol: !o.symbol.trim() ? 'Pick a stock' : '',
    qty: !isNum(o.qty) ? 'Enter a number' : Number(o.qty) <= 0 || !Number.isInteger(Number(o.qty)) ? 'Whole number > 0' : '',
    entry: !isNum(o.entry) ? 'Enter a price' : Number(o.entry) <= 0 ? 'Must be > 0' : '',
    stop: o.stop !== '' && (!isNum(o.stop) || Number(o.stop) <= 0) ? 'Must be a price > 0' : '',
    target: o.target !== '' && (!isNum(o.target) || Number(o.target) <= 0) ? 'Must be a price > 0' : '',
  }
  // Which side of the entry the stop and target must be on - checked whether or not a target is entered.
  const eN = Number(o.entry), long = o.side === 'LONG'
  const sideErr = {
    stop: isNum(o.stop) && eN > 0 && Number(o.stop) > 0 && (long ? Number(o.stop) >= eN : Number(o.stop) <= eN)
      ? `The stop must be ${long ? 'below' : 'above'} the entry for a ${long ? 'long' : 'short'}.` : '',
    target: isNum(o.target) && eN > 0 && Number(o.target) > 0 && (long ? Number(o.target) <= eN : Number(o.target) >= eN)
      ? `The target must be ${long ? 'above' : 'below'} the entry for a ${long ? 'long' : 'short'}.` : '',
  }
  const live = mode === 'live'
  // The suggested stop is on its way (auto-fill on, stock + entry set, stop still empty): wait for it rather than send
  // an order without one. A live order always needs a stop.
  const stopPending = stopAuto && o.stop === '' && !!o.symbol.trim() && eN > 0
  const valid = !errs.symbol && !errs.qty && !errs.entry && !errs.stop && !errs.target && !sideErr.stop && !sideErr.target
    && !stopPending && !(live && o.stop === '')

  const submit = async () => {
    setTouched({ symbol: 1, qty: 1, entry: 1, stop: 1, target: 1 })
    if (!valid) return
    setBusy(true)
    try { await api('/api/orders', { method: 'POST', body: { ...o, source: preset ? 'signal' : 'manual' } }); onDone() }
    catch (e) { setErr(e.message) } finally { setBusy(false) }
  }

  const tb = (k) => touched[k] && errs[k]
  return (
    <div className="scrim" onClick={onClose}>
      <div className="modal" onClick={e => e.stopPropagation()}>
        <div className="panel-h"><h2>Place order</h2>
          <span className={'chip ' + (live ? 'SHORT' : 'READY')}>{live ? 'LIVE' : 'Paper'}</span>
          <span className="spring" /><button className="btn" onClick={onClose}>Close</button></div>
        <div className="panel-b">
          {err && <div className="banner err">{err}</div>}
          <div className="field"><label>Stock</label>
            <SymbolSearch value={o.symbol} onPick={v => { set('symbol', v); mark('symbol') }} />
            {tb('symbol') && <div className="err-txt">{errs.symbol}</div>}</div>
          <div className="row">
            <div className="field" style={{ flex: 1 }}><label>Side</label>
              <Select value={o.side} onChange={v => set('side', v)} options={[{ value: 'LONG', label: 'Long' }, { value: 'SHORT', label: 'Short' }]} /></div>
            <NumField lbl="Quantity" ph="e.g. 100" value={o.qty} bad={tb('qty')} onChange={v => set('qty', v)} onBlur={() => mark('qty')} />
          </div>
          <div className="row">
            <NumField lbl="Entry" ph="price" value={o.entry} bad={tb('entry')} onChange={v => set('entry', v)} onBlur={() => mark('entry')} />
            <NumField lbl="Stop" ph={stopPending ? 'suggesting…' : 'price'} value={o.stop} bad={tb('stop') || !!sideErr.stop} onChange={v => { setStopAuto(false); set('stop', v) }} onBlur={() => mark('stop')} />
            <NumField lbl="Target" ph="price" value={o.target} bad={tb('target')} onChange={v => set('target', v)} onBlur={() => mark('target')} />
          </div>
          {sideErr.stop && <p className="err-txt" style={{ marginTop: -4 }}>{sideErr.stop}</p>}
          {live && !stopAuto && o.stop === '' && <p className="err-txt" style={{ marginTop: -4 }}>Enter a stop: a live order needs one.</p>}
          {sideErr.target && <p className="err-txt" style={{ marginTop: -4 }}>{sideErr.target}</p>}
          {(() => {   // reward-to-risk of what is entered (the target never moves the stop)
            const e = Number(o.entry), st = Number(o.stop), t = Number(o.target)
            if (!(e > 0 && st > 0 && t > 0)) return null
            const risk = long ? e - st : st - e, reward = long ? t - e : e - t
            if (!(risk > 0) || !(reward > 0)) return null
            return <p className="note" style={{ marginTop: -4 }}>Reward-to-risk <b>{(reward / risk).toFixed(2)} : 1</b> (before charges).</p>
          })()}
          {stopAuto && stopHow
            ? <p className="note" style={{ marginTop: -4 }}>Stop suggested: {stopHow} from the entry. Type your own to override.</p>
            : !stopAuto && !(preset && preset.stop != null) &&
              <p className="note" style={{ marginTop: -4 }}><a href="#" onClick={e => { e.preventDefault(); setStopHow(''); setStopAuto(true) }}>Use the suggested stop</a></p>}
          {live
            ? <div className="banner warn">⚠️ <strong>Live mode</strong> (set by your admin) — this places a <strong>real order on your broker</strong>. Needs today's broker login. Risk and position size are checked against your intraday capital (your FYERS cash this morning, less the swing share); the cost must also fit your FYERS available balance.</div>
            : <div className="banner">📝 <strong>Paper mode</strong> (set by your admin) — simulated against the live feed. Fills, exits and P&L are tracked, no real money.</div>}
          <button className={'btn btn-lg ' + (live ? 'good' : 'primary')} style={{ width: '100%', justifyContent: 'center', marginTop: 4 }}
            disabled={busy || !valid} onClick={submit}>{busy ? 'Placing…' : (live ? 'Place LIVE order' : 'Place paper order')}</button>
          <p className="note">An admin sets your paper/live mode on the Team page.</p>
        </div>
      </div>
    </div>
  )
}

export function SymbolSearch({ value, onPick }) {
  const [q, setQ] = useState(value || '')
  const [opts, setOpts] = useState([])
  const [open, setOpen] = useState(false)
  const ref = useRef(null)
  useEffect(() => { setQ(value || '') }, [value])
  useEffect(() => {
    const close = (e) => { if (ref.current && !ref.current.contains(e.target)) setOpen(false) }
    // Capture phase: a modal stops click propagation, which kept this list open over the form's other fields.
    document.addEventListener('click', close, true); return () => document.removeEventListener('click', close, true)
  }, [])
  useEffect(() => {
    if (!q || q.length < 2) { setOpts([]); return }
    const t = setTimeout(async () => {
      const r = await api('/api/symbols?q=' + encodeURIComponent(q)).catch(() => ({ items: [] }))
      setOpts(r.items || [])
    }, 200)
    return () => clearTimeout(t)
  }, [q])
  return (
    <div style={{ position: 'relative' }} ref={ref}>
      <input value={q} placeholder="Search by name or symbol…" onFocus={() => setOpen(true)}
        onChange={e => { setQ(e.target.value); setOpen(true); onPick(e.target.value) }} />
      {open && opts.length > 0 && (
        <div className="sel-menu" style={{ left: 0, right: 0 }}>
          {opts.map(s => (
            <button type="button" key={s.symbol} className="sel-opt"
              onClick={() => { onPick(s.symbol); setQ(s.symbol); setOpen(false) }}>{s.name}
              <span className="faint" style={{ marginLeft: 8 }}>{s.symbol}</span></button>
          ))}
        </div>
      )}
    </div>
  )
}
