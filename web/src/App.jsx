import React, { useEffect, useRef, useState } from 'react'
import { BrowserRouter, Routes, Route, NavLink, Navigate, useNavigate, useLocation } from 'react-router-dom'
import { api } from './api.js'
import { Select } from './ui.jsx'
import { useViewMode, setViewMode, initViewMode } from './viewmode.js'
import { useUpdateAvailable } from './useAppVersion.js'
import { initAnalytics, identify, resetIdentity, pageview, track, markPending, takePending } from './analytics.js'
import Login from './Login.jsx'
import Radar from './Radar.jsx'
import SMCRadar from './SMCRadar.jsx'
import DebugRadar from './DebugRadar.jsx'
import StockDay from './StockDay.jsx'
import Watchlist from './Watchlist.jsx'
import Trades from './Trades.jsx'
import AutoTrade from './AutoTrade.jsx'
import Brokers from './Brokers.jsx'
import { FyersAppCheck, FyersAppPicker } from './FyersApp.jsx'
import Alerts from './Alerts.jsx'
import Insights from './Insights.jsx'
import Journal from './Journal.jsx'
import Swing from './Swing.jsx'
import Simulation from './Simulation.jsx'
import Family from './Family.jsx'
import Landing from './Landing.jsx'
import Support from './Support.jsx'
import Preferences from './Preferences.jsx'
import { BrowserNotifier } from './notifier.jsx'

function ViewModeToggle({ sim }) {
  const mode = useViewMode()
  if (sim) return <span className="chip CONFIRMED" style={{ marginRight: 12 }}>🎓 Simulation</span>
  return (
    <div className="modepill" title="Which trades all screens show">
      <button className={mode === 'paper' ? 'on' : ''} onClick={() => setViewMode('paper')}>Paper</button>
      <button className={mode === 'live' ? 'on live' : ''} onClick={() => setViewMode('live')}>Actual</button>
    </div>
  )
}

const NAV = [['/radar', 'Radar'], ['/smc-radar', 'SMC Radar'], ['/debug', 'Debug'], ['/stock', 'Stock day'], ['/watchlist', 'Watchlist'], ['/trades', 'Trades'], ['/swing', 'Swing'], ['/journal', 'Journal'], ['/insights', 'Insights']]
const ACCOUNT_PATHS = ['/brokers', '/alerts', '/family', '/auto-trade', '/preferences']

