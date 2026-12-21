import React, { useEffect, useRef, useState } from 'react'
import { createChart } from 'lightweight-charts'
import { Link } from 'react-router-dom'
import { api, bare, money } from './api.js'
import Chart from './Chart.jsx'
import { track } from './analytics.js'

// Swing momentum: a monthly list of the strongest liquid stocks and a PAPER model portfolio that follows it.
// The rule itself lives on the server (server/swing.py). A user's OWN swing orders (server/swing_orders.py)
// follow the model's rebalances only when they switch "Swing orders" on in My settings (semi or auto).
const pct = (v, d = 1) => (v == null ? '—' : (v > 0 ? '+' : '') + Number(v).toFixed(d) + '%')
const inr = money                      // rupees: 2 decimals everywhere
const tone = (v) => ({ color: v > 0 ? 'var(--long-ink)' : v < 0 ? 'var(--short-ink)' : undefined })

// ---- the user's own swing orders (stages 2-3) -------------------------------------------------------
const ST = {
  awaiting: ['Waiting for you', 'WATCH'], queued: ['Queued', 'READY'], placed: ['Sent to broker', 'READY'],
  filled: ['Filled', 'LONG'], rejected: ['Rejected', 'FAILED'], skipped: ['Skipped', ''], expired: ['Expired', 'EXPIRED'],
  cancelled: ['Cancelled', ''], unconfirmed: ['Not confirmed', 'FAILED'], advice: ['Advice', 'WATCH'],
}
const MODE_TXT = {
  manual: 'Off: you follow the model portfolio yourself; no orders are prepared.',
  advise: 'Manual: each rebalance is shown below as advice (what to sell and buy, how many, at about what price). Nothing is sent until you tap Place on a row; you may place fewer shares than advised. You can also adopt delivery trades you made yourself in FYERS today.',
  semi: 'Semi: at each rebalance your orders are prepared here and wait for your Confirm (until 15:00 on the fill day).',
  auto: 'Auto: at each rebalance your orders are placed for you.',
}
// row kinds by side code (server/swing_orders.py): rebalance BUY/SELL, adopted ABUY/ASEL, follow-up FSEL, split ADJL/ADJP
const SIDE = { BUY: ['BUY', 'LONG'], SELL: ['SELL', 'SHORT'], ABUY: ['BUY · adopted', 'LONG'], ASEL: ['SELL · adopted', 'SHORT'],
  FSEL: ['SELL · bonus rest', 'SHORT'], ADJL: ['Split/bonus', ''], ADJP: ['Split/bonus', ''] }
const qtyTxt = (q) => (Number.isInteger(q) ? q : Number(q).toFixed(2))
const px2 = (v) => (v == null ? '—' : Number(v).toLocaleString('en-IN', { maximumFractionDigits: 2 }))

function Holdings({ rows, title, hint }) {
  if (!rows?.length) return null
  return (
    <>
      <h3 style={{ margin: '16px 0 8px', fontSize: 13, opacity: 0.75 }}>{title} <span className="dim" style={{ fontWeight: 400 }}>{hint}</span></h3>
      <div className="tbl-wrap" style={{ maxHeight: 'none' }}>
        <table className="tbl"><thead><tr><th>Stock</th><th>Since</th><th>Qty</th><th>Avg price</th><th>Last close</th><th>Change</th><th>Value</th><th>P&amp;L</th></tr></thead>
          <tbody>{rows.map(h => (
            <tr key={h.symbol}><td><b>{bare(h.symbol)}</b></td><td className="dim">{h.since || '—'}</td><td>{qtyTxt(h.qty)}</td>
              <td>{px2(h.avg)}</td><td>{px2(h.last)}<span className="dim"> {h.last_day ? '· ' + h.last_day : ''}</span></td>
              <td style={tone(h.pct)}>{pct(h.pct)}</td><td>{inr(h.value)}</td><td style={tone(h.pnl)}>{inr(h.pnl)}</td></tr>))}</tbody></table>
      </div>
    </>
  )
}

