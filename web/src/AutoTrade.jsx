import React, { useEffect, useState } from 'react'
import { api } from './api.js'
import { Select, Checkbox } from './ui.jsx'

// "My settings" — the user-level settings hub (open to ALL household roles; each member edits their
// own). Every scanner/risk setting in this product is per-user (each endpoint is require_user and
// writes the member's own Settings row), so they all live here: scan universe, strategy & risk,
// auto-trade flags, pre-requisite checks, RVOL calculation and EMA crossover. There is no separate
// admin settings page.
export default function AutoTrade() {
  return (
    <>
      <ScanUniverse />
      <TradingSettings />
      <PrerequisiteChecks />
      <RvolSettings />
      <EmaSettings />
    </>
  )
}

// The settings a user controls (radar/control.py USER_SETTINGS — the server sends exactly these).
// Everything else about the strategies is one shared definition in config.json and is not editable here.
const EXEC_OPTS = [
  { value: 'manual', label: 'Manual — signals only, you place the order' },
  { value: 'semi', label: 'Semi — order is prepared, you confirm' },
  { value: 'auto', label: 'Auto — the engine places it' },
]
const SWING_OPTS = [
  { value: 'manual', label: 'Off — follow the model portfolio, no orders' },
  { value: 'advise', label: 'Manual — see each rebalance as advice, you place each order' },
  { value: 'semi', label: 'Semi — orders are prepared, you confirm each' },
  { value: 'auto', label: 'Auto — orders are placed for you' },
]
const STOP_RULE_OPTS = [
  { value: 'stop', label: 'Use as the stop when it clearly matches' },
  { value: 'entry', label: 'Never treat as a stop' },
]
const okTime = (t) => /^([01]\d|2[0-3]):[0-5]\d$/.test(String(t))
const FIELDS = [
  { group: 'Money at risk' },
  { k: 'capital_inr', label: 'Paper account capital (₹)', kind: 'num', min: 1000, hint: 'Your whole account in PAPER trading. In live trading the account is your FYERS account itself, read every morning. Either way it is one account: swing takes the share set below, intraday trades with the cash left.' },
  { k: 'risk_pct', label: 'Risk per trade (%)', kind: 'num', min: 0.1, max: 10, step: 0.1, hint: 'Share of capital lost if one trade hits its stop.' },
  { k: 'smc_risk_pct', label: 'SMC risk per trade (%)', kind: 'num', min: 0.1, max: 10, step: 0.1, hint: 'The same for SMC trades. Kept smaller because SMC has not shown a profit after costs in backtests. Never more than the risk above.' },
  { k: 'daily_max_loss_pct', label: 'Daily loss limit (%)', kind: 'num', min: 0.5, max: 20, step: 0.5, hint: 'At this loss for the day, everything is closed and trading stops until tomorrow.' },
  { k: 'max_concurrent_positions', label: 'Max open positions', kind: 'int', min: 1, max: 100, hint: 'No new trade is opened beyond this many at once.' },
  { k: 'max_broker_capital_pct', label: 'Share of broker balance to use (%)', kind: 'num', min: 1, max: 100, hint: 'Live trading only: margin blocked never exceeds this share of your broker balance.' },
  { group: 'How trades are placed' },
  { k: 'orb_exec_mode', label: 'ORB (opening range breakout)', kind: 'mode' },
  { k: 'smc_exec_mode', label: 'SMC (smart money concepts)', kind: 'mode' },
  { group: 'Trades you place in FYERS' },
  { k: 'fyers_one_book', label: 'Manage trades I place in FYERS (two-way sync)', kind: 'bool', hint: 'Intraday positions you place in the FYERS app are adopted: given a stop, counted in your limits and squared off with the rest. Delivery and swing holdings are never touched. Turning it off stops new adoption; positions already adopted stay protected until closed.' },
  { k: 'fyers_opposite_stop_rule', label: 'Your own stop-loss orders in FYERS', kind: 'stoprule', hint: 'For a position the platform adopts: your stop-loss order becomes its stop only when it is the only one and no bigger than the holding. Choose "Never" if you use such orders to enter reversals.' },
  { group: 'Session times' },
  { k: 'new_trade_cutoff', label: 'No new trades after', kind: 'time', hint: 'Open trades keep running; no new ones start.' },
  { k: 'square_off_time', label: 'Close everything at', kind: 'time', hint: 'All open positions are closed at this time.' },
  { group: 'Swing (multi-day, delivery)' },
  { k: 'swing_share_pct', label: 'Swing share of the account (%)', kind: 'num', min: 0, max: 100, step: 1, hint: 'The part of your ONE account the swing portfolio aims to hold (e.g. 50). Intraday trades with the cash that is left each morning; profits and losses flow back into the same account. 0 = no swing. Live swing orders need a share you saved yourself.' },
  { k: 'swing_exec_mode', label: 'Swing orders', kind: 'swingmode', hint: 'Follows the monthly rebalance on the Swing page. In live mode these are REAL delivery (CNC) orders, held for weeks; in paper mode they are simulated.' },
]

