import React, { useEffect, useMemo, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { api, fmt, money } from './api.js'
import { Chip, label } from './ui.jsx'

// P3 per-stock drill-down: everything the platform decided about ONE stock on one day - both strategies, the
// auto-trader's verdicts, the engine's state changes and the orders - with a plain answer to "why no trade?".
// Reads GET /api/stock-drilldown/{symbol}?day= (read-only, no broker calls).

const todayIST = () => new Date(Date.now() + 5.5 * 3600 * 1000).toISOString().slice(0, 10)
const hhmmss = (s) => (s ? String(s).replace('T', ' ').slice(11, 19) : '')
const SRC_CLS = { ORB: 'src-orb', STATE: 'src-state', ORDER: 'src-order' }
const BLOCKED = {
  reward_risk: 'reward : risk below the minimum', failed: 'breakout failed', expired: 'retest came too late',
  retracted: 'breakout withdrawn', or_width: 'opening-range width', rvol_below_watch: 'relative volume too low',
  no_opening_range: 'no opening range yet', awaiting_breakout: 'no breakout yet',
}

function Gate({ name, value, limit, ok }) {
  return (
    <div className="sd-gate">
      <span className={'pipe-dot ' + (ok == null ? 'warn' : ok ? 'ok' : 'bad')} />
      <span className="sd-gate-n">{name}</span>
      <span className="mono">{value ?? '—'}</span>
      <span className="faint sd-gate-l">{limit}</span>
    </div>
  )
}

function OrbGates({ row }) {
  const d = row?.decision
  if (!d) return <div className="faint" style={{ fontSize: 12.5 }}>No decision record (the stock is not in today's scan, or the scanner is off).</div>
  const band = d.or_width_band || []
  const widthOk = d.or_width_pct == null ? null : (d.or_width_pct >= band[0] && d.or_width_pct <= band[1])
  const rvolOk = d.rvol == null ? null : d.rvol >= (d.rvol_thresholds?.watch ?? 0)
  const rrOk = d.net_rr == null ? null : d.net_rr >= d.min_rr
  return (
    <div className="sd-gates">
      <Gate name="Opening range" value={row.orh != null ? `${fmt(row.orh)} / ${fmt(row.orl)}` : null} limit="09:15 official candle" ok={row.orh != null} />
      <Gate name="Range width" value={d.or_width_pct != null ? d.or_width_pct + '%' : null} limit={band.length === 2 ? `${band[0]}–${band[1]}%` : ''} ok={widthOk} />
      <Gate name="Relative volume" value={d.rvol != null ? d.rvol + '×' : null}
        limit={`watch ${d.rvol_thresholds?.watch ?? '—'} · ready ${d.rvol_thresholds?.ready ?? '—'} · confirm ${d.rvol_thresholds?.confirm ?? '—'}`} ok={rvolOk} />
      <Gate name="Distance to range" value={d.distance_pct != null ? d.distance_pct + '%' : null}
        limit={`near ${d.boundaries?.near ?? '—'}% · ready ${d.boundaries?.ready ?? '—'}%`} ok={null} />
      <Gate name="Reward : risk" value={d.net_rr} limit={`min ${d.min_rr}`} ok={rrOk} />
      <Gate name="VWAP side" value={d.vwap_aligned == null ? null : d.vwap_aligned ? 'with the trade' : 'against'} limit="" ok={d.vwap_aligned} />
      <div className="sd-blocked">{row.state === 'CONFIRMED' && (!d.blocked_by || d.blocked_by === 'awaiting_breakout')
        ? <>Breakout confirmed: <b>waiting for its retest</b> (the retest is the trade).</>
        : d.blocked_by ? <>Blocking gate: <b>{BLOCKED[d.blocked_by] || d.blocked_by}</b></> : <b className="up">No gate blocking - tradeable.</b>}</div>
    </div>
  )
}

function SmcCard({ smc }) {
  const o = smc?.opportunity, dbg = smc?.debug
  if (!o && !dbg) return <div className="faint" style={{ fontSize: 12.5 }}>No SMC data for this stock today.</div>
  const score = o?.score ?? dbg?.score
  return (
    <div className="sd-gates">
      <Gate name="Score" value={score} limit={`radar from ${smc.threshold}`} ok={score == null ? null : score >= smc.threshold} />
      <Gate name="Zone" value={o?.zone || dbg?.zone} limit="discount = long side · premium = short side" ok={null} />
      <Gate name="History" value={dbg ? dbg.candles + ' candles' : null} limit="needs 101" ok={dbg ? dbg.candles >= 101 : null} />
      <Gate name="Order blocks" value={dbg ? `${dbg.fresh_order_blocks} fresh / ${dbg.order_blocks}` : (o ? o.bullish_order_blocks + o.bearish_order_blocks : null)} limit="" ok={null} />
      {o && <Gate name="Structure" value={o.recent_structure || '—'} limit="a break in the trade's direction is required to auto-trade" ok={null} />}
      {o && <Gate name="Trade plan" value={o.trade ? `${label(o.trade.side)} ${fmt(o.trade.entry)} / ${fmt(o.trade.stop)} / ${fmt(o.trade.target)}` : 'none'} limit="entry / stop / target" ok={!!o.trade} />}
    </div>
  )
}

export default function StockDay() {
  const loc = useLocation()
  const nav = useNavigate()
  const q = new URLSearchParams(loc.search)
  const [symbol, setSymbol] = useState((q.get('symbol') || '').toUpperCase())
  const [day, setDay] = useState(q.get('day') || todayIST())
  const [input, setInput] = useState(symbol)
  const [d, setD] = useState(null)
  const [err, setErr] = useState('')
  const [loading, setLoading] = useState(false)

  useEffect(() => {
    if (!symbol) { setD(null); return }
    let dead = false
    const load = (quiet) => {
      if (!quiet) setLoading(true)
      api('/api/stock-drilldown/' + encodeURIComponent(symbol) + '?day=' + day)
        .then(x => { if (!dead) { setD(x); setErr('') } })
        .catch(e => { if (!dead) setErr(e.message || 'Could not load this stock.') })
        .finally(() => { if (!dead) setLoading(false) })
    }
    load(false)
    const live = day === todayIST()
    const t = live ? setInterval(() => load(true), 20000) : null
    return () => { dead = true; if (t) clearInterval(t) }
  }, [symbol, day])

  const submit = (e) => {
    e.preventDefault()
    const s = input.trim().toUpperCase().replace(/^NSE:/, '').replace(/-EQ$/, '')
    setSymbol(s)
    nav('/stock?symbol=' + encodeURIComponent(s) + (day !== todayIST() ? '&day=' + day : ''), { replace: true })
  }
  const timeline = useMemo(() => (d?.timeline || []).slice().reverse(), [d])

  return (
    <>
      <div className="panel" style={{ marginBottom: 14 }}>
        <div className="panel-h">
          <h2>Stock day</h2>
          <span className="hint">Why a stock did - or did not - trade: every gate, verdict and state change, both strategies.</span>
        </div>
        <div className="panel-b">
          <form onSubmit={submit} className="row sd-form" style={{ gap: 10 }}>
            <input className="sd-input" value={input} onChange={e => setInput(e.target.value.toUpperCase())}
              placeholder="Symbol, e.g. BEL" aria-label="Symbol" />
            <input className="sd-input" type="date" value={day} max={todayIST()} onChange={e => setDay(e.target.value)} aria-label="Day" />
            <button className="btn primary" type="submit" disabled={!input.trim()}>Show</button>
            {loading && <span className="faint" style={{ fontSize: 12 }}>Loading…</span>}
          </form>
          {err && <div className="sd-note bad">{err}</div>}
        </div>
      </div>

      {!symbol && <div className="faint" style={{ padding: '8px 4px', fontSize: 13 }}>Pick a stock to see its day. Tip: the Replay window on the radar links here.</div>}

      {d && (
        <div className="sd-grid">
          <div className="panel sd-why">
            <div className="panel-h"><h2>{d.symbol}</h2><span className="hint">{d.day}{d.is_today ? ' · live' : ''}</span>
              {d.orb?.row?.state && <span style={{ marginLeft: 'auto' }}><Chip state={d.orb.row.state} prov={d.orb.row.provisional} /></span>}</div>
            <div className="panel-b">
              {(d.why || []).map((w, k) => <div key={k} className="sd-why-line">{w}</div>)}
              {(d.notes || []).map((n, k) => <div key={'n' + k} className="sd-note">{n}</div>)}
            </div>
          </div>

          <div className="panel">
            <div className="panel-h"><h2>ORB gates</h2><span className="hint">value vs threshold, now</span></div>
            <div className="panel-b"><OrbGates row={d.orb?.row} /></div>
          </div>

          <div className="panel">
            <div className="panel-h"><h2>SMC</h2><span className="hint">score, zone and plan, now</span></div>
            <div className="panel-b"><SmcCard smc={d.smc} /></div>
          </div>

          <div className="panel sd-wide">
            <div className="panel-h"><h2>Timeline</h2><span className="hint">newest first · engine events, state changes, auto-trader verdicts, orders</span></div>
            <div className="panel-b" style={{ paddingTop: 8 }}>
              {timeline.length ? timeline.map((r, k) => (
                <div key={k} className="sd-tl">
                  <span className="mono faint sd-tl-t">{hhmmss(r.at) || '—'}</span>
                  <span className={'sd-src ' + (SRC_CLS[r.source] || 'src-auto')}>{r.source}</span>
                  <span className="sd-tl-x">{r.text}</span>
                </div>
              )) : <div className="faint" style={{ fontSize: 12.5 }}>Nothing recorded for this stock on this day.</div>}
            </div>
          </div>

          {d.orders?.length > 0 && (
            <div className="panel sd-wide">
              <div className="panel-h"><h2>Orders</h2></div>
              <div className="panel-b">
                {d.orders.map(o => (
                  <div key={o.id} className="sd-tl mono">
                    {label(o.side)} {o.qty} @ {fmt(o.fill_price ?? o.entry)} · stop {fmt(o.stop)}{o.target ? ' · target ' + fmt(o.target) : ''} · <b>{o.status}</b>
                    {o.pnl != null ? ` · ${o.pnl >= 0 ? '+' : ''}${money(o.pnl)}` : ''}
                  </div>))}
              </div>
            </div>
          )}
        </div>
      )}
    </>
  )
}