function MySwing() {
  const [m, setM] = useState(null)
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState(null)
  const [edit, setEdit] = useState(null)   // {id, qty, price}: settling an unconfirmed order as filled
  const [pq, setPq] = useState({})         // advice row id -> quantity to place
  const [adopt, setAdopt] = useState(null) // today's untagged FYERS delivery trades (Manual mode)
  const load = () => api('/api/swing/mine').then(setM).catch(e => setMsg('Error: ' + e.message))
  useEffect(() => { load() }, [])
  const act = async (o, what) => {
    setBusy(o.id); setMsg('')
    try {
      await api(`/api/swing/orders/${o.id}/${what}`, { method: 'POST', body: {} })
      track('swing_order_decided', { action: what, mode: o.mode === 'live' ? 'live' : 'paper' })
      setMsg(what === 'replace' ? `${bare(o.symbol)} placed again.` : what === 'confirm'
        ? `${o.side === 'BUY' ? 'Buy' : 'Sell'} ${bare(o.symbol)} confirmed.` + (o.mode === 'live' ? ' It is placed at the broker in the next execution run (from 09:20 on trading days).' : '')
        : `${bare(o.symbol)} skipped.`)
    } catch (e) { setMsg('Error: ' + e.message) }
    finally { setBusy(null); load() }
  }
  const place = async (o) => {
    setBusy(o.id); setMsg('')
    try {
      const q = pq[o.id] !== undefined && pq[o.id] !== '' ? Number(pq[o.id]) : o.qty
      const r = await api(`/api/swing/orders/${o.id}/place`, { method: 'POST', body: { qty: q } })
      track('swing_order_decided', { action: 'place', mode: o.mode === 'live' ? 'live' : 'paper' })
      const st = r.order.status
      setMsg(`${o.side === 'BUY' ? 'Buy' : 'Sell'} ${q} ${bare(o.symbol)}: ` + (st === 'placed' ? 'sent to FYERS.' : st === 'queued'
        ? (r.order.error ? `waiting: ${r.order.error}` : `queued for ${r.order.fill_day}.`) : st + (r.order.error ? ` (${r.order.error})` : '')))
    } catch (e) { setMsg('Error: ' + e.message) }
    finally { setBusy(null); load() }
  }
  const loadAdopt = async () => {
    setMsg('')
    try { setAdopt((await api('/api/swing/adoptable')).trades) } catch (e) { setMsg('Error: ' + e.message) }
  }
  const doAdopt = async (t) => {
    if (busy) return                                   // a double tap must not send it twice
    setBusy('adopt'); setMsg('')
    try {
      await api('/api/swing/adopt', { method: 'POST', body: { symbol: t.symbol, side: t.side } })
      setMsg(`${t.side === 'BUY' ? 'Buy' : 'Sell'} of ${t.qty} ${bare(t.symbol)} now counts as swing.`)
      setAdopt(a => (a || []).filter(x => !(x.symbol === t.symbol && x.side === t.side)))
    } catch (e) { setMsg('Error: ' + e.message) }
    finally { setBusy(null); load() }
  }
  const settle = async (o, filled) => {
    setBusy(o.id); setMsg('')
    try {
      await api(`/api/swing/orders/${o.id}/resolve`, { method: 'POST', body: filled ? { filled: true, qty: Number(edit.qty), price: Number(edit.price) } : { filled: false } })
      setMsg(`${bare(o.symbol)} marked ${filled ? 'filled' : 'not filled'}.`); setEdit(null)
    } catch (e) { setMsg('Error: ' + e.message) }
    finally { setBusy(null); load() }
  }
  if (!m) return msg ? <div className="banner toast err" style={{ marginBottom: 16 }}>{msg}</div> : null
  const live = m.account_mode === 'live'
  const on = m.exec_mode !== 'manual'
  const A = m.account
  const value = (m.holdings || []).reduce((a, h) => a + h.value, 0)
  const unreal = (m.holdings || []).reduce((a, h) => a + h.pnl, 0)
  return (
    <div className="panel" style={{ marginBottom: 16 }}>
      <div className="panel-h"><h2>Your swing trading</h2>
        <span className="hint">{live ? 'Live account: REAL delivery (CNC) orders at your broker.' : 'Paper account: simulated orders, filled at the next open.'}</span>
        <span className="spring" /><Link className="btn" to="/auto-trade">My settings</Link></div>
      <div className="panel-b">
        {msg && <div className={'banner toast ' + (msg.startsWith('Error') ? 'err' : 'ok')} role="status">{msg}</div>}
        <div className={'banner ' + (on && live ? 'warn' : on ? 'ok' : '')} style={{ marginBottom: 12 }}>
          <b>Swing orders: {m.exec_mode === 'manual' ? 'Off' : m.exec_mode === 'advise' ? 'Manual' : m.exec_mode === 'semi' ? 'Semi' : 'Auto'}.</b> {MODE_TXT[m.exec_mode]}
          {on && live && m.exec_mode === 'advise' && <> Place sends a REAL FYERS delivery (CNC) market order (from {m.exec_from} on a trading day; outside those hours it waits for the next session), with the same capital, funds and holdings checks as Semi/Auto. There is <b>no stop-loss</b> on swing holdings. Selling needs DDPI active at FYERS.</>}
          {on && live && m.exec_mode !== 'advise' && <> Orders are real FYERS delivery (CNC) market orders, placed from {m.exec_from} on the fill day: sells first; buys once those sells have filled, up to your swing target and within your available funds. They are held for weeks, never squared off at the end of the day, and need today’s broker login{m.broker_login_today ? '' : ' (not done yet today)'}. An order not done on its fill day is tried again at the next sessions (5 in all, as the model does). There is <b>no stop-loss</b> on swing holdings: the model only exits at its monthly rebalance. Selling needs DDPI active at FYERS.</>}
          {on && !live && <> Your account is in paper mode, so these orders are simulated: filled at the next day’s open with 0.25% cost per side. No real order is placed.</>}
        </div>
        {(m.live_blockers || []).map((t, i) => <div key={i} className="banner err" style={{ marginBottom: 12 }} role="alert"><b>Swing orders paused.</b> {t}</div>)}
        <p className="note" style={{ margin: '0 0 10px' }}>
          One account, one capital: swing has no amount of its own. It aims to hold <b>{Number(m.share_pct || 0).toLocaleString('en-IN')}%</b> of
          your account{m.share_saved ? '' : ' (not set yet)'}; intraday trades with the rest. Change the share in <Link to="/auto-trade">My settings</Link>.
          {live && <> The day’s split is fixed by the morning figure: <b>share changes apply from tomorrow morning</b>
            {A && A.share_pct != null && Number(A.share_pct) !== Number(m.share_pct) ? ` (today uses ${Number(A.share_pct).toLocaleString('en-IN')}%)` : ''}.</>}
        </p>
        <div className="kpis k4" style={{ marginBottom: 12 }}>
          <div className="kpi"><div className="label">Account total{A ? (live ? (A.today ? ' · this morning' : ' · ' + A.day) : ' · paper') : ''}</div><div className="val">{A ? inr(A.total) : '—'}</div>
            <div className="sub">{A ? `cash ${inr(A.cash_sod)} + swing ${inr(A.swing_value)}` : (live ? 'taken each morning after your broker login' : '—')}</div></div>
          <div className="kpi"><div className="label">Swing target</div><div className="val">{A ? inr(A.swing_target) : '—'}</div>
            <div className="sub">{Number((A && A.share_pct != null) ? A.share_pct : (m.share_pct || 0)).toLocaleString('en-IN')}% of the account{A && A.swing_target ? ` · ${inr(A.swing_target / 20)} per stock` : ''}</div></div>
          <div className="kpi"><div className="label">Swing value</div><div className="val">{A ? inr(A.swing_value) : '—'}</div>
            <div className="sub">{A ? `cash reserved for swing ${inr(A.swing_reserved)}` + (A.swing_cash_left != null ? ` · left today ${inr(A.swing_cash_left)}` : '') : '—'}</div></div>
          <div className="kpi"><div className="label">Intraday slice</div><div className="val">{A && A.intraday != null ? inr(A.intraday) : '—'}</div>
            <div className="sub">the cash intraday may risk and size from</div></div>
        </div>
        <div className="kpis k4" style={{ marginBottom: 4 }}>
          <div className="kpi"><div className="label">Holdings</div><div className="val">{(m.holdings || []).length}</div><div className="sub">{inr(value)} at the last close</div></div>
          <div className="kpi"><div className="label">Open P&amp;L</div><div className="val" style={tone(unreal)}>{inr(unreal)}</div><div className="sub">at the last close, after recorded costs</div></div>
          <div className="kpi"><div className="label">Booked P&amp;L</div><div className="val" style={tone(m.realized)}>{inr(m.realized)}</div><div className="sub">{live ? 'live' : 'paper'} swing sells</div></div>
        </div>
        {(m.sold_outside || []).length > 0 && <div className="banner warn" style={{ margin: '16px 0 0' }} role="status">
          <b>Sold outside the app:</b> {m.sold_outside.map(x => `${bare(x.symbol)} (app ${x.app_qty}, at FYERS ${x.broker_qty})`).join(', ')}.
          Your holdings below count only what FYERS still shows (as of {m.broker_checked_at ? new Date(m.broker_checked_at + 'Z').toLocaleString('en-IN') : 'the last check'});
          the order history is kept unchanged.</div>}
        {(m.credit_pending || []).length > 0 && <div className="banner" style={{ margin: '16px 0 0' }} role="status">
          <b>Split/bonus shares not credited yet:</b> {m.credit_pending.map(x => `${bare(x.symbol)} (app ${x.app_qty}, at FYERS ${x.broker_qty})`).join(', ')}.
          FYERS usually credits them a few days after the ex-date; until then only the shares at FYERS are counted or sold.</div>}
        {m.exec_mode === 'advise' && live && <div className="banner" style={{ margin: '16px 0 0' }}>
          <b>Your own FYERS delivery trades.</b> Trades you place yourself in FYERS are never counted as swing unless you pick them here (today’s trades only).{' '}
          <button className="btn" onClick={loadAdopt}>Check today’s FYERS trades</button>
          {adopt && (adopt.length === 0 ? <span className="dim"> Nothing to adopt today.</span>
            : <ul style={{ margin: '8px 0 0' }}>{adopt.map(t => <li key={t.symbol + t.side}>{t.side} {t.qty} {bare(t.symbol)} @ {px2(t.avg)}{' '}
                <button className="btn primary" disabled={!!busy} onClick={() => doAdopt(t)}>{busy === 'adopt' ? 'Saving…' : 'Count as swing'}</button></li>)}</ul>)}</div>}
        <Holdings rows={m.holdings} title="Holdings" hint={live ? '(live, from filled orders placed by this app)' : '(paper)'} />
        <Holdings rows={m.other_holdings} title={`Earlier ${m.other_mode} holdings`} hint="(from before the account mode changed; not traded by the current mode)" />
        {m.awaiting > 0 && <div className="banner warn" style={{ margin: '16px 0 0' }} role="status">
          {m.awaiting} order{m.awaiting > 1 ? 's are' : ' is'} waiting for you. Confirm or skip before {m.deadline} on the fill day, or {m.awaiting > 1 ? 'they expire' : 'it expires'}.
          {live && <> Confirming places a <b>real</b> order.</>}</div>}
        {m.unconfirmed > 0 && <div className="banner err" style={{ margin: '16px 0 0' }} role="alert">
          {m.unconfirmed} order{m.unconfirmed > 1 ? 's were' : ' was'} sent but the broker never confirmed the outcome. Check your FYERS orders,
          then mark each one filled (quantity and average price) or not filled below. Until then that stock gets no new swing orders.</div>}
        <h3 style={{ margin: '16px 0 8px', fontSize: 13, opacity: 0.75 }}>Orders</h3>
        <div className="tbl-wrap" style={{ maxHeight: 420 }}>
          <table className="tbl"><thead><tr><th>Decided</th><th>Fill day</th><th>Side</th><th>Stock</th><th>Qty</th><th>Ref close</th><th>Mode</th><th>Status</th><th>Fill</th><th>Note</th><th /></tr></thead>
            <tbody>
              {(m.orders || []).length === 0 && <tr><td colSpan={11} className="dim">{on ? 'No orders yet. They are prepared at the next rebalance, after the close.' : 'No orders. Switch “Swing orders” to Semi or Auto in My settings to follow the model portfolio.'}</td></tr>}
              {(m.orders || []).map(o => {
                const [label, chip] = ST[o.status] || [o.status, '']
                return (
                  <tr key={o.id}><td className="dim">{o.day}</td><td className="dim">{o.fill_day}</td>
                    <td><span className={'chip ' + (SIDE[o.side] || [o.side, ''])[1]}>{(SIDE[o.side] || [o.side])[0]}</span></td>
                    <td><b>{bare(o.symbol)}</b></td><td>{o.filled_qty != null && o.filled_qty !== o.qty ? `${o.filled_qty}/${o.qty}` : o.qty}</td>
                    <td>{px2(o.ref_price)}</td>
                    <td>{o.mode === 'live' ? <b>live</b> : <span className="dim">paper</span>}</td>
                    <td><span className={'chip ' + chip}>{label}</span></td>
                    <td>{String(o.side).startsWith('ADJ') ? '' : px2(o.fill_price)}{o.cost ? <span className="dim"> · charges {inr(o.cost)}</span> : null}</td>
                    <td className="dim" style={{ maxWidth: 260, whiteSpace: 'normal' }}>{o.error || o.note || ''}{o.broker_order_id ? ` · #${o.broker_order_id}` : ''}</td>
                    <td style={{ whiteSpace: 'nowrap' }}>{o.status === 'advice' && <>
                      <input type="number" min={1} max={o.qty} step={1} value={pq[o.id] ?? o.qty} style={{ width: 64 }} aria-label="Quantity to place"
                        onChange={e => setPq({ ...pq, [o.id]: e.target.value })} />{' '}
                      <button className="btn primary" disabled={busy === o.id} onClick={() => place(o)}>Place{o.mode === 'live' ? ' (real)' : ''}</button>{' '}
                      <button className="btn" disabled={busy === o.id} onClick={() => act(o, 'skip')}>Skip</button></>}
                      {o.can_replace &&
                        <button className="btn" disabled={busy === o.id} onClick={() => act(o, 'replace')}>Re-place{o.mode === 'live' ? ' (real)' : ''}</button>}
                      {o.status === 'awaiting' && <>
                      <button className="btn primary" disabled={busy === o.id} onClick={() => act(o, 'confirm')}>Confirm</button>{' '}
                      <button className="btn" disabled={busy === o.id} onClick={() => act(o, 'skip')}>Skip</button></>}
                      {o.status === 'unconfirmed' && (edit?.id === o.id
                        ? <span style={{ display: 'inline-flex', gap: 6, alignItems: 'center' }}>
                            <input type="number" min={1} max={o.qty} value={edit.qty} onChange={e => setEdit({ ...edit, qty: e.target.value })} style={{ width: 70 }} aria-label="Filled quantity" />
                            <input type="number" min={0} step="any" value={edit.price} onChange={e => setEdit({ ...edit, price: e.target.value })} style={{ width: 90 }} aria-label="Average price" placeholder="avg price" />
                            <button className="btn primary" disabled={busy === o.id || !(edit.qty >= 1) || !(edit.price > 0)} onClick={() => settle(o, true)}>Save</button>
                            <button className="btn" onClick={() => setEdit(null)}>Cancel</button></span>
                        : <><button className="btn" disabled={busy === o.id} onClick={() => setEdit({ id: o.id, qty: o.qty, price: o.ref_price ?? '' })}>It filled…</button>{' '}
                            <button className="btn" disabled={busy === o.id} onClick={() => settle(o, false)}>Not filled</button></>)}</td></tr>)
              })}
            </tbody></table>
        </div>
      </div>
    </div>
  )
}