const GROUPS = FIELDS.reduce((acc, f) => { if (f.group) acc.push({ title: f.group, fields: [] }); else acc[acc.length - 1].fields.push(f); return acc }, [])

function TradingSettings() {
  const [cfg, setCfg] = useState(null)
  const [saved, setSaved] = useState(null)
  const [msg, setMsg] = useState('')
  useEffect(() => { api('/api/settings').then(r => { setCfg(r); setSaved(r) }).catch(e => setMsg('Error: ' + e.message)) }, [])
  if (!cfg) return msg ? <div className="banner toast err">{msg}</div> : null
  const set = (k, v) => setCfg({ ...cfg, [k]: v })
  const err = (f) => {
    const v = cfg[f.k]
    if (f.kind === 'time') return okTime(v) ? '' : 'Use 24-hour HH:MM, e.g. 09:30'
    if (f.kind === 'mode' || f.kind === 'swingmode' || f.kind === 'stoprule' || f.kind === 'bool') return ''
    if (v === '' || v === null || isNaN(Number(v))) return 'Enter a number'
    if (f.kind === 'int' && !Number.isInteger(Number(v))) return 'Whole number'
    if (f.min !== undefined && Number(v) < f.min) return `At least ${f.min}`
    if (f.max !== undefined && Number(v) > f.max) return `At most ${f.max}`
    return ''
  }
  const fields = FIELDS.filter(f => f.k)
  const timesOk = okTime(cfg.new_trade_cutoff) && okTime(cfg.square_off_time)
  const orderErr = timesOk && cfg.new_trade_cutoff > cfg.square_off_time ? '"No new trades after" must not be later than "Close everything at".' : ''
  const anyErr = fields.some(err) || !!orderErr
  const dirty = fields.some(f => String(cfg[f.k]) !== String(saved[f.k])) || cfg.trading_halted !== saved.trading_halted
  const save = async (patch) => {
    // Send only what changed, so one bad field can never block the others and nothing is rewritten.
    const body = patch || {}
    if (!patch) fields.forEach(f => { if (String(cfg[f.k]) !== String(saved[f.k])) body[f.k] = f.kind === 'num' || f.kind === 'int' ? Number(cfg[f.k]) : cfg[f.k] })
    try {
      const r = await api('/api/settings', { method: 'PATCH', body })
      // the server's reply is the truth (a Resume under the administrator's halt still leaves trading halted)
      const keep = patch ? { trading_halted: r.trading_halted, trading_halted_global: r.trading_halted_global } : null
      setCfg(patch ? { ...cfg, ...patch, ...keep } : r); setSaved(patch ? { ...saved, ...patch, ...keep } : r)
      setMsg('Saved'); setTimeout(() => setMsg(''), 3000)
    } catch (e) { setMsg('Error: ' + e.message) }
  }
  const globalHalt = !!cfg.trading_halted_global
  const halted = !!cfg.trading_halted || globalHalt
  return (
    <div className="panel" style={{ marginBottom: 16 }}>
      <div className="panel-h"><h2>Trading settings</h2><span className="hint">These are yours. The strategy rules themselves are fixed and the same for everyone.</span></div>
      <div className="panel-b">
        {msg && <div className={'banner toast ' + (msg.startsWith('Error') ? 'err' : 'ok')} role="status">{msg}</div>}
        <div className={'banner ' + (halted ? 'err' : 'ok')} style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 14 }}>
          <span style={{ flex: 1 }}>{globalHalt ? 'Trading is halted by the administrator for all accounts. No new trades will be opened; open positions keep their stops.'
            : halted ? 'Trading is STOPPED. No new trades will be opened; open positions keep their stops.' : 'Trading is on.'}</span>
          <button className={'btn ' + (halted ? 'primary' : 'danger')} disabled={globalHalt}
            title={globalHalt ? 'Only the administrator can lift this halt' : undefined} onClick={() => save({ trading_halted: !halted })}>
            {halted ? 'Resume trading' : 'Stop trading'}</button>
        </div>
        {GROUPS.map((g, i) => (
          <section key={g.title} style={{ marginTop: i ? 18 : 0 }}>
            <h3 style={{ margin: '0 0 8px', fontSize: 13, opacity: 0.75 }}>{g.title}</h3>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(240px, 1fr))', gap: '10px 20px', alignItems: 'start' }}>
              {g.fields.map(f => (
                <div className="field" key={f.k} style={{ margin: 0 }}>
                  {f.kind === 'bool'
                    ? <div style={{ paddingTop: 22 }}><Checkbox checked={!!cfg[f.k]} onChange={v => set(f.k, v)}>{f.label}</Checkbox></div>
                    : <label htmlFor={'set-' + f.k}>{f.label}</label>}
                  {f.kind === 'bool' ? null : f.kind === 'mode' || f.kind === 'swingmode' || f.kind === 'stoprule'
                    ? <Select value={cfg[f.k]} onChange={v => set(f.k, v)} width={'100%'}
                        disabled={f.kind === 'stoprule' && !cfg.fyers_one_book}
                        options={f.kind === 'swingmode' ? SWING_OPTS : f.kind === 'stoprule' ? STOP_RULE_OPTS : EXEC_OPTS} />
                    : <input id={'set-' + f.k} type={f.kind === 'time' ? 'text' : 'number'} value={cfg[f.k] ?? ''}
                        min={f.min} max={f.max} step={f.step || (f.kind === 'int' ? 1 : 'any')} inputMode={f.kind === 'time' ? 'numeric' : 'decimal'}
                        placeholder={f.kind === 'time' ? 'HH:MM' : ''} aria-invalid={!!err(f)}
                        onChange={e => set(f.k, e.target.value)} />}
                  {err(f) ? <p className="note" role="alert" style={{ color: 'var(--red, #d33)', margin: '6px 0 0' }}>{err(f)}</p>
                    : f.hint && <p className="note" style={{ margin: '6px 0 0' }}>{f.kind === 'stoprule' && !cfg.fyers_one_book
                        ? 'Applies only with two-way sync on (tick the box to change it).' : f.hint}</p>}
                </div>
              ))}
            </div>
          </section>
        ))}
        {orderErr && <p className="note" role="alert" style={{ color: 'var(--red, #d33)' }}>{orderErr}</p>}
        <button className="btn primary" disabled={anyErr || !dirty} onClick={() => save()} style={{ marginTop: 18 }}>Save settings</button>
      </div>
    </div>
  )
}



