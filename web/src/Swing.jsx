import React, { useEffect, useRef, useState } from 'react'
import { createChart } from 'lightweight-charts'
import { api, bare } from './api.js'
import Chart from './Chart.jsx'

// Swing momentum: a monthly list of the strongest liquid stocks and a PAPER model portfolio that follows it.
// Nothing here places an order. The rule itself lives on the server (server/swing.py).
const pct = (v, d = 1) => (v == null ? '—' : (v > 0 ? '+' : '') + Number(v).toFixed(d) + '%')
const inr = (v) => (v == null ? '—' : '₹' + Math.round(v).toLocaleString('en-IN'))
const tone = (v) => ({ color: v > 0 ? 'var(--long-ink)' : v < 0 ? 'var(--short-ink)' : undefined })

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
    try { await api('/api/swing/refresh', { method: 'POST', body: {} }); setMsg('Refresh started. It takes about 25 minutes; this page updates when it finishes.'); setTimeout(load, 3000) }
    catch (e) { setMsg('Error: ' + e.message) }
  }
  if (!d) return <div className="panel"><div className="panel-b">{msg || 'Loading…'}</div></div>
  const L = d.latest || {}, P = d.portfolio, R = d.rule || {}
  const picks = L.picks || []
  return (
    <>
      <div className="panel" style={{ marginBottom: 16 }}>
        <div className="panel-h"><h2>Swing momentum</h2>
          <span className="hint">Paper only. A monthly list of the strongest liquid stocks; nothing here places an order.</span>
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
                  <td><button className="btn" onClick={() => setChartSym(x.symbol)}>Chart</button></td></tr>))}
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