export default function App() {
  const [user, setUser] = useState(undefined)
  const loadedOnce = useRef(false)   // have we ever gotten a definitive answer from /api/me?
  // Logging out. While this is set, nothing may put a user back on screen: a /api/me reply that was
  // already on its way when the session was cleared used to re-mount the signed-in app for a few seconds,
  // on a session that no longer existed - every page then drew its "no data" state (the radar's said
  // "Demo") until the next /api/me poll noticed.
  const signingOutRef = useRef(false)
  const [signingOut, setSigningOut] = useState(false)
  const loadMe = async () => {
    if (signingOutRef.current) return
    try {
      const r = await api('/api/me')
      if (signingOutRef.current) return      // logged out while this request was in flight: ignore it
      loadedOnce.current = true
      if (r.__unauth) { setUser(null); return }   // a real 401 — genuinely logged out
      initViewMode(r.trading_mode)   // a live account opens in Actual on a browser with no earlier choice
      setUser(r); identify(r)
      const signin = takePending('signin')     // set by the Login page just before the sign-in redirect
      if (signin) track('sign_in_completed', { method: signin, new_user: !r.onboarded })
    } catch {
      // Transient network/timeout/5xx (common on mobile under load): do NOT flip to the marketing
      // page — that briefly logs out a signed-in user. Keep whatever we have; if we've never loaded
      // successfully, stay on "Loading…" and retry so we don't get stuck or flash the landing page.
      if (!loadedOnce.current) setTimeout(loadMe, 1500)
    }
  }
  // Keep the user fresh so changes (e.g. toggling simulation) reflect immediately (event) and as a
  // fallback on a timer.
  useEffect(() => {
    initAnalytics(); loadMe()
    const t = setInterval(loadMe, 6000)
    const onChange = () => loadMe()
    window.addEventListener('rr-me-changed', onChange)
    return () => { clearInterval(t); window.removeEventListener('rr-me-changed', onChange) }
  }, [])

  const logout = async () => {
    signingOutRef.current = true
    setSigningOut(true)                      // take the signed-in app off screen at once
    track('signed_out')
    try { await api('/auth/logout', { method: 'POST' }) } catch { /* the reload below settles it */ }
    resetIdentity()
    // A full reload, not a state change: it stops every poll, stream and in-flight reply of the signed-in
    // app, so none of them can act on (or re-create) the session after it has been cleared.
    window.location.replace('/')
  }

  if (signingOut) return <div className="center">Signing out…</div>
  if (user === undefined) return <div className="center">Loading…</div>

  return (
    <BrowserRouter>
      <RouteTracker />
      <UpdateBanner />
      {user === null ? (
        <Routes>
          <Route path="/login" element={<Login onDevLogin={async () => { await api('/auth/dev-login', { method: 'POST' }); loadMe() }} />} />
          <Route path="/" element={<Landing />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      ) : !user.onboarded ? (
        <Onboarding onDone={loadMe} />
      ) : (
        <Shell user={user} onLogout={logout} />
      )}
    </BrowserRouter>
  )
}

// Shows a one-tap reload prompt when a newer build has been deployed while this tab was open, so users
// aren't left running stale JS until they happen to refresh. (version detection: useAppVersion.js)
function UpdateBanner() {
  const stale = useUpdateAvailable()
  if (!stale) return null
  return (
    <div className="updatebar">
      <span>✨ A new version is available.</span>
      <button onClick={() => window.location.reload()}>Update now</button>
    </div>
  )
}

// Fires a PostHog $pageview on every SPA route change (no-op without an analytics key).
function RouteTracker() {
  const loc = useLocation()
  useEffect(() => { pageview() }, [loc.pathname])
  return null
}

// Shows a 'new' dot on the Trades / Journal tabs when a new order / journal row appeared since the user
// last opened that tab. Polls the cheap /api/activity (latest ids), remembers what was seen per user in
// localStorage, and clears the dot the moment the user is on that tab.
function useActivityDots(user) {
  const loc = useLocation()
  const uid = user?.id
  const [activity, setActivity] = useState(null)   // {trades, journal} latest ids; null until first poll
  const [seen, setSeen] = useState(null)           // {trades, journal} last-seen ids
  const key = uid ? 'rr_seen_activity_' + uid : null
  const save = (s) => { try { if (key) localStorage.setItem(key, JSON.stringify(s)) } catch {} }

  useEffect(() => { setActivity(null); setSeen(null) }, [uid])   // reset on user switch

  useEffect(() => {
    if (!uid) return
    let alive = true
    const poll = () => api('/api/activity').then(a => { if (alive) setActivity(a) }).catch(() => {})
    poll(); const t = setInterval(poll, 15000)
    return () => { alive = false; clearInterval(t) }
  }, [uid])

  // Initialise `seen` once we have activity: from localStorage, else baseline to current so pre-existing
  // rows don't light the dot on first load — only NEW rows after this point do.
  useEffect(() => {
    if (!uid || !activity || seen !== null) return
    let s = null
    try { s = JSON.parse(localStorage.getItem(key) || 'null') } catch {}
    if (!s) { s = { ...activity }; save(s) }
    setSeen(s)
  }, [uid, activity, seen, key])

  // Clear the dot for whichever tab the user is currently on.
  useEffect(() => {
    if (!activity || !seen) return
    const k = { '/trades': 'trades', '/journal': 'journal' }[loc.pathname]
    if (k && (activity[k] || 0) > (seen[k] || 0)) {
      const s = { ...seen, [k]: activity[k] }; setSeen(s); save(s)
    }
  }, [loc.pathname, activity, seen])

  const a = activity || { trades: 0, journal: 0 }
  const s = seen || a
  return { trades: (a.trades || 0) > (s.trades || 0), journal: (a.journal || 0) > (s.journal || 0) }
}

function Shell({ user, onLogout }) {
  const [menu, setMenu] = useState(false)
  const [support, setSupport] = useState(false)
  const menuRef = useRef(null)
  const nav = useNavigate()
  const loc = useLocation()
  const dots = useActivityDots(user)
  useEffect(() => {
    const close = (e) => { if (menuRef.current && !menuRef.current.contains(e.target)) setMenu(false) }
    document.addEventListener('click', close); return () => document.removeEventListener('click', close)
  }, [])
  const onAccount = ACCOUNT_PATHS.includes(loc.pathname)
  // Every scanner/risk setting is per-user, so "My settings" is open to all roles and there is no
  // separate admin settings page. Only Team management stays admin-only.
  const menuItems = user.is_admin
    ? [['/brokers', 'Broker', '🔗'], ['/alerts', 'Alerts', '🔔'], ['/preferences', 'Practice & alerts', '🎓'], ['/auto-trade', 'My settings', '🎚️'], ['/family', 'Team', '👥']]
    : [['/brokers', 'Broker', '🔗'], ['/alerts', 'Alerts', '🔔'], ['/preferences', 'Practice & alerts', '🎓'], ['/auto-trade', 'My settings', '🎚️']]
  const go = (p) => { setMenu(false); nav(p) }

  return (
    <>
      <div className="appbar">
        <div className="brand" style={{ cursor: 'pointer' }} onClick={() => nav('/radar')}>
          <span className="mark">⚡</span><div>Rockstar&nbsp;Radar<small>NSE intraday</small></div></div>
        <span className="spring" />
        <ViewModeToggle sim={user.sim_enabled} />
        <div ref={menuRef} style={{ position: 'relative' }}>
          <div className="user" onClick={() => setMenu(!menu)}>
            <span className="avatar">{user.picture ? <img src={user.picture} alt="" /> : user.initials}</span>
            <span style={{ fontSize: 13, fontWeight: 600 }}>{user.name}</span>
          </div>
          {menu && (
            <div className="menu">
              <div className="mhead"><div className="nm"><span className="nm-txt">{user.name}</span><span className="rolechip">{user.role}</span></div><div className="em">{user.email}</div></div>
              {menuItems.map(([p, lbl, icon]) => (
                <button key={p} className="mitem" onClick={() => go(p)}><span>{icon}</span>{lbl}</button>
              ))}
              <div className="msep" />
              <button className="mitem" onClick={() => { setMenu(false); setSupport(true); track('support_opened') }}><span>💬</span>Contact &amp; support</button>
              <button className="mitem danger" onClick={onLogout}><span>⎋</span>Log out</button>
            </div>
          )}
        </div>
      </div>

      {support && <Support onClose={() => setSupport(false)} />}

      <div className="wrap">
        {onAccount ? (
          <div className="tabs" style={{ gap: 14 }}>
            <button className="tab" onClick={() => nav('/radar')}>← Back</button>
            <span className="tab active" style={{ cursor: 'default' }}>{menuItems.find(m => m[0] === loc.pathname)?.[1] || 'Account'}</span>
          </div>
        ) : (
          <div className="tabs">
            {NAV.map(([p, lbl]) => (
              <NavLink key={p} to={p} className={({ isActive }) => 'tab' + (isActive ? ' active' : '')}>
                {lbl}{((p === '/trades' && dots.trades) || (p === '/journal' && dots.journal))
                  && <span className="nav-dot" title="New activity since you last viewed" />}
              </NavLink>
            ))}
          </div>
        )}

        <BrowserNotifier />
        <Routes>
          <Route path="/radar" element={<Radar />} />
          <Route path="/smc-radar" element={<SMCRadar />} />
          <Route path="/debug" element={<DebugRadar />} />
          <Route path="/stock" element={<StockDay />} />
          <Route path="/watchlist" element={<Watchlist />} />
          <Route path="/trades" element={<Trades />} />
          <Route path="/journal" element={<Journal />} />
          <Route path="/swing" element={<Swing user={user} />} />
          <Route path="/simulation" element={<Simulation />} />
          <Route path="/insights" element={<Insights />} />
          <Route path="/brokers" element={<Brokers />} />
          <Route path="/alerts" element={<Alerts />} />
          <Route path="/preferences" element={<Preferences />} />
          <Route path="/family" element={user.is_admin ? <Family /> : <Navigate to="/radar" />} />
          <Route path="/auto-trade" element={<AutoTrade />} />
          <Route path="/settings" element={<Navigate to="/auto-trade" replace />} />
          <Route path="*" element={<Navigate to="/radar" />} />
        </Routes>
      </div>
    </>
  )
}

function Onboarding({ onDone }) {
  const [step, setStep] = useState(1)
  const [first, setFirst] = useState('')
  const [last, setLast] = useState('')
  const [platforms, setPlatforms] = useState([])
  const [callback, setCallback] = useState('')
  const [copied, setCopied] = useState(false)
  const [serverIp, setServerIp] = useState('')
  const [forLive, setForLive] = useState(false)   // which FYERS app the steps are shown for
  const [b, setB] = useState({ platform: 'fyers', app_id: '', secret: '' })
  const [manual, setManual] = useState(false)
  const [redirect, setRedirect] = useState('')
  const [testMsg, setTestMsg] = useState(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')

  useEffect(() => {
    api('/api/brokers').then(d => {
      setPlatforms(d.platforms || [])
      setCallback(d.callback_uri || '')
      setServerIp(d.server_ip || '')
      const avail = (d.platforms || []).find(p => p.status === 'available')
      if (avail) setB(x => ({ ...x, platform: avail.id }))
    }).catch(() => {})
  }, [])

  const metaLabel = (platforms.find(p => p.id === b.platform) || {}).label || 'your broker'
  const isOauth = b.platform === 'fyers'
  const copyCallback = async () => {
    try { await navigator.clipboard.writeText(callback); setCopied(true); setTimeout(() => setCopied(false), 1500) } catch { /* blocked */ }
  }
  const test = async () => {
    setTestMsg({ ok: true, t: 'Testing…' })
    try { const r = await api('/api/brokers/test', { method: 'POST', body: { platform: b.platform, app_id: b.app_id, secret: b.secret } }); setTestMsg({ ok: r.ok, t: r.message }) }
    catch (e) { setTestMsg({ ok: false, t: e.message }) }
  }

  // withBroker: save creds (+ redirect for an existing app), mark onboarded, then connect.
  // Auto mode -> hand off to the FYERS login (returns to /brokers?connected=1). Manual mode (user's
  // own redirect) -> land in the app; the login is completed from the Broker page (open + paste).
  const finish = async (withBroker) => {
    setErr('')
    if (withBroker && (!b.app_id.trim() || !b.secret.trim())) {
      setErr('Enter your App ID and Secret, or skip for now.'); return
    }
    if (withBroker && manual && !redirect.trim()) {
      setErr('Enter your app\'s registered redirect URL (or switch to "Register our URL").'); return
    }
    setBusy(true)
    try {
      if (withBroker) await api('/api/brokers', { method: 'PUT', body: { ...b, redirect_uri: manual ? redirect : '' } })
      await api('/api/onboarding', { method: 'POST', body: { first_name: first, last_name: last } })
      track('onboarding_completed', { broker: withBroker ? (manual ? 'manual' : 'auto') : 'skipped' })
      if (withBroker && !manual) {
        markPending('broker_connect', 'first'); track('broker_connect_started', { source: 'onboarding', mode: 'auto', kind: 'first' })
        window.location.href = '/api/brokers/login'; return
      }
      onDone()
    } catch (e) { setErr(e.message); setBusy(false) }
  }

  return (
    <div className="login">
      <div className="card" style={{ maxWidth: step === 1 ? 440 : 560 }}>
        <div className="mark">{step === 1 ? '👋' : '🔗'}</div>
        <h1>{step === 1 ? 'Welcome' : 'Connect your broker'}</h1>
        <p>{step === 1 ? "Let's set up your profile." : 'Connect a broker so the radar can load live market data. You can also do this later.'}</p>
        <div className="steps">Step {step} of 2</div>
        {err && <div className="banner err" style={{ textAlign: 'left' }}>{err}</div>}

        {step === 1 ? (
          <div style={{ textAlign: 'left' }}>
            <div className="field"><label>First name</label><input autoFocus value={first} onChange={e => setFirst(e.target.value)} placeholder="Your first name" /></div>
            <div className="field"><label>Last name</label><input value={last} onChange={e => setLast(e.target.value)} placeholder="Your last name" /></div>
            <button className="btn primary btn-lg" style={{ width: '100%', justifyContent: 'center' }}
              disabled={!first.trim()} onClick={() => { track('onboarding_profile_done'); setStep(2) }}>Continue</button>
          </div>
        ) : (
          <div style={{ textAlign: 'left' }}>
            <div className="field"><label>Platform</label>
              <Select value={b.platform} onChange={v => setB({ ...b, platform: v })} width={'100%'}
                options={platforms.map(p => ({ value: p.id, label: p.label, disabled: p.status !== 'available' }))} /></div>
            {isOauth && <FyersAppPicker live={forLive} setLive={setForLive} ip={serverIp} callback={callback} />}
            <div className="field"><label>App ID</label><input value={b.app_id} onChange={e => setB({ ...b, app_id: e.target.value })} placeholder={forLive ? 'e.g. ABCD1234-200' : 'e.g. ABCD1234-100'} />
              {isOauth && <FyersAppCheck live={forLive} appId={b.app_id} />}</div>
            <div className="field"><label>Secret</label><input type="password" value={b.secret} onChange={e => setB({ ...b, secret: e.target.value })} autoComplete="off" placeholder="API secret" /></div>

            {isOauth && (
              <div className="field"><label>How do you want to connect?</label>
                <div className="segmented">
                  <button type="button" className={'seg' + (!manual ? ' on' : '')} onClick={() => setManual(false)}>Register our URL <span className="segsub">recommended</span></button>
                  <button type="button" className={'seg' + (manual ? ' on' : '')} onClick={() => setManual(true)}>I have an app with its own redirect</button>
                </div>
              </div>
            )}

            {!manual ? (
              callback && !isOauth && (
                <div className="field"><label>Redirect URL — add this to your {metaLabel} app</label>
                  <div className="copyfield"><code>{callback}</code>
                    <button type="button" className="btn" onClick={copyCallback}>{copied ? 'Copied' : 'Copy'}</button></div>
                  <div className="hint" style={{ marginTop: 6 }}>We fill this in for you — paste it as the redirect URI in your API app.</div>
                </div>
              )
            ) : (
              <div className="field"><label>Your app's registered redirect URL</label>
                <input value={redirect} onChange={e => setRedirect(e.target.value)} placeholder="http://127.0.0.1:8765/auth/callback" />
                <div className="hint" style={{ marginTop: 6 }}>Use the redirect already set in your app — nothing to change on the broker side. You'll complete the one-time login from the Broker page after this.</div>
              </div>
            )}

            {testMsg && <div className={'banner ' + (testMsg.ok ? 'ok' : 'err')} style={{ textAlign: 'left' }}>{testMsg.t}</div>}

            <div className="row" style={{ gap: 10, flexWrap: 'nowrap' }}>
              <button className="btn outline" style={{ flex: 'none' }} disabled={busy} onClick={test}>Test connection</button>
              <button className="btn primary btn-lg" style={{ flex: 1, justifyContent: 'center' }}
                disabled={busy} onClick={() => finish(true)}>{busy ? 'Working…' : (manual ? 'Save & finish' : 'Connect & finish')}</button>
            </div>
            <div className="row" style={{ marginTop: 10, justifyContent: 'space-between' }}>
              <button className="btn" disabled={busy} onClick={() => setStep(1)}>← Back</button>
              <button className="btn" disabled={busy} onClick={() => finish(false)}>Skip for now</button>
            </div>
          </div>
        )}
      </div>
    </div>
  )
}