// Per-user scan universe (/api/universe — require_user). Which group of stocks this member's radar watches.
function ScanUniverse() {
  const [uni, setUni] = useState(null)
  const [msg, setMsg] = useState('')
  useEffect(() => { api('/api/universe').then(setUni).catch(e => console.error('universe:', e)) }, [])
  if (!uni) return null
  const saveUni = async (idx) => {
    try {
      const r = await api('/api/universe', { method: 'PUT', body: { universe_index: idx } })
      setUni({ ...uni, current: r.current }); setMsg('Universe set to ' + r.label + ' — applies on next scanner start'); setTimeout(() => setMsg(''), 4000)
    } catch (e) { setMsg('Error: ' + e.message) }
  }
  return (
    <div className="panel" style={{ marginBottom: 16 }}>
      <div className="panel-h"><h2>🎯 Stocks to scan</h2><span className="hint">The group of stocks your radar watches each day</span></div>
      <div className="panel-b">
        {msg && <div className={'banner toast ' + (msg.startsWith('Error') ? 'err' : 'ok')}>{msg}</div>}
        <div className="field" style={{ maxWidth: 360 }}><label>Scan this group</label>
          <Select value={uni.current} onChange={saveUni} width={'100%'}
            options={uni.catalog.map(c => ({ value: c.id, label: `${c.cap} — ${c.label}` }))} />
          <p className="note" style={{ marginTop: 8 }}>e.g. large caps (Nifty 100), mid caps (Nifty Midcap 150), small caps, or all (Nifty 500).</p>
        </div>
      </div>
    </div>
  )
}

