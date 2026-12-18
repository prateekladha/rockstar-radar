import React, { useEffect, useState } from 'react'
import { api } from './api.js'
import { track } from './analytics.js'
import { enableNotify, disableNotify, notifyBlocked, notifyOn, notifySupported, showNotification } from './notifier.jsx'

// User-level preferences, available to EVERY user (not just admins): practice simulation + alerts.
// (Auto-trade settings live on their own "Auto-trade settings" page — not duplicated here.)
export default function Preferences() {
  return (
    <>
      <SimulationSettings />
      <NotificationsSettings />
      <BrowserNotifySettings />
    </>
  )
}

function SimulationSettings() {
  const [m, setM] = useState(null)
  const [msg, setMsg] = useState('')
  useEffect(() => { api('/api/me').then(setM).catch(() => {}) }, [])
  if (!m) return null
  const okTime = (t) => /^([01]?\d|2[0-3]):[0-5]\d$/.test(String(t))
  const patch = async (body) => {
    try {
      setM(await api('/api/me', { method: 'PATCH', body })); setMsg('Saved')
      window.dispatchEvent(new Event('rr-me-changed'))   // update the Paper/Actual toggle instantly
    } catch (e) { setMsg(e.message) }
  }
  const reset = async () => {
    if (!window.confirm('Reset the practice simulation? This deletes ALL your simulation trades and P&L and starts a fresh session. Your real paper/live trades are not affected.')) return
    try { const r = await api('/api/sim/reset', { method: 'POST' }); setMsg(`Simulation reset — cleared ${r.deleted} practice trades.`); track('simulation_reset') }
    catch (e) { setMsg(e.message) }
  }
  const on = !!m.sim_enabled
  return (
    <div className="panel" style={{ marginBottom: 16 }}>
      <div className="panel-h"><h2>🎓 Practice simulation</h2>
        <span className="hint">A synthetic market to learn + test — no broker, no live wait</span></div>
      <div className="panel-b">
        {msg && <div className="banner ok" style={{ marginBottom: 12 }}>{msg}</div>}
        <label className="toggle" style={{ marginBottom: 14 }}>
          <input type="checkbox" checked={on} onChange={e => { track('practice_simulation_toggled', { enabled: e.target.checked }); patch({ sim_enabled: e.target.checked }) }} />
          <span><strong>Simulation feed</strong> — replaces your radar with an accelerated synthetic session</span>
        </label>
        <div className="row" style={{ alignItems: 'flex-start', opacity: on ? 1 : .55 }}>
          <div className="field" style={{ flex: 1 }}><label>Session start</label>
            <input value={m.sim_start} disabled={!on}
              onChange={e => setM({ ...m, sim_start: e.target.value })}
              onBlur={e => okTime(e.target.value) && patch({ sim_start: e.target.value })} placeholder="09:15" />
          </div>
          <div className="field" style={{ flex: 1 }}><label>Session end</label>
            <input value={m.sim_end} disabled={!on}
              onChange={e => setM({ ...m, sim_end: e.target.value })}
              onBlur={e => okTime(e.target.value) && patch({ sim_end: e.target.value })} placeholder="15:30" />
          </div>
          <div className="field" style={{ flex: 1 }}><label>Speed (× real-time)</label>
            <input inputMode="numeric" value={m.sim_speed} disabled={!on}
              onChange={e => setM({ ...m, sim_speed: e.target.value.replace(/[^\d]/g, '') })}
              onBlur={e => patch({ sim_speed: e.target.value })} placeholder="10" />
          </div>
        </div>
        <p className="note" style={{ marginTop: 8 }}>
          The session you set plays through the real algo once at your chosen speed (e.g. 09:15–15:30 at 10× ≈ 40 min), producing live opening-range breakouts and retest signals. When it reaches the end time it <strong>ends like a real intraday session</strong> — open positions are squared off and the Radar shows “Complete”. Toggle simulation off then on (or hit Reset) to run another session. To watch the algo trade it, set ORB or SMC to <strong>Auto</strong> (or <strong>Semi</strong> to confirm each one) under <strong>My settings → How trades are placed</strong>. Simulation is always <strong>paper</strong> — no broker or money involved.
        </p>
        <div style={{ marginTop: 14, borderTop: '1px solid var(--border)', paddingTop: 14 }}>
          <button className="btn danger" onClick={reset}>↻ Reset simulation</button>
          <p className="note" style={{ marginTop: 6 }}>Clears all your practice trades &amp; P&L and restarts a fresh session. Your real paper/live trades are never touched.</p>
        </div>
      </div>
    </div>
  )
}

