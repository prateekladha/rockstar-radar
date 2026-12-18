import React, { useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { api, fmt, bare, money } from './api.js'
import Chart from './Chart.jsx'
import Replay from './Replay.jsx'
import { PlaceOrder } from './Trades.jsx'
import { Chip, Select, Checkbox, SearchInput, label } from './ui.jsx'
import { useStream } from './stream.js'
import { track } from './analytics.js'

const ACTIVE = ['WATCH', 'READY', 'BREAKOUT_PENDING', 'CONFIRMED', 'RETEST_CANDIDATE', 'RETEST_READY']
const NOISE = new Set(['NONE', 'WAIT_OR', 'NO_SETUP', 'FILTERED', 'WAIT_VOLUME', 'SESSION_CLOSED', ''])
const sideCls = (s) => (s === 'LONG' ? 'up' : s === 'SHORT' ? 'down' : '')
const feedLabel = (fh) => !fh ? 'feed'
  : /simul/i.test(fh) ? 'Simulated data' : /connected/i.test(fh) ? 'Live feed'
  : /halt|unavailable/i.test(fh) ? 'Paused' : fh.slice(0, 22)

export default function Radar() {
  const [d, setD] = useState(null)
  const [f, setF] = useState({ q: '', source: '', side: '', state: '' })
  const [showAll, setShowAll] = useState(false)
  const [chartFor, setChartFor] = useState(null)
  const [replayFor, setReplayFor] = useState(null)
  const [orderFor, setOrderFor] = useState(null)
  const nav = useNavigate()
  const timer = useRef(null)
  const toPreset = (r) => ({ symbol: r.symbol, side: r.side, qty: r.qty, entry: r.entry, stop: r.stop, target: r.target })

  const pollRadar = async () => { try { setD(await api('/api/radar')) } catch {} }
  useEffect(() => { pollRadar() }, [])                        // instant first paint
  useStream('radar', '', setD, { fallback: pollRadar })      // then live server push (SSE)

  const rows = useMemo(() => {
    if (!d || d.offline) return []
    // Deliberately client-side: this is a LIVE dashboard, not a paginated DB list. The full ~100-row
    // snapshot is already here and re-polled every few seconds, so filtering locally is instant and
    // has no page-size bug (there's no pagination). Do NOT move this to the server. (See Journal for
    // the DB-list pattern where filtering/sorting/pagination ARE server-driven.)
    return (d.all || []).filter(r => {
      if (!showAll && !f.state && NOISE.has(r.state)) return false
      if (f.q && !bare(r.symbol).includes(f.q.toUpperCase())) return false
      if (f.source && (r.source || 'AUTO') !== f.source) return false
      if (f.side && r.side !== f.side) return false
      if (f.state === 'active') { if (!ACTIVE.includes(r.state)) return false }
      else if (f.state && r.state !== f.state) return false
      return true
    })
  }, [d, f, showAll])

  const tickets = (d && !d.offline ? (d.all || []) : [])
    .filter(r => (r.state === 'RETEST_READY' || r.state === 'CONFIRMED') && !isAged(r) && !isOldBreakout(r)).slice(0, 8)   // fresh only
  const events = (d && d.events) || []
  if (!d) return <div className="empty">Loading radar…</div>
  if (d.need_broker) return (
    <div className="panel"><div className="panel-b"><div className="empty" style={{ padding: '64px 20px' }}>
      <div style={{ fontSize: 34, marginBottom: 12 }}>🔗</div>
      <div className="big">Connect your broker to see today's opportunities</div>
      <div style={{ maxWidth: 440, margin: '6px auto 0' }}>{d.reason}</div>
      <div style={{ marginTop: 20 }}><button className="btn primary btn-lg" onClick={() => { track('radar_broker_prompt_clicked', { reason: 'need_broker' }); nav('/brokers') }}>Connect broker</button></div>
    </div></div></div>
  )
  if (d.need_login) return (
    <div className="panel"><div className="panel-b"><div className="empty" style={{ padding: '64px 20px' }}>
      <div style={{ fontSize: 34, marginBottom: 12 }}>🔑</div>
      <div className="big">Log in to your broker for today</div>
      <div style={{ maxWidth: 460, margin: '6px auto 0' }}>{d.reason}</div>
      <div style={{ marginTop: 20 }}><button className="btn primary btn-lg" onClick={() => { track('radar_broker_prompt_clicked', { reason: 'need_login' }); nav('/brokers') }}>Log in for today</button></div>
    </div></div></div>
  )
  if (d.market_closed) return (
    <div className="panel"><div className="panel-b"><div className="empty" style={{ padding: '64px 20px' }}>
      <div style={{ fontSize: 34, marginBottom: 12 }}>🏖️</div>
      <div className="big">{d.holiday ? `Market closed — ${d.holiday}` : 'Market closed'}</div>
      <div style={{ maxWidth: 460, margin: '6px auto 0' }}>{d.reason}</div>
      <div className="note" style={{ marginTop: 16 }}>Practice anytime with the <a onClick={() => nav('/preferences')} style={{ cursor: 'pointer', fontWeight: 700 }}>simulation</a>.</div>
    </div></div></div>
  )
  const off = d.offline

  return (
    <>
      {d.sim && (
        <div className="banner" style={{ marginBottom: 14, borderColor: '#2b4c8a' }}>
          🎓 <strong>Practice simulation</strong> — a synthetic accelerated session, not the live market. All trades are paper. Turn it off in Settings → Practice simulation.
        </div>
      )}
      {d.rate_limited && (
        <div className="banner warn" style={{ marginBottom: 14 }}>
          ⏳ <strong>Broker API daily limit reached.</strong> {d.reason}
        </div>
      )}
      {d.warming && (
        <div className="banner" style={{ marginBottom: 14, borderColor: '#2b4c8a' }}>
          ⏳ <strong>{d.warmup && d.warmup.total > 0 && d.warmup.done >= d.warmup.total
            ? `Baselines ready — ${d.warmup.total} symbols loaded.`
            : `Live feed warming up${d.warmup ? ` — ${Math.round(100 * d.warmup.done / Math.max(1, d.warmup.total))}%` : ''}.`}</strong>{' '}
          {d.warmup && d.warmup.total > 0 && d.warmup.done >= d.warmup.total
            ? 'Prior-session history is loaded to anchor the opening ranges; the live feed connects at market open (09:15 IST).'
            : `${d.reason || 'Preparing today\'s universe…'} First load is slower — it fetches each stock's prior-session history to anchor the opening ranges. This stays live afterwards.`}
        </div>
      )}
      {d.fallback && (
        <div className="banner warn" style={{ marginBottom: 14 }}>
          Your own broker feed is offline — showing your household's shared feed (view-only).{' '}
          <a onClick={() => nav('/brokers')} style={{ cursor: 'pointer', fontWeight: 700 }}>Reconnect your broker →</a>
          {'  '}Trading needs your own broker.
        </div>
      )}
      {!d.sim && <PipelineHealth />}
      <div className="kpis">
        <Kpi label="Monitored" val={off ? '—' : d.monitored} sub="stocks tracked" />
        <Kpi label="Ready" val={off ? '—' : d.anchors_ready} sub="opening ranges set" cls="accent" />
        <Kpi label="Signals ready" val={off ? '—' : d.active_candidates} sub="setups to review" cls="live" />
        <Kpi label="Feed" cls={d.sim ? 'accent' : (d.data_mode === 'live' ? 'live' : '')}
          val={off ? (d.warming ? 'Warming' : 'Off') : (d.sim ? 'Sim' : (d.data_mode === 'live' ? 'Live' : (d.data_mode === 'demo' ? 'Demo' : '—')))}
          sub={off ? (d.warming && d.warmup ? `${d.warmup.done}/${d.warmup.total} ready` : 'starting…') : (d.sim ? 'simulation' : ((d.shared ? 'Shared · ' : '') + (d.universe || feedLabel(d.feed_health))))} />
        {d.sim
          ? <Kpi label="Sim session" val={off ? '—' : (d.session_closed ? 'Complete' : 'Running')}
              sub={off ? '' : `${d.sim_start}–${d.sim_end}${d.session_closed ? ' · ended — toggle to rerun' : ' · one pass'}`} cls="accent" />
          : <Kpi label="Session" val={off ? '—' : (d.session_closed ? 'Closed' : 'Open')}
              sub={off ? '' : (d.server_time_ist || '').slice(11) + ' IST'} />}
      </div>

      {tickets.length > 0 && (
        <div className="tickets">{tickets.map((r, i) => <Ticket key={i} r={r}
          onChart={() => { track('chart_opened', { source: 'radar' }); setChartFor(r) }}
          onReplay={() => { track('replay_opened', { source: 'radar_ticket' }); setReplayFor(r) }}
          onTrade={() => { track('radar_ticket_opened', { strategy: 'orb', state: r.state, side: r.side }); setOrderFor(r) }} />)}</div>
      )}

      <div className="rlayout">
        <div className="panel">
          <div className="panel-h"><h2>Opportunities</h2>
            <span className="hint">{off ? (d.reason || 'Scanner idle') : (d.session_closed ? 'Market closed — review' : 'Breakouts near the opening range')}</span></div>
          <div className="filterbar">
            <SearchInput value={f.q} onChange={v => setF({ ...f, q: v })} placeholder="Search symbol…" />
            <Select value={f.side} onChange={v => setF({ ...f, side: v })} options={[
              { value: '', label: 'Any side' }, { value: 'LONG', label: 'Long' }, { value: 'SHORT', label: 'Short' }]} />
            <Select value={f.state} onChange={v => setF({ ...f, state: v })} options={[
              { value: '', label: 'All signals' }, { value: 'active', label: 'Active only' },
              { value: 'RETEST_READY', label: 'Retest ready' }, { value: 'CONFIRMED', label: 'Confirmed' },
              { value: 'WATCH', label: 'Watch' }]} />
            <Checkbox checked={showAll} onChange={setShowAll}>Show all</Checkbox>
            <span className="spring" /><span className="hint">{rows.length} shown</span>
          </div>
          <div className="tbl-wrap">
            <table>
              <thead><tr><th>Symbol</th><th>Side</th><th>Signal</th><th className="num">Last</th>
                <th className="num">Range H / L</th><th className="num">RVOL</th><th className="num">Score</th>
                <th className="num">Entry / Stop / Target</th><th className="num">Qty · Risk</th></tr></thead>
              <tbody>
                {off ? <tr><td colSpan="9"><div className="empty"><div className="big">{d.reason || 'Scanner idle'}</div>Starting up…</div></td></tr>
                  : rows.length ? rows.map((r, i) => <Row key={i} r={r} onReplay={() => { track('replay_opened', { source: 'radar_row' }); setReplayFor(r) }} />)
                    : <tr><td colSpan="9"><div className="empty">No opportunities right now. Breakouts appear here as they form.</div></td></tr>}
              </tbody>
            </table>
          </div>
        </div>

        <div className="panel">
          <div className="panel-h"><h2>Activity</h2><span className="hint">{events.length ? events.length + ' today' : ''}</span></div>
          <div className="journal">
            {events.length ? events.slice(0, 60).map((e, i) => (
              <div className="jitem" key={i}>
                <div className="jhead"><span className="jsym">{bare(e.symbol)} {e.side || ''}</span><Chip state={e.state} prov={e.provisional} /></div>
                <div className="jnote"><span className="jtime">{(e.time || '').slice(11)}</span> · {humanNote(e)}</div>
              </div>
            )) : <div className="empty">No activity yet today.</div>}
          </div>
        </div>
      </div>
      {chartFor && <Chart symbol={chartFor.symbol} levels={toPreset(chartFor)} onClose={() => setChartFor(null)} />}
      {replayFor && <Replay symbol={replayFor.symbol} onClose={() => setReplayFor(null)} />}
      {orderFor && <PlaceOrder preset={toPreset(orderFor)} onClose={() => setOrderFor(null)} onDone={() => setOrderFor(null)} />}
    </>
  )
}

function humanNote(e) {
  // Smart display for RETEST_READY based on entry_status
  if (e.state === 'RETEST_READY') {
    const baseNote = `Pulled back to the level and held — ${e.net_rr || '—'}:1 reward.`

    // Position-aware context
    if (e.entry_status === 'in_position') {
      const timeStr = e.position_time || '—'
      const entryPrice = e.position_entry ? `₹${e.position_entry.toFixed(2)}` : '—'
      return `In position - entered at ${entryPrice} (${timeStr}).`
    }

    // Signal aging context
    if (e.entry_status === 'aged') {
      return `${baseNote} Entry window closed (signal >5 min old).`
    }

    if (e.entry_status === 'aging' && e.signal_age_sec != null) {
      const mins = Math.floor(e.signal_age_sec / 60)
      const secs = e.signal_age_sec % 60
      return `${baseNote} Signal age: ${mins}m ${secs}s.`
    }

    // Fresh signal (0-2 min) or unknown - show default
    return baseNote
  }

  if (e.state === 'CONFIRMED') return 'Broke the opening range with strong volume.'
  if (e.state === 'BREAKOUT_PENDING') return 'Pushing through the range — waiting for the candle to close.'
  if (e.state === 'RETRACTED') return 'Breakout faded — stand down.'
  return e.note || ''
}
// P3 pipeline health: one line per stage, worst first in the summary; expands to the full list.
function PipelineHealth() {
  const [h, setH] = useState(null)
  const [open, setOpen] = useState(false)
  // Live: pushed over the same server stream as the radar itself (it used to be re-read only once a minute, so a
  // stage could turn red or recover and the line still showed the old state). Falls back to polling if the stream
  // cannot connect.
  const load = () => api('/api/pipeline-health').then(setH).catch(() => {})
  useEffect(() => { load() }, [])                                       // instant first paint
  useStream('pipeline', '', (x) => { if (x && x.items) setH(x) }, { fallback: load, fallbackMs: 15000 })
  if (!h) return null
  const bad = h.items.filter(i => i.status !== 'ok')
  const head = bad.length ? bad.map(i => i.label + ': ' + i.text).join(' · ') : 'All stages working.'
  return (
    <div className="pipe">
      <div className="pipe-sum" onClick={() => setOpen(!open)} title="Click for every stage">
        <span className={'pipe-dot ' + h.status} />
        <b>Pipeline</b><span style={{ flex: 1, minWidth: 0, color: 'var(--dim)' }}>{head}</span>
        <span className="faint" style={{ fontSize: 12 }}>{h.at} {open ? '▴' : '▾'}</span>
      </div>
      {open && <div className="pipe-list">{h.items.map(i => (
        <div key={i.key} className="pipe-item"><span className={'pipe-dot ' + i.status} /><b>{i.label}</b><span>{i.text}</span></div>
      ))}</div>}
    </div>
  )
}
// A retest whose 5-minute entry window has passed: still the stock's state for the day, but no longer an opportunity.
// Shown greyed with the time it happened, and kept out of the ticket cards.
const isAged = (r) => r.state === 'RETEST_READY' && r.entry_status === 'aged'
// A CONFIRMED breakout older than the auto-trader's 5 minutes (auto_trade_fresh_seconds): its breakout entry is no
// longer a ticket, but the setup is still alive - it is waiting for its retest, which is the actual trade.
const FRESH_SECONDS = 300
const isOldBreakout = (r) => r.state === 'CONFIRMED' && r.signal_age_sec != null && r.signal_age_sec > FRESH_SECONDS
const sinceHHMM = (r) => (r.state_changed_at ? String(r.state_changed_at).slice(11, 16) : '')
const Kpi = ({ label, val, sub, cls }) => (
  <div className={'kpi ' + (cls || '')}><div className="label">{label}</div><div className="val">{val}</div><div className="sub">{sub}</div></div>
)
const Ticket = ({ r, onChart, onReplay, onTrade }) => (
  <div className={'ticket ' + (r.side || '').toLowerCase()}>
    <div className="top"><div className="sym">{bare(r.symbol)}</div><Chip state={r.state} prov={r.provisional} /></div>
    <div className="ladder">
      <div className="c"><div className="k">Entry</div><div className="v">{fmt(r.entry)}</div></div>
      <div className="c"><div className="k">Stop</div><div className="v down">{fmt(r.stop)}</div></div>
      <div className="c"><div className="k">Target</div><div className="v up">{fmt(r.target)}</div></div></div>
    <div className="meta"><span>{label(r.side)}</span><span>R:R <b>{r.net_rr != null ? r.net_rr.toFixed(2) : '—'}</b></span>
      <span>Qty <b>{r.qty ?? '—'}</b></span><span>Risk <b>{money(r.risk_amount)}</b></span></div>
    {r.auto_verdict && (
      <div className="autonote" title="What the auto-trader did with this signal, and why">
        <b>Auto-trade:</b> {r.auto_verdict.reason}
      </div>)}
    <div className="row" style={{ marginTop: 12, gap: 8 }}>
      <button className="btn primary" style={{ flex: 1, justifyContent: 'center' }} onClick={onTrade}>Trade</button>
      <button className="btn" style={{ flex: 1, justifyContent: 'center' }} onClick={onReplay}>Replay</button>
      <button className="btn" style={{ flex: 1, justifyContent: 'center' }} onClick={onChart}>Chart</button>
    </div>
  </div>
)
// P3 live observability: a one-line "why this state / what's blocking" from the engine's decision record.
const decisionTip = (r) => {
  const d = r.decision
  if (!d) return r.reason || ''
  const p = []
  if (d.blocked_by) p.push('blocked: ' + d.blocked_by)
  if (d.rvol != null) p.push(`RVOL ${d.rvol}× (watch ${d.rvol_thresholds?.watch ?? '—'})`)
  if (d.net_rr != null) p.push(`R:R ${d.net_rr} (min ${d.min_rr})`)
  if (d.or_width_pct != null) p.push(`OR ${d.or_width_pct}%`)
  return [p.join(' · '), r.reason].filter(Boolean).join('\n')
}
const Row = ({ r, onReplay }) => (
  <tr style={{ cursor: 'pointer' }} onClick={onReplay}>
    <td className="sym-cell"><a onClick={e => { e.preventDefault(); onReplay() }} href="#">{bare(r.symbol)}</a></td>
    <td className={sideCls(r.side)}>{r.side ? label(r.side) : '—'}</td>
    <td title={decisionTip(r)}>{isAged(r)
      ? <Chip state="EXPIRED">{`${label(r.state)} · ${sinceHHMM(r)} · closed`}</Chip>
      : isOldBreakout(r)
        ? <Chip state="CONFIRMED">{`Breakout ${sinceHHMM(r)} · waiting for retest`}</Chip>
        : <Chip state={r.state} prov={r.provisional} />}</td>
    <td className="num">{fmt(r.price)}</td>
    <td className="num">{fmt(r.orh)} / {fmt(r.orl)}</td>
    <td className="num">{r.rvol != null ? r.rvol.toFixed(2) + '×' : '—'}</td>
    <td className="num">{r.score}</td>
    <td className="num">{fmt(r.entry)} / {fmt(r.stop)} / {fmt(r.target)}</td>
    <td className="num">{r.qty != null ? r.qty : '—'}{r.risk_amount != null ? ' · ' + money(r.risk_amount) : ''}</td>
  </tr>
)