// Per-user strategy & risk tuning — the generic /api/settings grid (times, risk numbers, candle mode).
// The auto-trade / SMC flags ride in the same payload but are rendered by <AutoTradeFlags/>, so they
// are excluded from this grid (and skipped by its validator and its PATCH body).

function PrerequisiteChecks() {
  const [prereq, setPrereq] = useState(null)
  const [msg, setMsg] = useState('')
  useEffect(() => { api('/api/prerequisites').then(setPrereq).catch(e => console.error('prerequisites:', e)) }, [])
  if (!prereq) return null
  return (
    <div className="panel" style={{ marginBottom: 16 }}>
      <div className="panel-h">
        <h2>✅ Pre-requisite Checks</h2>
        <span className="hint">Mandatory checks before strategy evaluation (applies to both ORB and SMC)</span>
      </div>
      <div className="panel-b">
        {msg && <div className="banner toast ok">{msg}</div>}
        <p className="note" style={{ marginBottom: 16 }}>
          All checks are mandatory (AND logic). If any check fails, the stock will not be evaluated by the selected strategy and will not appear in opportunities.
        </p>
        <div className="settings-grid">
          <div className="field">
            <label>Enable RVOL Check</label>
            <button className={'toggle' + (prereq.rvol_enabled ? ' on' : '')} role="switch" aria-checked={!!prereq.rvol_enabled}
              onClick={() => setPrereq({ ...prereq, rvol_enabled: !prereq.rvol_enabled })}>
              <span className="knob" />{prereq.rvol_enabled ? 'On' : 'Off'}
            </button>
          </div>
          {prereq.rvol_enabled && (
            <div className="field">
              <label>Minimum RVOL</label>
              <input type="number" step="0.1" min="0" value={prereq.min_rvol ?? 1.0}
                onChange={ev => setPrereq({ ...prereq, min_rvol: ev.target.value })} />
              <p className="note" style={{ marginTop: 8 }}>
                Stocks with RVOL below this threshold will be rejected. Default: 1.0 (100% of normal volume)
              </p>
            </div>
          )}
        </div>
        <div style={{ marginTop: 16 }}>
          <button className="btn primary" onClick={async () => {
            try {
              const result = await api('/api/prerequisites', { method: 'PUT', body: prereq })
              setPrereq(result); setMsg('Pre-requisite settings saved'); setTimeout(() => setMsg(''), 3000)
            } catch (e) { setMsg('Error: ' + e.message) }
          }}>Save prerequisite settings</button>
        </div>
      </div>
    </div>
  )
}

// Per-user RVOL calculation settings (/api/rvol-settings — require_user).
function RvolSettings() {
  const [rvol, setRvol] = useState(null)
  const [msg, setMsg] = useState('')
  useEffect(() => { api('/api/rvol-settings').then(setRvol).catch(e => console.error('rvol-settings:', e)) }, [])
  if (!rvol) return null
  return (
    <div className="panel" style={{ marginBottom: 16 }}>
      <div className="panel-h">
        <h2>📊 RVOL Calculation Settings</h2>
        <span className="hint">Configure how Relative Volume is calculated</span>
      </div>
      <div className="panel-b">
        {msg && <div className="banner toast ok">{msg}</div>}
        <p className="note" style={{ marginBottom: 16 }}>
          These settings control how RVOL (Relative Volume) is calculated for opportunities.
          Changes apply to both ORB and SMC scanners on next restart.
        </p>
        <div className="settings-grid">
          <div className="field">
            <label>Anchor Timeframe</label>
            <Select value={rvol.anchor_timeframe || 'day'} width={'100%'}
              onChange={(val) => setRvol({ ...rvol, anchor_timeframe: val })}
              options={[{ value: 'day', label: 'Day (Default)' }]} />
            <p className="note" style={{ marginTop: 8 }}>
              Time period for volume comparison. "Day" compares to the same time on previous days.
              (Session/Week/Month anchors are coming soon.)
            </p>
          </div>
          <div className="field">
            <label>Length (Lookback Period)</label>
            <input type="number" min="1" max="100" value={rvol.length ?? 10}
              onChange={ev => setRvol({ ...rvol, length: parseInt(ev.target.value) || 10 })} />
            <p className="note" style={{ marginTop: 8 }}>Number of previous periods to compare against. Default: 10 days.</p>
          </div>
          <div className="field">
            <label>Calculation Mode</label>
            <div className="note" style={{ marginTop: 4 }}>
              Set <strong>per strategy</strong> (not configurable): <strong>ORB uses Per-Bar</strong> — a
              breakout bar's volume conviction — and <strong>SMC uses Cumulative</strong> — the day's
              accumulation/distribution context. Each is calibrated to how that strategy reads volume, so
              there's no single toggle.
            </div>
          </div>
        </div>
        <div style={{ marginTop: 16 }}>
          <button className="btn primary" onClick={async () => {
            try {
              const result = await api('/api/rvol-settings', { method: 'PUT', body: rvol })
              setRvol(result); setMsg('RVOL settings saved. Restart scanner to apply changes.'); setTimeout(() => setMsg(''), 5000)
            } catch (e) { setMsg('Error: ' + e.message) }
          }}>Save RVOL settings</button>
          <span style={{ marginLeft: 12, color: 'var(--faint)', fontSize: 13 }}>Scanner restart required for changes to take effect</span>
        </div>
      </div>
    </div>
  )
}

