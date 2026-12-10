import React, { useEffect, useRef, useState } from 'react'
import { createChart } from 'lightweight-charts'
import { api, bare } from './api.js'

const TFS = ['1m', '5m', '15m']
const TV_INT = { '1m': '1', '5m': '5', '15m': '15' }
// lightweight-charts renders axis labels in UTC; shift the series into IST so 09:15 reads 09:15
// (and the day doesn't appear to "end at 09:55" — that was 15:25 IST shown as 09:55 UTC).
const IST = 5.5 * 3600

// TradingView's symbol for an NSE stock is "NSE:SBIN" - no "-EQ" suffix, and "&" / "-" become "_"
// (M&M -> NSE:M_M, BAJAJ-AUTO -> NSE:BAJAJ_AUTO). With an unknown symbol TradingView ignores the whole
// link, including the interval, and opens its default daily chart.
export const tvSymbol = (symbol) => 'NSE:' + bare(String(symbol || '')).replace(/^NSE:/, '').replace(/[^A-Za-z0-9]/g, '_')

export default function Chart({ symbol, levels, day, onClose }) {
  const box = useRef(null)
  const [tf, setTf] = useState('5m')
  const [err, setErr] = useState('')
  const [partial, setPartial] = useState('')

  const [live, setLive] = useState(false)

  useEffect(() => {
    let chart, series, disposed = false, timer = null, lines = []
    let last = null                       // the right-most candle (UTC epoch time), kept current by the live price
    const step = { '1m': 60, '5m': 300, '15m': 900 }[tf]
    const url = '/api/chart/' + encodeURIComponent(symbol) + '?tf=' + tf
      + (levels?.entry ? '&base=' + levels.entry : '') + (day ? '&day=' + encodeURIComponent(day) : '')
    setErr(''); setPartial(''); setLive(false)

    const draw = (d) => {
      if (!chart) {
        chart = createChart(box.current, {
          width: box.current.clientWidth, height: 400,
          layout: { background: { color: 'transparent' }, textColor: '#97a4ba' },
          grid: { vertLines: { color: '#1a2130' }, horzLines: { color: '#1a2130' } },
          timeScale: { timeVisible: true, borderColor: '#2c3650' },
          rightPriceScale: { borderColor: '#2c3650' },
          crosshair: { mode: 1 },
          handleScroll: true, handleScale: true,
        })
        series = chart.addCandlestickSeries({ upColor: '#22c55e', downColor: '#f43f5e',
          wickUpColor: '#22c55e', wickDownColor: '#f43f5e', borderVisible: false })
        const onResize = () => box.current && chart.applyOptions({ width: box.current.clientWidth })
        window.addEventListener('resize', onResize)
        chart._cleanup = () => window.removeEventListener('resize', onResize)
        series.setData(d.candles.map(c => ({ ...c, time: c.time + IST })))
        chart.timeScale().fitContent()      // only on first draw: later refreshes must not undo your zoom/pan
      } else {
        series.setData(d.candles.map(c => ({ ...c, time: c.time + IST })))
      }
      lines.forEach(l => series.removePriceLine(l)); lines = []
      const line = (price, color, title) => { if (price) lines.push(series.createPriceLine({
        price: Number(price), color, lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title })) }
      line(d.or_high, '#8bbaff', 'OR H'); line(d.or_low, '#8bbaff', 'OR L')
      if (levels) { line(levels.entry, '#e7edf5', 'Entry'); line(levels.stop, '#f43f5e', 'Stop'); line(levels.target, '#22c55e', 'Target') }
      last = { ...d.candles[d.candles.length - 1] }
    }
    // Move the last candle with the live price; start a new candle when the clock crosses a bar boundary
    // before the next candle refresh arrives.
    const tick = (ltp) => {
      if (!series || !last || !ltp) return
      const bar = Math.floor(Date.now() / 1000 / step) * step
      // a new bar only when it directly follows the last one (never across a gap such as overnight)
      if (bar > last.time && bar - last.time <= step * 3) last = { time: bar, open: ltp, high: ltp, low: ltp, close: ltp }
      else last = { ...last, close: ltp, high: Math.max(last.high, ltp), low: Math.min(last.low, ltp) }
      series.update({ ...last, time: last.time + IST })
    }
    let drawn = false
    let emptyRetries = 0                 // a past-day chart that came back empty gets a few more tries
    const load = async () => {
      const d = await api(url).catch(() => null)
      if (disposed || !box.current) return
      if (!d) {
        // A failed request (network blip, 502): keep whatever is drawn and simply try again.
        if (!drawn) setErr('Could not load chart. Retrying…')
        timer = setTimeout(load, 5000)
        return
      }
      if (d.candles && d.candles.length) {
        if (!drawn) {
          // The chart box is hidden while a message is showing; reveal it first so it has a width.
          setErr('')
          box.current.style.display = 'block'
        }
        setPartial(d.partial ? (d.reason || 'Showing only the candles the scanner recorded.') : '')
        draw(d)
        tick(d.ltp)
        drawn = true
      } else if (!drawn) {
        setErr(d.reason || 'No candles were recorded for this stock on this day.')
      }
      setLive(!!d.live)
      // While the session is open keep the chart current without reopening it - including a chart opened
      // before the first candle of the day exists. After the close, stop.
      if (d.live) timer = setTimeout(load, 4000)
      // Not a live session and nothing drawn yet (e.g. the server was briefly busy): try a few more times
      // instead of leaving a message that says "retrying" while nothing retries.
      // The same when only the scanner's few candles came back: keep trying for the full session.
      else if ((!drawn || d.partial) && emptyRetries++ < 3) timer = setTimeout(load, 5000)
    }
    load()
    return () => { disposed = true; if (timer) clearTimeout(timer); if (chart) { chart._cleanup?.(); chart.remove() } }
  }, [symbol, tf, day])

  const tvUrl = 'https://www.tradingview.com/chart/?symbol=' + encodeURIComponent(tvSymbol(symbol)) + '&interval=' + TV_INT[tf]
  return (
    <div className="scrim" onClick={onClose}>
      <div className="modal" style={{ maxWidth: 860 }} onClick={e => e.stopPropagation()}>
        <div className="panel-h"><h2>{bare(symbol)}</h2>
          <div className="tf-tabs">{TFS.map(t => (
            <button key={t} className={'tf' + (t === tf ? ' active' : '')} onClick={() => setTf(t)}>{t}</button>))}</div>
          {live && <span className="hint" role="status" title="Updating automatically" style={{ marginLeft: 10, color: '#22c55e' }}>● Live</span>}
          <span className="spring" />
          <a href={tvUrl} target="_blank" rel="noreferrer">TradingView ↗</a>
          <button className="btn" style={{ marginLeft: 12 }} onClick={onClose}>Close</button></div>
        <div className="panel-b">
          {err && <div className="empty" role="status">{err}</div>}
          {/* always mounted, so a chart that had nothing to show yet can start drawing when candles arrive */}
          <div ref={box} style={{ width: '100%', display: err ? 'none' : 'block' }} />
          {partial && !err && <p className="note" role="status">Partial chart: {partial}</p>}
          <p className="note">Drag to pan, scroll to zoom. Blue = opening range; white/red/green = your entry/stop/target.</p>
        </div>
      </div>
    </div>
  )
}