function Growth({ curve }) {
  const box = useRef(null)
  useEffect(() => {
    if (!box.current || !curve?.length) return
    const chart = createChart(box.current, {
      width: box.current.clientWidth, height: 240,
      layout: { background: { color: 'transparent' }, textColor: '#97a4ba' },
      grid: { vertLines: { color: '#1a2130' }, horzLines: { color: '#1a2130' } },
      timeScale: { borderColor: '#2c3650' }, rightPriceScale: { borderColor: '#2c3650' },
    })
    const mine = chart.addLineSeries({ color: '#22c55e', lineWidth: 2, title: 'Model portfolio' })
    const nifty = chart.addLineSeries({ color: '#8bbaff', lineWidth: 2, title: 'Nifty 50' })
    mine.setData(curve.map(c => ({ time: c[0], value: c[1] })))
    nifty.setData(curve.filter(c => c[2] != null).map(c => ({ time: c[0], value: c[2] })))
    chart.timeScale().fitContent()
    const onResize = () => box.current && chart.applyOptions({ width: box.current.clientWidth })
    window.addEventListener('resize', onResize)
    return () => { window.removeEventListener('resize', onResize); chart.remove() }
  }, [curve])
  return <div ref={box} style={{ width: '100%' }} />
}

export default function Swing({ user }) {
  const [d, setD] = useState(null)
  const [msg, setMsg] = useState('')
  const [chartSym, setChartSym] = useState(null)
  const load = () => api('/api/swing').then(setD).catch(e => setMsg('Error: ' + e.message))
  useEffect(() => { load() }, [])
  // while a refresh is running, keep checking until it finishes
  useEffect(() => {
    if (!d?.status?.running) return
    const t = setTimeout(load, 5000)
    return () => clearTimeout(t)
  }, [d])
  const refresh = async () => {
    setMsg('')
    try { await api('/api/swing/refresh', { method: 'POST', body: {} }); setMsg('Refresh started. It takes about 25 minutes; this page updates when it finishes.'); track('swing_refresh_started'); setTimeout(load, 3000) }
    catch (e) { setMsg('Error: ' + e.message) }
  }
  if (!d) return <div className="panel"><div className="panel-b">{msg || 'Loading…'}</div></div>
  const L = d.latest || {}, P = d.portfolio, R = d.rule || {}
  const picks = L.picks || []
  return (
    <>
      <div className="panel" style={{ marginBottom: 16 }}>
        <div className="panel-h"><h2>Swing momentum</h2>
          <span className="hint">A monthly list of the strongest liquid stocks and a paper model portfolio that follows it.</span>
          <span className="spring" />
          {user?.is_admin && <button className="btn" onClick={refresh} disabled={!!d.status?.running}>
            {d.status?.running ? 'Refreshing…' : 'Refresh now'}</button>}</div>
        <div className="panel-b">
          {msg && <div className={'banner toast ' + (msg.startsWith('Error') ? 'err' : 'ok')} role="status">{msg}</div>}
          {d.status?.running && <p className="note" role="status">Working: {d.status.message}</p>}
          {!L.day
            ? <p className="note">No list yet. It is built after the market closes each day{user?.is_admin ? ', or press “Refresh now”.' : '.'}</p>
            : <div className={'banner ' + (L.market_ok ? 'ok' : 'err')}>
                {L.market_ok
                  ? <>Market filter is <b>on</b>: the Nifty 50 ({Number(L.bench_close).toLocaleString('en-IN')}) is above its 200-day average ({Number(L.bench_ma).toLocaleString('en-IN')}). List as of {L.day}.</>
                  : <>Market filter is <b>off</b>: the Nifty 50 ({Number(L.bench_close).toLocaleString('en-IN')}) is below its 200-day average ({Number(L.bench_ma).toLocaleString('en-IN')}). The rule holds cash. As of {L.day}.</>}
              </div>}
          {L.day && L.complete === false && <p className="note" role="status">Prices for some stocks could not be fetched for {L.day}, so no rebalance is decided from this list until the data is complete.</p>}
          <p className="note" style={{ marginTop: 10 }}>
            Rule: from the {R.top_liquid} most-traded stocks, keep those above their 200-day average, rank by 6-month return, hold the
            top {R.slots} in equal amounts, and rebalance about once a month. In the 2023–2026 test this returned about 18% a year after
            costs with a worst fall of about 22–30%, and it lost money in 2025. Results come in lumps, not monthly.
          </p>
        </div>
      </div>

      <MySwing />

      {P && <>
        <div className="kpis k5" style={{ marginBottom: 16 }}>
          <div className="kpi"><div className="label">Model portfolio</div><div className="val">{inr(P.equity)}</div><div className="sub">started {inr(P.start_capital)} on {P.since}</div></div>
          <div className="kpi"><div className="label">Return</div><div className="val" style={tone(P.return_pct)}>{pct(P.return_pct)}</div><div className="sub">since {P.since}</div></div>
          <div className="kpi"><div className="label">Nifty 50, same period</div><div className="val" style={tone(P.bench_return_pct)}>{pct(P.bench_return_pct)}</div><div className="sub">for comparison</div></div>
          <div className="kpi"><div className="label">Holdings</div><div className="val">{P.holdings.length}</div><div className="sub">cash {inr(P.cash)}</div></div>
          <div className="kpi"><div className="label">Next rebalance</div><div className="val">{P.pending ? 'next open' : P.next_rebalance_in + 'd'}</div><div className="sub">{P.last_rebalance ? 'last ' + P.last_rebalance : 'not yet rebalanced'}</div></div>
        </div>
        {P.curve?.length > 1 && <div className="panel" style={{ marginBottom: 16 }}>
          <div className="panel-h"><h2>Growth of 100</h2><span className="hint">Model portfolio against the Nifty 50, both set to 100 on {P.curve_from || P.since}</span></div>
          <div className="panel-b"><Growth curve={P.curve} /></div></div>}
        {P.pending && <div className="banner warn" style={{ marginBottom: 16 }} role="status">
          Rebalance decided on {P.pending.decided}, to be filled at the next open:
          {P.pending.sell.length > 0 && <> sell {P.pending.sell.map(bare).join(', ')};</>}
          {P.pending.buy.length > 0 && <> buy {P.pending.buy.map(bare).join(', ')}.</>}
        </div>}
      </>}

      <div className="panel" style={{ marginBottom: 16 }}>
        <div className="panel-h"><h2>This month’s list</h2><span className="hint">{picks.length ? `${picks.length} stocks, strongest first` : 'empty'}</span></div>
        <div className="tbl-wrap" style={{ maxHeight: 'none' }}>
          <table className="tbl"><thead><tr><th>#</th><th>Stock</th><th>6-month return</th><th>Price</th><th>Above 200-day avg</th><th>Traded / day</th><th>In portfolio</th><th /></tr></thead>
            <tbody>
              {picks.length === 0 && <tr><td colSpan={8} className="dim">{L.day ? 'The market filter is off, so the list is empty.' : 'No data yet.'}</td></tr>}
              {picks.map(x => (
                <tr key={x.symbol}><td className="dim">{x.rank}</td><td><b>{bare(x.symbol)}</b></td>
                  <td style={tone(x.ret)}>{pct(x.ret, 0)}</td><td>{Number(x.price).toLocaleString('en-IN')}</td>
                  <td>{pct(x.above_ma, 0)}</td><td className="dim">₹{x.turnover_cr} cr</td>
                  <td>{x.held ? <span className="chip LONG">held</span> : <span className="dim">—</span>}</td>
                  <td><button className="btn" onClick={() => { track('chart_opened', { source: 'swing' }); setChartSym(x.symbol) }}>Chart</button></td></tr>))}
            </tbody></table>
        </div>
        {(L.next || []).length > 0 && <div className="panel-b"><p className="note">Next in line: {L.next.map(x => `${bare(x.symbol)} (${pct(x.ret, 0)})`).join(', ')}</p></div>}
      </div>

      {P && P.holdings.length > 0 && <div className="panel" style={{ marginBottom: 16 }}>
        <div className="panel-h"><h2>Model portfolio holdings</h2><span className="hint">Paper positions, valued at the last close</span></div>
        <div className="tbl-wrap" style={{ maxHeight: 'none' }}>
          <table className="tbl"><thead><tr><th>Stock</th><th>Bought</th><th>Qty</th><th>Entry</th><th>Last</th><th>Change</th><th>Value</th></tr></thead>
            <tbody>{P.holdings.map(h => (
              <tr key={h.symbol}><td><b>{bare(h.symbol)}</b></td><td className="dim">{h.day}</td><td>{Number.isInteger(h.qty) ? h.qty : Number(h.qty).toFixed(2)}</td>
                <td>{Number(h.entry).toLocaleString('en-IN')}</td><td>{Number(h.last ?? h.entry).toLocaleString('en-IN')}</td>
                <td style={tone(h.pct)}>{pct(h.pct)}</td><td>{inr(h.qty * (h.last ?? h.entry))}</td></tr>))}</tbody></table>
        </div></div>}

      {P && P.trades?.length > 0 && <div className="panel">
        <div className="panel-h"><h2>Closed paper trades</h2><span className="hint">After 0.25% per side</span></div>
        <div className="tbl-wrap" style={{ maxHeight: 320 }}>
          <table className="tbl"><thead><tr><th>Stock</th><th>In</th><th>Out</th><th>Entry</th><th>Exit</th><th>Result</th></tr></thead>
            <tbody>{P.trades.map((t, i) => (
              <tr key={i}><td><b>{bare(t.symbol)}</b></td><td className="dim">{t.in}</td><td className="dim">{t.out}</td>
                <td>{Number(t.entry).toLocaleString('en-IN')}</td><td>{Number(t.exit).toLocaleString('en-IN')}</td>
                <td style={tone(t.pct)}>{pct(t.pct)}</td></tr>))}</tbody></table>
        </div></div>}

      {chartSym && <Chart symbol={chartSym} onClose={() => setChartSym(null)} />}
    </>
  )
}
