import React, { useEffect, useRef, useState } from 'react'
import { api, bare, money } from './api.js'
import { useViewMode } from './viewmode.js'


function ChartToggle({ v, set }) {
  return (
    <span className="charttoggle">
      <button className={v === 'bar' ? 'on' : ''} onClick={() => set('bar')}>Bars</button>
      <button className={v === 'line' ? 'on' : ''} onClick={() => set('line')}>Line</button>
    </span>
  )
}

export default function Insights() {
  const [s, setS] = useState(null)
  const [rev, setRev] = useState(null)
  const [les, setLes] = useState(null)
  const [pnlKind, setPnlKind] = useState('bar')
  const [err, setErr] = useState('')
  const [tries, setTries] = useState(0)
  const mode = useViewMode()
  useEffect(() => {
    setS(null); setErr('')
    api('/api/insights?mode=' + mode).then(setS).catch(e => setErr((e && e.message) || 'The server did not answer.'))
  }, [mode, tries])
  useEffect(() => { setRev(null); api('/api/insights/strategy-review?mode=' + mode).then(setRev).catch(() => {}) }, [mode, tries])
  useEffect(() => { setLes(null); api('/api/insights/lessons?mode=' + mode).then(setLes).catch(() => {}) }, [mode, tries])
  if (err && !s) return (
    <div className="empty" role="alert"><div className="big">Could not load Insights</div>
      {err} <div style={{ marginTop: 12 }}><button className="btn" onClick={() => setTries(tries + 1)}>Try again</button></div></div>)
  if (!s) return <div className="empty">Loading insights…</div>
  if (!s.trades && !s.open && !(s.live_view && s.fyers && s.fyers.days.length)) return <div className="empty"><div className="big">No trades yet</div>Your performance shows up here once you've taken a few trades.</div>

  const fy = s.live_view ? s.fyers : null
  const b = s.live_view ? s.broker_pnl : null
  const bTot = b && b.eq_realized != null ? b.eq_realized + (b.eq_unrealized || 0) : (b ? b.total : null)
  const bAsOf = b && b.as_of ? new Date(b.as_of + 'Z').toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata', hour12: false, hour: '2-digit', minute: '2-digit' }) : null
  const bStale = b && b.as_of && (Date.now() - new Date(b.as_of + 'Z').getTime()) > 15 * 60000
  // the live figure belongs to the current SESSION: the last trading day until the next one opens
  const past = s.live_view && s.session_is_today === false && s.session_day
  const sess = past ? fmtDay(s.session_day) : null
  const kept = !b && fy ? fy.days.find(d => d.day === s.session_day && d.gross != null && d.source === 'fyers') : null
  const nDays = fy ? `${fy.charges_days} day${fy.charges_days === 1 ? '' : 's'} with FYERS charges` : ''
  // R needs a stop: trades closed without one are in no R figure, and the page says how many.
  const nNoStop = s.no_stop_trades || 0
  const noStop = nNoStop > 0 ? `${nNoStop} trade${nNoStop === 1 ? '' : 's'} without a stop not counted` : ''
  const rTrades = s.r_trades ?? s.trades
  const rTxt = (r) => (r > 0 ? '+' : '') + r + 'R'
  const winSub = `${s.wins}W / ${s.losses}L · all time`

  return (
    <div>
      {s.live_view ? (
        <>
          <div className="kpis">
            {bTot != null
              ? <Tile label={<>{past ? `Last session (${sess})` : 'Today (gross)'} <span className="srcchip">FYERS</span></>} val={money(bTot)} num={bTot} cls={bStale || past ? '' : 'live'}
                  sub={<span style={bStale ? { color: 'var(--warn-ink)' } : undefined}>intraday{bAsOf ? ` · as of ${bAsOf}` : ''}{bStale ? ' · may be out of date' : ''}</span>} />
              : kept
                ? <Tile label={<>{past ? `Last session (${sess})` : 'Today (gross)'} <span className="srcchip">{kept.positions ? 'FYERS · provisional' : 'FYERS report'}</span></>} val={money(kept.gross)} num={kept.gross}
                    sub={kept.positions ? "from FYERS's positions after the close · before charges" : 'before charges'} />
                : <Tile label={past ? `Last session (${sess}) · app trades only` : 'Today · app trades only'} val={money(s.app_today_gross ?? 0)} num={s.app_today_gross ?? 0} sub="FYERS figure unavailable · before charges" />}
            {fy && fy.charges_days > 0
              ? <Tile label={<>Net P&L · last 90 days <span className="srcchip">FYERS</span></>} val={money(fy.net_actual)} num={fy.net_actual} sub={`gross − FYERS's charges · the ${nDays} only`} />
              : <Tile label="Net P&L · app trades only" val={money(s.realised)} num={s.realised} sub="all ended sessions · estimated charges · no FYERS days yet" />}
            {fy && fy.charges_days > 0
              ? <Tile label={<>Charges · last 90 days <span className="srcchip">FYERS</span></>} val={money(fy.charges_actual)} sub={nDays} />
              : <Tile label="Charges" val="—" sub="FYERS's actual charges not read yet" />}
            <Tile label="Win rate" val={s.win_rate + '%'} cls="accent" sub={`${winSub} · app trades · after est. charges`} />
            <Tile label="Expectancy" val={s.expectancy_r + 'R'} sub={`per trade with a stop · app trades · before charges${noStop ? ' · ' + noStop : ''}`} />
            <Tile label="Total R" val={s.total_r + 'R'} sub={`cumulative · ${rTrades} app trades · before charges${noStop ? ' · ' + noStop : ''}`} />
          </div>
          <div className="fyline">
            Live figures are FYERS's own. <b>Past days</b> (up to 90 days back) come from its realised P&L and charges reports: every
            trade in them — intraday equity, delivery (swing) sells and any F&amp;O — including trades you placed in the FYERS app. <b>{past ? `The last session (${sess})` : 'Today'}</b> is FYERS's
            intraday positions figure, before charges, until its report for the day is published. Win rate and R are measured on the trades placed through this app, all time:
            a win is a trade that made money after <b>estimated</b> charges; R is before charges.
            {fy && fy.broker === 'no_broker' && <> <b>Connect your own FYERS account</b> (Brokers page) to see FYERS's day figures here.</>}
            {fy && fy.broker === 'no_login' && fy.pending_days > 0 && <> <b>Log in to FYERS today</b> to read the {fy.pending_days} day{fy.pending_days === 1 ? '' : 's'} still missing.</>}
            {fy && fy.broker === 'ok' && fy.unread && fy.unread.unread > 0 && !fy.fetching
              ? <> <b style={{ color: 'var(--warn-ink)' }}>Could not read {fy.unread.unread} day{fy.unread.unread === 1 ? '' : 's'} from FYERS</b> on the last try
                ({fmtTime(fy.unread.at)}) — it did not answer. It is tried again automatically; the days already read are shown below.</>
              : fy && fy.broker === 'ok' && (fy.fetching || fy.pending_days > 0) && <> <b>{fy.pending_days} day{fy.pending_days === 1 ? '' : 's'} still to read from FYERS</b> — a few at a time (older days outside market hours); reopen this page in a few minutes.</>}
            {!fy && ' FYERS day figures are unavailable just now; the chart below adds up app trades only.'}
          </div>
        </>
      ) : (
      <div className="kpis">
        <Tile label="Gross P&L" val={money(s.running_pnl_gross ?? s.running_pnl)} num={s.running_pnl_gross ?? s.running_pnl} cls="live" sub="this session · before charges" />
        <Tile label="Net P&L" val={money(s.running_pnl_net ?? s.running_pnl)} num={s.running_pnl_net ?? s.running_pnl} cls="live" sub="this session · after charges" />
        <Tile label="Realised P&L" val={money(s.realised)} num={s.realised} sub={s.sim ? 'sim — not booked' : 'booked · ended sessions'} />
        <Tile label="Win rate" val={s.win_rate + '%'} cls="accent" sub={`${winSub} · after charges`} />
        <Tile label="Expectancy" val={s.expectancy_r + 'R'} sub={`per trade with a stop · before charges${noStop ? ' · ' + noStop : ''}`} />
        <Tile label="Total R" val={s.total_r + 'R'} sub={`cumulative · ${rTrades} trades · before charges${noStop ? ' · ' + noStop : ''}`} />
      </div>
      )}

      <div className="note" style={{ marginTop: 0, marginBottom: 16 }}>
        <strong>What's “R”?</strong> R is your result measured in units of the risk you took.
        <strong> 1R = entry − stop-loss</strong> (the amount at risk). Hitting your stop is −1R;
        making twice your risk is +2R. <strong>Expectancy</strong> is the average R you earn per
        trade — positive means your system has an edge, independent of position size.
      </div>

      {les?.lines?.length > 0 && (
        <div className="panel" style={{ marginBottom: 16 }}>
          <div className="panel-h"><h2>What your trades say</h2>
            <span className="hint">{les.trades} closed trade{les.trades === 1 ? '' : 's'} · after {s.live_view ? 'estimated ' : ''}charges</span></div>
          <div className="panel-b">
            {les.lines.map(l => (
              <div key={l.key} style={{ padding: '9px 0', borderBottom: '1px solid var(--border)', lineHeight: 1.5 }}>
                <b>{l.title}</b>{l.few && <span className="faint" style={{ fontSize: 11.5 }} title="Fewer than 30 trades to compare. It can still be chance."> · early sign, not proof</span>}
                <div className="dim">{l.text}</div></div>))}
          </div>
        </div>)}

      <div className="panel" style={{ marginBottom: 16 }}>
        <div className="panel-h"><h2>Daily P&L</h2><span className="hint">{s.sim ? 'practice ₹ per session' : fy ? "net ₹ per ended trading day · FYERS's figures where read" : 'realised ₹ per ended trading day'}</span>
          <span className="spring" /><ChartToggle v={pnlKind} set={setPnlKind} /></div>
        <div className="panel-b">{s.daily_pnl?.length
          ? <>
            <TradeChart points={s.daily_pnl.map(d => ({ label: d.day, value: d.pnl, basis: fy ? d.basis : null,
              name: fy && d.basis ? fmtDay(d.day) + ' · ' + BASIS[d.basis] : undefined }))} kind={pnlKind} unit="₹" />
            {fy && <div className="chartlegend">
              <span><i />FYERS net (after actual charges)</span>
              {s.daily_pnl.some(d => d.basis === 'fyers_gross') && <span><i className="prov" />FYERS gross — charges still to come</span>}
              {s.daily_pnl.some(d => d.basis === 'app') && <span><i className="est" />app trades only, estimated charges — FYERS's figure not read</span>}
            </div>}
          </>
          : <div className="empty">{s.sim ? 'No completed practice sessions yet.' : 'No realised days yet — today books after the 3:30 PM close.'}</div>}</div>
      </div>

      {fy && fy.days.length > 0 && <FyersDays fy={fy} />}

      <div className="panel" style={{ marginBottom: 16 }}>
        <div className="panel-h"><h2>Equity curve</h2><span className="hint">cumulative R by trade number · before charges{noStop ? ' · ' + noStop : ''} · hover a point</span></div>
        <div className="panel-b">{s.equity?.length
          ? <TradeChart points={s.equity.map((d, i) => ({ value: d.r, name: '#' + (i + 1) + ' ' + bare(d.symbol) + (d.t ? ' · ' + fmtDay(d.t) : '') }))} kind="line" unit="R" />
          : <div className="empty">No closed trades yet.</div>}</div>
      </div>

      <div className="rlayout rl-even">
        <div className="panel"><div className="panel-h"><h2>By direction</h2>
          <span className="hint">win = profit after {s.live_view ? 'est. ' : ''}charges · R before charges</span></div>
          <div className="panel-b">
            <div className="planrow"><span className="pk up">Long</span><span className="pv mono">{s.long.total} trades · {s.long.win_rate}% win · {s.long.r}R</span></div>
            <div className="planrow"><span className="pk down">Short</span><span className="pv mono">{s.short.total} trades · {s.short.win_rate}% win · {s.short.r}R</span></div>
          </div>
        </div>
        <div className="panel"><div className="panel-h"><h2>Best &amp; worst</h2>
          <span className="hint">by R, before charges{noStop ? ' · ' + noStop : ''}</span></div>
          <div className="panel-b">
            <div className="planrow"><span className="pk">Best trade</span><span className={'pv mono ' + (s.best && s.best.r < 0 ? 'down' : 'up')}>{s.best && s.best.r != null ? bare(s.best.symbol) + '  ·  ' + rTxt(s.best.r) : '—'}</span></div>
            <div className="planrow"><span className="pk">Worst trade</span><span className={'pv mono ' + (s.worst && s.worst.r > 0 ? 'up' : 'down')}>{s.worst && s.worst.r != null ? bare(s.worst.symbol) + '  ·  ' + rTxt(s.worst.r) : '—'}</span></div>
          </div>
        </div>
      </div>

      {rev && rev.trades > 0 && (
        <div className="panel" style={{ marginTop: 16 }}>
          <div className="panel-h"><h2>Strategy review</h2>
            <span className="hint">{rev.costs.charges_estimated ? 'P&L after estimated charges' : 'P&L after modelled charges'}, exits &amp; SMC score edge · {rev.mode}</span></div>
          <div className="panel-b">
            {fy && fy.charges_days > 0 && (
              <div className="fyline" style={{ margin: '0 0 12px' }}>
                The three figures below are the app's own trades with <b>estimated</b> charges. FYERS's actual for the last 90 days
                ({nDays}, hand-placed and delivery trades included): gross <b>{money(fy.gross_actual)}</b> ·
                charges <b>{money(fy.charges_actual)}</b> · net <b>{money(fy.net_actual)}</b>.
              </div>)}
            <div className="kpis">
              <Tile label="Gross P&L" val={money(rev.costs.gross_pnl)} sub={`before charges · ${rev.trades} ${rev.mode === 'live' ? 'app trades' : 'trades'} · all time`} />
              <Tile label={rev.costs.charges_estimated ? 'Charges (est.)' : 'Charges'} val={money(-rev.costs.charges)} cls="down"
                sub={(rev.costs.charges_estimated ? 'estimated, not FYERS\'s figure · ' : 'modelled · ')
                  + (rev.costs.charges_pct_of_gross != null ? rev.costs.charges_pct_of_gross + '% of gross' : 'brokerage + taxes')} />
              <Tile label={rev.costs.charges_estimated ? 'Net P&L (est.)' : 'Net P&L'} val={money(rev.costs.net_pnl)} cls={rev.costs.net_pnl >= 0 ? 'live' : ''}
                sub={rev.costs.charges_estimated ? 'gross less estimated charges' : 'after modelled charges'} />
            </div>
            <div className="planrow" style={{ marginTop: 10 }}><span className="pk">How trades exited</span>
              <span className="pv mono">{Object.entries(rev.exit_reasons).map(([k, v]) => `${k}: ${v}`).join('  ·  ') || '—'}</span></div>
            {rev.smc_score_buckets?.some(b => b.n > 0) && (
              <div style={{ marginTop: 14 }}>
                <div className="hint" style={{ marginBottom: 6 }}>
                  SMC auto-trade — realised edge by entry score. The ≥80 gate is justified only if avg R
                  and win-rate <strong>rise</strong> with the score bucket.
                </div>
                {rev.smc_score_buckets.map(b => (
                  <div className="planrow" key={b.bucket}>
                    <span className="pk">Score {b.bucket}</span>
                    <span className="pv mono">{b.n
                      ? `${b.n} trades · ${b.win_rate != null ? Math.round(b.win_rate * 100) : '—'}% win · ${b.avg_r != null ? b.avg_r + 'R' : '—'} · ${money(b.total_pnl)}`
                      : 'no trades'}</span>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  )
}

const BASIS = { fyers_net: 'FYERS net', fyers_gross: 'FYERS gross (provisional)', app: 'app trades only (estimate)' }
const inr = (v) => v == null ? '—' : money(v)
const inkOf = (v) => v == null ? undefined : { color: v >= 0 ? 'var(--long-ink)' : 'var(--short-ink)' }

// LIVE: FYERS's figures per day (gross / actual charges / net) next to what the app's own trades made, and the
// per-strategy groups that add up to FYERS's total. A day row opens the hand-placed trades and charge lines.
function FyersDays({ fy }) {
  const [open, setOpen] = useState(null)
  const [detail, setDetail] = useState({})
  const [asked, setAsked] = useState({})
  const days = [...fy.days].reverse()
  const load = (day) => api('/api/insights/fyers-day/' + day).then(x => setDetail(m => ({ ...m, [day]: x }))).catch(() => {})
  const toggle = (d) => {
    if (open === d.day) return setOpen(null)
    setOpen(d.day)
    if (!detail[d.day]) load(d.day)
  }
  const reread = (day) => {
    setAsked(m => ({ ...m, [day]: 'asking' }))
    api('/api/insights/fyers-day/' + day + '/reread', { method: 'POST' })
      .then(r => setAsked(m => ({ ...m, [day]: r && r.ok ? 'queued' : (r && r.reason) || 'failed' })))
      .catch(() => setAsked(m => ({ ...m, [day]: 'failed' })))
  }
  const todayIso = new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Kolkata' })
  const sum = fy.groups.reduce((a, g) => a + g.gross, 0)
  const x = open ? detail[open] : null
  const hints = {
    'Manual (FYERS)': "FYERS's total minus everything else here",
    'Swing (delivery)': 'stocks traded only as delivery that day',
    'F&O': 'futures and options, from FYERS\'s report',
    'Other products': 'stocks traded only in a product type this app does not know',
    'Unexplained difference': 'days with no hand-placed fill: prices / rounding',
  }
  return (
    <div className="rlayout rl-wide" style={{ marginBottom: 16 }}>
      <div className="panel">
        <div className="panel-h"><h2>Day by day</h2><span className="hint">FYERS's gross, actual charges and net · click a day for details<span className="scrollhint"> · scroll sideways for more →</span></span></div>
        <div className="tbl-wrap fytable" style={{ maxHeight: 420, borderRadius: open ? 0 : undefined }}>
          <table>
            <thead><tr><th>Day</th><th className="num">Gross</th><th className="num">Charges</th><th className="num">Net</th>
              <th className="num" title="Gross P&L of the trades placed through this app that day">App trades</th>
              <th className="num" title="FYERS's gross minus swing, F&O and the app trades' gross: intraday trades you placed in the FYERS app">Manual (FYERS)</th></tr></thead>
            <tbody>
              {days.map(d => {
                const clickable = d.source === 'fyers' || d.stored
                return (
                  <tr key={d.day} className={(clickable ? 'clickable' : '') + (open === d.day ? ' open' : '')} onClick={clickable ? () => toggle(d) : undefined}>
                    <td>{fmtDay(d.day)}
                      {d.source === 'fyers_live' && <span className="tag" title="The intraday figure from FYERS's positions, before charges">{d.day === todayIso ? 'today · live' : 'last session · positions'}</span>}
                      {d.positions && <span className="tag" title="Kept from FYERS's positions after the close; replaced when FYERS publishes its report for the day">from positions</span>}
                      {d.source === 'fyers' && !d.final && <span className="tag">provisional</span>}
                      {d.source === 'app' && <span className="tag" title="FYERS's report has not published this day yet">app trades only</span>}</td>
                    <td className="num" style={inkOf(d.gross)}>{d.gross == null ? <span className="faint">{d.source === 'app' ? 'not published' : '—'}</span> : money(d.gross)}</td>
                    <td className="num">{d.charges != null ? money(d.charges) : <span className="faint">{d.source === 'fyers_live' ? (d.report_charges != null ? money(d.report_charges) : 'after close') : 'pending'}</span>}</td>
                    <td className="num" style={inkOf(d.net)}><b>{inr(d.net)}</b></td>
                    <td className="num" style={inkOf(d.app_gross)}>{inr(d.app_gross)}</td>
                    <td className="num" style={inkOf(d.manual_gross)}>{d.manual_gross == null ? '—' : money(d.manual_gross)}
                      {d.manual_kind === 'difference' && Math.abs(d.manual_gross) >= 0.01 && <span className="tag" title="No hand-placed fill was found for this day, so this is a pricing or rounding difference">diff</span>}</td>
                  </tr>)
              })}
            </tbody>
          </table>
        </div>
        {open && (
          <div className="fydetail">
            <div className="planrow"><span className="pk"><b>{fmtDay(open)}</b></span>
              <span className="pv" style={{ fontWeight: 400 }}>
                {!x ? 'Loading…' : !x.found ? 'No stored detail.' : <>
                  {x.final ? 'Final' : 'Provisional'}{x.fetched_at ? ` · read from FYERS ${fmtDay(x.fetched_at + 'Z')}` : ''}{x.reverified && x.final ? ' · re-checked' : ''}
                  {' · '}
                  {asked[open] === 'queued' ? <span className="dim">Queued — reopen this page in a minute. The figures change only if FYERS's new answer is complete.</span>
                    : asked[open] === 'no_login' ? <span style={{ color: 'var(--warn-ink)' }}>Log in to FYERS today first; nothing was changed.</span>
                      : asked[open] === 'busy' ? <span style={{ color: 'var(--warn-ink)' }}>A read is already running; try again in a minute. Nothing was changed.</span>
                        : asked[open] && asked[open] !== 'asking' ? <span style={{ color: 'var(--warn-ink)' }}>Could not queue it; try again in a minute.</span>
                      : <a href="#" onClick={(e) => { e.preventDefault(); if (asked[open] !== 'asking') reread(open) }}>Re-read from FYERS</a>}
                </>}</span></div>
            {x && x.found && (
              <>
                <div className="planrow"><span className="pk">Charges (FYERS)</span><span className="pv mono">
                  {Object.entries(x.charges_breakdown || {}).filter(([k, v]) => k !== 'turnover' && v).map(([k, v]) => `${k.replace(/_/g, ' ')} ${money(v)}`).join('  ·  ') || '—'}</span></div>
                <div className="planrow"><span className="pk">By stock</span><span className="pv mono">
                  {(x.per_symbol || []).map(r => `${r.symbol} ${money(r.pnl)}`).join('  ·  ') || '—'}</span></div>
                <div className="planrow"><span className="pk">Hand-placed fills</span><span className="pv mono">
                  {(x.manual_trades || []).length
                    ? x.manual_trades.map((t, i) => <div key={i}>{(t.time || '').slice(-8)} · {t.side} {t.qty} {t.symbol} @ {t.price}{t.product && !/^intraday$/i.test(t.product) ? ` · ${t.product}` : ''}</div>)
                    : 'none found (every intraday fill matched an app order)'}</span></div>
                {Math.abs(x.swing_gross || 0) >= 0.01 && <div className="planrow"><span className="pk">Swing (delivery)</span><span className="pv mono">{money(x.swing_gross)}</span></div>}
                {Math.abs(x.fo_gross || 0) >= 0.01 && <div className="planrow"><span className="pk">F&amp;O</span><span className="pv mono">{money(x.fo_gross)}</span></div>}
                {Math.abs(x.other_gross || 0) >= 0.01 && <div className="planrow"><span className="pk">Other products</span><span className="pv mono">{money(x.other_gross)}</span></div>}
                {x.notes && <div className="planrow"><span className="pk">Note</span><span className="pv" style={{ color: 'var(--warn-ink)', fontWeight: 400 }}>{x.notes}</span></div>}
              </>)}
          </div>)}
      </div>
      <div className="panel">
        <div className="panel-h"><h2>By strategy</h2><span className="hint">gross ₹ · {fy.days_covered} day{fy.days_covered === 1 ? '' : 's'} with FYERS figures</span></div>
        <div className="panel-b fygroups">
          {fy.groups.map(g => (
            <div className="planrow" key={g.group}>
              <span className="pk">{g.group}{hints[g.group] && <div className="faint" style={{ fontSize: 11, fontWeight: 400 }}>{hints[g.group]}</div>}</span>
              <span className="dim" style={{ fontSize: 12 }}>{g.trades ? `${g.trades} trade${g.trades === 1 ? '' : 's'}` : g.fills ? `${g.fills} fill${g.fills === 1 ? '' : 's'}` : ''}</span>
              <span className="pv" style={inkOf(g.gross)}>{money(g.gross)}</span>
            </div>))}
          <div className="planrow total"><span className="pk">FYERS total, gross · {fy.days_covered} day{fy.days_covered === 1 ? '' : 's'}</span><span className="pv" style={inkOf(fy.total_gross)}>{money(fy.total_gross)}</span></div>
          {Math.abs(sum - fy.total_gross) >= 0.01 && <div className="hint">Groups differ from the total by {money(sum - fy.total_gross)}.</div>}
          {fy.charges_days > 0 && <div className="hint" style={{ marginTop: 10 }}>On the {fy.charges_days} day{fy.charges_days === 1 ? '' : 's'} with FYERS charges: gross <b>{money(fy.gross_actual)}</b>, charges <b>{money(fy.charges_actual)}</b>, net <b>{money(fy.net_actual)}</b>. Charges are per day; FYERS does not report them per trade, so per-trade charges elsewhere are estimates.</div>}
        </div>
      </div>
    </div>
  )
}

const Tile = ({ label, val, sub, cls, num }) => (
  <div className={'kpi ' + (cls || '')}><div className="label">{label}</div>
    <div className="val" style={num != null ? { color: num >= 0 ? 'var(--long-ink)' : 'var(--short-ink)' } : undefined}>{val}</div>
    <div className="sub multi">{sub}</div></div>
)

function useWidth() {
  const ref = useRef(null)
  const [w, setW] = useState(640)
  useEffect(() => {
    if (!ref.current) return
    const ro = new ResizeObserver(e => setW(e[0].contentRect.width))
    ro.observe(ref.current)
    return () => ro.disconnect()
  }, [])
  return [ref, Math.max(320, w)]
}
const fmtDay = (iso) => { const d = new Date(iso); return isNaN(d) ? String(iso) : d.toLocaleDateString('en-IN', { day: '2-digit', month: 'short' }) }
const fmtTime = (iso) => { const d = new Date(iso + 'Z'); return isNaN(d) ? '' : d.toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata', hour12: false, hour: '2-digit', minute: '2-digit' }) + ' IST' }
const kabs = (v) => { const a = Math.abs(v); return a >= 1000 ? (a / 1000).toFixed(a >= 10000 ? 0 : 1) + 'k' : String(Math.round(a)) }
// H: the plot is PADB above the bottom edge. PADB leaves a row for a negative bar's value label ABOVE the row of dates.
const H = 256, PADL = 10, PADR = 52, PADT = 20, PADB = 46

// One chart for both Daily P&L (bars or line) and the Equity curve (line). Hovering any point shows
// its x (date / trade) and y (value) in a tooltip.
function TradeChart({ points, kind, unit }) {
  const [ref, W] = useWidth()
  const [hi, setHi] = useState(null)
  const iw = W - PADL - PADR, ih = H - PADT - PADB
  const n = points.length
  const vmax = Math.max(0, ...points.map(p => p.value)), vmin = Math.min(0, ...points.map(p => p.value))
  const span = (vmax - vmin) || 1
  const y = (v) => PADT + ih * (vmax - v) / span
  const zeroY = y(0)
  // amounts as money() writes them: a true minus before the rupee sign (−₹1.4k), never "₹-1.4k"
  const lab = (v) => (unit === '₹' ? (v < 0 ? '\u2212\u2060₹' : '₹') + kabs(v) : (v.toFixed(2) + 'R'))
  const col = (v) => v >= 0 ? '#34d399' : '#f87171'
  const slot = iw / n
  const cxBar = (i) => PADL + slot * i + slot / 2
  const xi = (i) => kind === 'bar' ? cxBar(i) : (n <= 1 ? PADL + iw / 2 : PADL + iw * i / (n - 1))
  const step = Math.max(1, Math.ceil(n / Math.max(1, Math.floor(iw / 58))))
  const xlabel = (p, i) => p.label && /\d{4}-\d{2}-\d{2}/.test(String(p.label)) ? fmtDay(p.label) : '#' + (i + 1)
  const linePts = points.map((p, i) => `${xi(i)},${y(p.value)}`).join(' ')
  const hp = hi != null ? points[hi] : null
  return (
    <div ref={ref} style={{ width: '100%', position: 'relative' }}>
      <svg width={W} height={H} style={{ display: 'block' }} onMouseLeave={() => setHi(null)}>
        <line x1={PADL} x2={PADL + iw} y1={zeroY} y2={zeroY} stroke="#2c3650" />
        <text x={W - PADR + 6} y={PADT + 4} fill="#97a4ba" fontSize="11">{lab(vmax)}</text>
        <text x={W - PADR + 6} y={zeroY + 4} fill="#97a4ba" fontSize="11">0</text>
        {vmin < 0 && <text x={W - PADR + 6} y={PADT + ih + 4} fill="#97a4ba" fontSize="11">{lab(vmin)}</text>}
        {kind === 'bar'
          ? points.map((p, i) => {
            const cx = cxBar(i), yv = y(p.value)
            const top = Math.min(yv, zeroY), h = Math.max(1, Math.abs(yv - zeroY)), bw = Math.min(44, slot * 0.62)
            return (
              <g key={i}>
                <rect x={cx - bw / 2} y={top} width={bw} height={h} rx={3}
                  fill={p.basis === 'app' ? 'transparent' : col(p.value)} stroke={p.basis === 'app' ? col(p.value) : undefined}
                  strokeDasharray={p.basis === 'app' ? '4 3' : undefined} strokeWidth={p.basis === 'app' ? 1.5 : undefined}
                  opacity={(hi == null || hi === i ? 1 : 0.5) * (p.basis === 'fyers_gross' ? 0.55 : 1)} />
                {n <= 24 && <text x={cx} y={p.value >= 0 ? top - 5 : top + h + 13} textAnchor="middle" fill={col(p.value)} fontSize="11" fontWeight="700">{lab(p.value)}</text>}
                {i % step === 0 && <text x={cx} y={H - 9} textAnchor="middle" fill="#97a4ba" fontSize="11">{xlabel(p, i)}</text>}
              </g>
            )
          })
          : <>
            {n > 1 && <polygon points={`${PADL},${zeroY} ${linePts} ${xi(n - 1)},${zeroY}`} fill="rgba(59,130,246,.14)" />}
            <polyline points={linePts} fill="none" stroke="#3b82f6" strokeWidth="2" />
            {points.map((p, i) => <circle key={i} cx={xi(i)} cy={y(p.value)} r={hi === i ? 5 : 3} fill="#3b82f6" stroke="#0a0e16" strokeWidth={hi === i ? 2 : 0} />)}
            {[...new Set([0, Math.floor((n - 1) / 2), n - 1])].map(i => <text key={i} x={xi(i)} y={H - 9} textAnchor="middle" fill="#97a4ba" fontSize="11">{xlabel(points[i], i)}</text>)}
          </>}
        {hp != null && <line x1={xi(hi)} x2={xi(hi)} y1={PADT} y2={PADT + ih} stroke="#3b82f6" strokeDasharray="3 3" opacity="0.5" />}
        {/* invisible hover hit-areas */}
        {points.map((p, i) => <rect key={'h' + i} x={PADL + slot * i} y={PADT} width={slot} height={ih}
          fill="transparent" onMouseEnter={() => setHi(i)} />)}
      </svg>
      {hp != null && (
        <div className="charttip" style={{ left: Math.min(Math.max(xi(hi), 60), W - 60), top: y(hp.value) - 8 }}>
          <div className="t1">{lab(hp.value)}</div>
          <div className="t2">{hp.name || xlabel(hp, hi)}</div>
        </div>
      )}
    </div>
  )
}
