// Which FYERS app a user needs, shown on the first-time setup and on the Broker page.
import React, { useState } from 'react'

const FYERS_DASHBOARD = 'https://fyers.in/web/api-dashboard/user-apps'

function CopyField({ value }) {
  const [done, setDone] = useState(false)
  const copy = async () => {
    try { await navigator.clipboard.writeText(value); setDone(true); setTimeout(() => setDone(false), 1500) } catch { /* clipboard blocked */ }
  }
  return (
    <div className="copyfield" style={{ marginTop: 6 }}>
      <code>{value}</code>
      <button type="button" className="btn" onClick={copy}>{done ? 'Copied' : 'Copy'}</button>
    </div>)
}

// FYERS has two kinds of app and only one of them may place orders: say which one is needed BEFORE it is created.
function Steps({ live, ip, callback, teamLink }) {
  const dash = <a href={FYERS_DASHBOARD} target="_blank" rel="noreferrer">FYERS API dashboard</a>
  if (!live) return (
    <ol className="fysteps">
      <li>Open the {dash} and click <b>Create non-trading app</b>.</li>
      <li>Give it a name and this redirect URL:<CopyField value={callback} /></li>
      <li>Accept the terms and click <b>Create</b>. Copy the <b>App ID</b> and <b>Secret</b> into the form below.</li>
    </ol>)
  return (
    <>
      <div className="banner warn" style={{ margin: '12px 0 0' }}>
        <b>Live orders are not possible for every account.</b> FYERS registers an IP address to one user only. If it says
        ours is already in use, live orders through Rockstar Radar will not work for you. The only exception FYERS
        makes is for a spouse, dependent parents and dependent children, after a signed declaration
        (<a href="https://support.fyers.in/portal/en/kb/articles/how-to-enable-a-common-static-ip-address-for-family-members-retail-algo-regulations" target="_blank" rel="noreferrer">FYERS's family rule</a>).
        Signals and paper trading work for everyone.
      </div>
      <ol className="fysteps">
        <li>Open the {dash}. Under <b>My apps</b>, open the <b>Algo Trading App</b>. FYERS gives each user one.</li>
        <li><b>Primary IP address</b>: enter our server's address. Orders are sent from it, not from your computer.
          {ip ? <CopyField value={ip} /> : <div className="hint">Ask the Rockstar Radar administrator for this address before you start.</div>}
          <div className="hint" style={{ marginTop: 6 }}>Check it before you save: FYERS lets you change it only once in 7 days. The secondary IP can stay empty.</div></li>
        <li><b>Redirect URL</b>:<CopyField value={callback} /></li>
        <li>Check that <b>Order Placement</b> is in the app's permissions, accept the terms and click <b>Activate</b>.</li>
        <li>Copy the new <b>App ID</b> (it ends in <b>-200</b>) and <b>Secret</b> into the form below, then connect.</li>
        <li>When you are ready, an admin switches the account from Paper to Live on the {teamLink ? <a href="/family">Team</a> : 'Team'} page.</li>
      </ol>
    </>)
}

export function FyersAppPicker({ live, setLive, ...rest }) {
  return (
    <div className="field">
      <label>What do you want to use it for?</label>
      <div className="segmented">
        <button type="button" aria-pressed={!live} className={'seg' + (!live ? ' on' : '')} onClick={() => setLive(false)}>Signals and paper trading <span className="segsub">FYERS non-trading app</span></button>
        <button type="button" aria-pressed={live} className={'seg' + (live ? ' on' : '')} onClick={() => setLive(true)}>Live orders too <span className="segsub">FYERS trading app + IP address</span></button>
      </div>
      <Steps live={live} {...rest} />
    </div>)
}

// Says it while the App ID is being typed, not after FYERS has refused an order.
export function FyersAppCheck({ live, appId }) {
  const id = (appId || '').trim()
  if (!live || !/-\d{3}$/.test(id) || id.endsWith('-200')) return null
  return <div className="err-txt" style={{ marginTop: 6 }}>This App ID is not a trading app: those end in -200. FYERS will refuse orders from it.</div>
}