// Per-user EMA crossover settings (/api/ema-settings — require_user).
function EmaSettings() {
  const [ema, setEma] = useState(null)
  const [msg, setMsg] = useState('')
  useEffect(() => { api('/api/ema-settings').then(setEma).catch(e => console.error('ema-settings:', e)) }, [])
  if (!ema) return null
  return (
    <div className="panel" style={{ marginBottom: 16 }}>
      <div className="panel-h"><h2>📈 EMA Crossover Settings</h2></div>
      <div className="panel-b">
        {msg && <div className="banner toast ok">{msg}</div>}
        <p className="note" style={{ marginBottom: 16 }}>
          Two EMAs on the Debug tab (and EMA trend). EMA fast crossing above the slow is bullish;
          below is bearish. Defaults: 5 / 20, Close, offset 0.
        </p>
        <div className="settings-grid">
          <div className="field">
            <label>Fast EMA Length</label>
            <input type="number" min="1" max="200" value={ema.fast_length ?? 5}
              onChange={ev => setEma({ ...ema, fast_length: parseInt(ev.target.value) || 5 })} />
            <p className="note" style={{ marginTop: 8 }}>Shorter EMA (default 5).</p>
          </div>
          <div className="field">
            <label>Slow EMA Length</label>
            <input type="number" min="1" max="200" value={ema.slow_length ?? 20}
              onChange={ev => setEma({ ...ema, slow_length: parseInt(ev.target.value) || 20 })} />
            <p className="note" style={{ marginTop: 8 }}>Longer EMA (default 20).</p>
          </div>
          <div className="field">
            <label>Source</label>
            <Select value={ema.source || 'close'} width={'100%'}
              onChange={(val) => setEma({ ...ema, source: val })}
              options={[
                { value: 'close', label: 'Close (Default)' },
                { value: 'open', label: 'Open' },
                { value: 'high', label: 'High' },
                { value: 'low', label: 'Low' },
                { value: 'hl2', label: 'HL2 (median)' },
                { value: 'hlc3', label: 'HLC3 (typical)' },
                { value: 'ohlc4', label: 'OHLC4 (average)' },
              ]} />
            <p className="note" style={{ marginTop: 8 }}>Price the EMA is computed on.</p>
          </div>
          <div className="field">
            <label>Offset</label>
            <input type="number" min="0" max="100" value={ema.offset ?? 0}
              onChange={ev => setEma({ ...ema, offset: parseInt(ev.target.value) || 0 })} />
            <p className="note" style={{ marginTop: 8 }}>Shift the EMA back by N bars (default 0).</p>
          </div>
        </div>
        <div style={{ marginTop: 16 }}>
          <button className="btn primary" onClick={async () => {
            try {
              const result = await api('/api/ema-settings', { method: 'PUT', body: ema })
              setEma(result); setMsg('EMA settings saved.'); setTimeout(() => setMsg(''), 5000)
            } catch (e) { setMsg('Error: ' + e.message) }
          }}>Save EMA settings</button>
        </div>
      </div>
    </div>
  )
}