function BrowserNotifySettings() {
  const [on, setOn] = useState(notifyOn())
  const [msg, setMsg] = useState('')
  if (!notifySupported()) return null
  const turnOn = async () => {
    let ok = await enableNotify()
    let why = notifyBlocked()
      ? 'Notifications are blocked for this site in your browser. Allow them in the site settings (the icon left of the address bar), then try again.'
      : 'Notifications were not allowed. Click Turn on again and choose Allow when your browser asks.'
    if (ok && !showNotification('Browser notifications are on', 'You will see new tickets, fills and closes here.', 'rr-test')) {
      // Permission given, yet the browser cannot show one from a page (Chrome on Android): never claim it is on.
      disableNotify(); ok = false
      why = 'This browser cannot show notifications from a web page (Chrome on Android, for one). Use the Telegram alerts on this device.'
    }
    setOn(ok); setMsg(ok ? '' : why)
    track('browser_notify_toggled', { enabled: !!ok })
  }
  const turnOff = () => { disableNotify(); setOn(false); setMsg(''); track('browser_notify_toggled', { enabled: false }) }
  return (
    <div className="panel" style={{ marginBottom: 16 }}>
      <div className="panel-h"><h2>Browser notifications</h2><span className="hint">On this browser only</span></div>
      <div className="panel-b">
        {msg && <div className="banner warn" style={{ marginBottom: 12 }}>{msg}</div>}
        <p className="note" style={{ marginTop: 0 }}>
          A desktop notification when a trade is <b>waiting for your Confirm</b>, when an entry <b>fills</b> and when a
          position <b>closes</b>. They appear while this site is open in any tab of this browser, even in the background.
          When the site is closed nothing is sent — use the Telegram alerts for that.
        </p>
        <div className="row" style={{ gap: 8, marginTop: 12 }}>
          {on
            ? <><button className="btn" onClick={turnOff}>Turn off</button>
                <button className="btn" onClick={() => showNotification('Test notification', 'This is how a trade event will look.', 'rr-test')}>Send a test</button>
                <span className="faint" style={{ alignSelf: 'center' }}>On for this browser</span></>
            : <button className="btn primary" onClick={turnOn}>Turn on</button>}
        </div>
      </div>
    </div>
  )
}

function NotificationsSettings() {
  const [chat, setChat] = useState(null)
  const [msg, setMsg] = useState('')
  useEffect(() => { api('/api/me').then(m => setChat(m.telegram_chat_id || '')).catch(() => {}) }, [])
  if (chat === null) return null
  const save = async () => {
    try { const m = await api('/api/me', { method: 'PATCH', body: { telegram_chat_id: chat } }); setChat(m.telegram_chat_id || ''); setMsg('Saved'); track('login_reminder_saved', { enabled: !!m.telegram_chat_id }) }
    catch (e) { setMsg(e.message) }
  }
  return (
    <div className="panel" style={{ marginBottom: 16 }}>
      <div className="panel-h"><h2>Notifications</h2><span className="hint">Daily reconnect reminder on Telegram</span></div>
      <div className="panel-b">
        {msg && <div className="banner ok" style={{ marginBottom: 12 }}>{msg}</div>}
        <div className="field" style={{ maxWidth: 360 }}>
          <label>Your Telegram chat ID (optional)</label>
          <input value={chat} onChange={e => setChat(e.target.value.replace(/[^\d-]/g, ''))} placeholder="e.g. 123456789" />
          <p className="note" style={{ marginTop: 8 }}>Get a daily reminder to log in to your broker before the market opens. Message our Telegram bot, send <code>/start</code>, and it replies with your chat ID. Leave blank to turn off.</p>
        </div>
        <div style={{ marginTop: 12 }}><button className="btn primary" onClick={save}>Save</button></div>
      </div>
    </div>
  )
}
