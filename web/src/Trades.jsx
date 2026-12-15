import React, { useEffect, useRef, useState } from 'react'
import { api, fmt, bare, fmtDateTime } from './api.js'
import { Pager } from './Watchlist.jsx'
import { Select, SearchInput, label, useNewRowHighlight } from './ui.jsx'
import { useViewMode } from './viewmode.js'
import { useStream } from './stream.js'
import Chart from './Chart.jsx'

const money = (x) => (x == null ? '—' : (x < 0 ? '-₹' : '₹') + Math.abs(Math.round(x)).toLocaleString('en-IN'))
// Price-vs-your-levels view for a working/open order: entry (or fill), stop, target.
const orderLevels = (o) => ({ entry: o.fill_price != null ? o.fill_price : o.entry, stop: o.stop, target: o.target })
// The session an order belongs to (IST date), so the chart of an older trade shows THAT day, not today.
const istDay = (iso) => {
  if (!iso) return ''
  const d = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : iso + 'Z')
  return isNaN(d) ? '' : d.toLocaleDateString('en-CA', { timeZone: 'Asia/Kolkata' })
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

  const mode = useViewMode()   // global Paper/Actual toggle — scopes every number on this page
  // Self-updating via SSE push (/api/stream?channel=trades): running P&L and auto fills/closes show up on
  // their own. applySnap renders one consolidated {pnl, positions, working} snapshot.
  const applySnap = (snap) => {
    if (snap.pnl) setPnl(snap.pnl)
    const items = (snap.positions && snap.positions.items) || []
    setPositions(items)
    if (snap.working) setWorking(snap.working.items || [])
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
  }
  const loadOrders = async () => {
    const p = new URLSearchParams({ ...f, sort, mode, page, page_size: 10 })
    setOrders(await api('/api/orders?' + p.toString()))
  }
  loadOrdersRef.current = loadOrders
  const [awaiting, setAwaiting] = useState([])
  const [awaitMsg, setAwaitMsg] = useState('')   // stale-ticket / funds / cap errors from confirm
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
  const cancel = async (id) => { await api(`/api/orders/${id}/cancel`, { method: 'POST' }); refreshLive(); loadOrders() }
  // Semi mode: the engine prepared these (awaiting); the user fires or drops them.
  const confirmOrder = async (id) => {
    try { setAwaitMsg(''); await api(`/api/orders/${id}/confirm`, { method: 'POST' }); loadAwaiting(); refreshLive(); loadOrders() }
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
      {pnl.broker_pnl && (
        <div className="banner ok" style={{ marginBottom: 12 }}>
          <b>Broker (FYERS) P&L</b> — realised {money(pnl.broker_pnl.realized)} · unrealised {money(pnl.broker_pnl.unrealized)} ·
          total <b>{money(pnl.broker_pnl.total)}</b> <span className="dim">(your intraday positions at the broker; swing delivery holdings are not included)</span>
        </div>
      )}
      <div className="kpis k5">
        <div className="kpi"><div className="label">Realised P&L</div><div className="val" style={{ color: pnl.realised >= 0 ? 'var(--long-ink)' : 'var(--short-ink)' }}>{money(pnl.realised)}</div><div className="sub">booked · ended sessions</div></div>
        <div className="kpi live"><div className="label">Gross P&L <span className="livedot" /></div><div className="val" style={{ color: (pnl.running_pnl_gross ?? pnl.running_pnl) >= 0 ? 'var(--long-ink)' : 'var(--short-ink)' }}>{money(pnl.running_pnl_gross ?? pnl.running_pnl)}</div><div className="sub">{pnl.sim ? 'practice' : 'this session'} · before charges</div></div>
        <div className="kpi live"><div className="label">Net P&L <span className="livedot" /></div><div className="val" style={{ color: (pnl.running_pnl_net ?? pnl.running_pnl) >= 0 ? 'var(--long-ink)' : 'var(--short-ink)' }}>{money(pnl.running_pnl_net ?? pnl.running_pnl)}</div><div className="sub">{pnl.open} open · after charges</div></div>
        <div className="kpi accent"><div className="label">Win rate</div><div className="val">{pnl.win_rate}%</div><div className="sub">{pnl.wins} winners</div></div>
        <div className="kpi"><div className="label">Working</div><div className="val">{pnl.working}</div><div className="sub">orders not yet filled</div></div>
      </div>
      {pnl.capital && (
        <div className="capbar" title="Margin is what the broker would block for each auto trade. A new auto trade is opened only if its margin fits in the free amount.">
          <div className="capbar-top">
            <span><b>{money(pnl.capital.free)}</b> free for new trades today</span>
            <span className="muted">{money(pnl.capital.used)} in use of {money(pnl.capital.capital)} intraday capital
              {pnl.capital.max_positions ? ` · ${pnl.capital.positions} of ${pnl.capital.max_positions} positions` : ''}</span>
          </div>
          <div className="capbar-acct muted">
            Account {money(pnl.capital.account_total)} ({pnl.capital.source === 'fyers' ? 'FYERS, this morning' : 'paper'})
            {pnl.capital.swing_share_pct > 0
              ? ` · swing share ${pnl.capital.swing_share_pct}%: target ${money(pnl.capital.swing_target)}, held ${money(pnl.capital.swing_value)}, cash kept for swing ${money(pnl.capital.swing_reserved)}`
              : ' · no swing share: all of it is intraday capital'}
          </div>
          <div className="capbar-track"><div className="capbar-fill" style={{ width: Math.min(100, 100 * pnl.capital.used / (pnl.capital.capital || 1)) + '%' }} /></div>
        </div>
      )}

      {awaiting.length > 0 && (
        <div className="panel" style={{ marginBottom: 16 }}>
          <div className="panel-h"><h2>Awaiting your confirmation</h2>
            <span className="hint">Semi mode — the engine prepared these. Confirm to fire, Skip to drop.</span></div>
          {awaitMsg && <div className="banner err" style={{ margin: '0 0 12px' }}>{awaitMsg}</div>}
          <div className="tbl-wrap" style={{ maxHeight: 'none' }}>
            <table>
              <thead><tr><th>Symbol</th><th>Side</th><th className="num">Qty</th><th className="num">Entry</th>
                <th className="num">Stop</th><th className="num">Target</th><th></th></tr></thead>
              <tbody>
                {awaiting.map(o => <tr key={o.id}>
                  <td>{o.symbol}</td><td><span className={'chip ' + (o.side === 'LONG' ? 'CONFIRMED' : 'SHORT')}>{o.side}</span></td>
                  <td className="num">{o.qty}</td><td className="num">{o.entry}</td>
                  <td className="num">{o.stop}</td><td className="num">{o.target ?? '—'}</td>
                  <td><div style={{ display: 'flex', gap: 6, justifyContent: 'flex-end' }}>
                    <button className="btn primary" onClick={() => confirmOrder(o.id)}>Confirm</button>
                    <button className="btn" onClick={() => skipOrder(o.id)}>Skip</button></div></td>
                </tr>)}
              </tbody>
            </table>
          </div>
        </div>
      )}
      {working.length > 0 && (
        <div className="panel" style={{ marginBottom: 16 }}>
          <div className="panel-h"><h2>Working orders</h2>
            <span className="hint">Not filled yet — waiting for your entry. Cancel any time.</span></div>
          <div className="tbl-wrap" style={{ maxHeight: 'none' }}>
            <table>
              <thead><tr><th>Symbol</th><th>Via</th><th>Side</th><th className="num">Qty</th><th className="num">Entry</th>
                <th className="num">CMP</th><th className="num">Stop</th><th className="num">Target</th><th>Mode</th><th></th></tr></thead>
              <tbody>
                {working.map(o => (
                  <tr key={o.id}><td className="sym-cell">{bare(o.symbol)}</td>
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
                <tr key={o.id} className={hotPos.has(o.id) ? 'row-new' : undefined}><td className="sym-cell">{bare(o.symbol)}</td>
                  <td><SourceTag src={o.source} /></td>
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
          <a className="btn" href="/api/audit.csv">Export CSV</a></div>
        <div className="filterbar">
          <SearchInput value={f.q} onChange={v => { setPage(1); setF({ ...f, q: v }) }} placeholder="Search symbol…" />
          <Select value={f.side} onChange={v => { setPage(1); setF({ ...f, side: v }) }} options={[
            { value: '', label: 'Any side' }, { value: 'LONG', label: 'Long' }, { value: 'SHORT', label: 'Short' }]} />
          <Select value={f.status} onChange={v => { setPage(1); setF({ ...f, status: v }) }} options={[
            { value: '', label: 'All statuses' }, { value: 'pending', label: 'Working' },
            { value: 'open', label: 'Open' }, { value: 'closed', label: 'Closed' },
            { value: 'cancelled', label: 'Cancelled' }]} />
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
              <th className="num" title="Brokerage + statutory charges modelled for a real FYERS intraday round-trip">Charges</th>
              <th className="num" title="P&L after costs — what a live trade would have netted">Net P&L</th>
              <th className="num">R</th></tr></thead>
            <tbody>
              {orders.items.map(o => (
                <tr key={o.id} className={hotOrders.has(o.id) ? 'row-new' : undefined}><td className="dim">{fmtDateTime(o.created_at)}</td>
                  <td className="dim">{o.closed_at ? fmtDateTime(o.closed_at) : '—'}</td>
                  <td className="sym-cell">{bare(o.symbol)}</td>
                  <td><SourceTag src={o.source} /></td>
                  <td className={o.side === 'LONG' ? 'up' : 'down'}>{label(o.side)}</td>
                  <td className="num">{o.qty}</td>
                  <td className="num">{fmt(o.fill_price != null ? o.fill_price : o.entry)} → {o.exit_price != null ? fmt(o.exit_price) : '—'}</td>
                  <td className="num">{fmt(o.init_stop != null ? o.init_stop : o.stop)}</td>
                  <td className="num">{fmt(o.target)}</td>
                  <td><span className={'chip ' + statusChip(o)} title={o.exit_reason ? 'exit: ' + o.exit_reason : undefined}>{statusLabel(o.status)}</span></td>
                  <td className="num dim">{o.gross_pnl != null ? money(o.gross_pnl) : '—'}</td>
                  <td className="num down">{o.charges ? money(-o.charges) : (o.status === 'closed' && o.mode !== 'live' ? '₹0' : '—')}</td>
                  <td className={'num ' + (o.pnl >= 0 ? 'up' : 'down')}>{o.pnl != null ? money(o.pnl) : '—'}</td>
                  <td className={'num ' + ((o.result_r || 0) >= 0 ? 'up' : 'down')}>{o.result_r != null ? o.result_r + 'R' : '—'}</td></tr>
              ))}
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
function EditLevelCell({ o, field, onSaved }) {
  const isQty = field === 'qty'
  const [editing, setEditing] = useState(false)
  const [val, setVal] = useState(o[field] != null ? String(o[field]) : '')
  const [err, setErr] = useState('')
  const show = (v) => (v == null ? '—' : (isQty ? v : fmt(v)))
  const save = async () => {
    try {
      await api(`/api/orders/${o.id}/${field}`, { method: 'POST',
        body: { [field]: isQty ? Math.round(Number(val)) : Number(val) } })
      setErr(''); setEditing(false); onSaved && onSaved()
    } catch (e) { setErr(e.message || 'Error') }
  }
  if (!editing) {
    return (
      <td className="num">
        <span>{show(o[field])}</span>{' '}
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
      {err && <div className="err-txt" style={{ fontSize: 10, textAlign: 'right' }}>{err}</div>}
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
      {bad && <div className="err-txt">{bad}</div>}
    </div>
  )
}

export function PlaceOrder({ preset, onClose, onDone }) {
  const [o, setO] = useState({ symbol: preset?.symbol || '', side: preset?.side || 'LONG',
    qty: preset?.qty ? String(preset.qty) : '', entry: preset?.entry != null ? String(preset.entry) : '',
    stop: preset?.stop != null ? String(preset.stop) : '', target: preset?.target != null ? String(preset.target) : '' })
  const [touched, setTouched] = useState({})
  const [mode, setMode] = useState('paper')   // read-only; set at household level by the admin
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  useEffect(() => { api('/api/me').then(m => setMode(m?.sim_enabled ? 'paper' : (m?.trading_mode || 'paper'))).catch(() => {}) }, [])
  const set = (k, v) => setO(prev => ({ ...prev, [k]: v }))
  const mark = (k) => setTouched(prev => ({ ...prev, [k]: true }))

  const isNum = (v) => v !== '' && !isNaN(Number(v))
  const errs = {
    symbol: !o.symbol.trim() ? 'Pick a stock' : '',
    qty: !isNum(o.qty) ? 'Enter a number' : Number(o.qty) <= 0 || !Number.isInteger(Number(o.qty)) ? 'Whole number > 0' : '',
    entry: !isNum(o.entry) ? 'Enter a price' : Number(o.entry) <= 0 ? 'Must be > 0' : '',
    stop: o.stop !== '' && (!isNum(o.stop) || Number(o.stop) <= 0) ? 'Must be a price > 0' : '',
    target: o.target !== '' && (!isNum(o.target) || Number(o.target) <= 0) ? 'Must be a price > 0' : '',
  }
  const valid = !errs.symbol && !errs.qty && !errs.entry && !errs.stop && !errs.target
  const live = mode === 'live'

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
            <NumField lbl="Stop" ph="price" value={o.stop} bad={tb('stop')} onChange={v => set('stop', v)} onBlur={() => mark('stop')} />
            <NumField lbl="Target" ph="price" value={o.target} bad={tb('target')} onChange={v => set('target', v)} onBlur={() => mark('target')} />
          </div>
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
    document.addEventListener('click', close); return () => document.removeEventListener('click', close)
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
