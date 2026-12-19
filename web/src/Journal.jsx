import React, { useEffect, useState } from 'react'
import { api, fmtDateTime } from './api.js'
import { Pager } from './Watchlist.jsx'
import Replay from './Replay.jsx'
import Chart from './Chart.jsx'
import { Select, SearchInput, Chip, label, useNewRowHighlight } from './ui.jsx'
import { useStream } from './stream.js'
import { track } from './analytics.js'
import { useViewMode } from './viewmode.js'

const BOOK = { live: 'actual trades', paper: 'paper trades', sim: 'practice trades' }
const fmtDay = (d) => { try { return new Date(d + 'T00:00:00').toLocaleDateString('en-IN', { weekday: 'short', day: '2-digit', month: 'short' }) } catch { return d } }

export default function Journal() {
  const [data, setData] = useState(null)
  const [day, setDay] = useState('')
  const [f, setF] = useState({ q: '', side: '' })
  const [view, setView] = useState('tradeable')  // 'tradeable' or 'all' — applied server-side
  const [sort, setSort] = useState('time')        // 'time' (newest first) or 'score' — server-side
  const [page, setPage] = useState(1)
  const [open, setOpen] = useState(null)       // row whose timeline is expanded
  const [replayFor, setReplayFor] = useState(null)
  const [chartFor, setChartFor] = useState(null)
  const mode = useViewMode()                   // the "traded" chip is about ONE book: the Paper / Actual view

  const load = async () => {
    const p = new URLSearchParams({ ...f, view, sort, page, page_size: 25, mode })
    if (day) p.set('day', day)
    const d = await api('/api/journal?' + p.toString())
    setData(d)
    if (!day && d.day) setDay(d.day)
  }
  // Re-run on any filter/sort/page/day change; also poll gently so new live signals surface (and blink).
  useEffect(() => { const t = setTimeout(load, 250); return () => clearTimeout(t) }, [f, view, sort, page, day, mode])
  // Live updates via SSE (replaces the 20s poll). The current filters/page flow to the stream so the
  // pushed page matches what's on screen; the REST load stays as the fallback.
  useStream('journal', { q: f.q, side: f.side, view, sort, page, day, mode }, setData, { fallback: load })

  // Blink rows that just appeared on this same day/view/sort/filter (e.g. a fresh signal from the poll).
  const hot = useNewRowHighlight(data && data.items,
    { resetKey: `${day}|${view}|${sort}|${f.q}|${f.side}` })

  if (!data) return <div className="empty">Loading…</div>
  // A stream hiccup can push a payload without the list envelope (e.g. a transient {error}); render the
  // loading state rather than crash on data.items.length. The REST fallback refills on the next tick.
  if (!Array.isArray(data.items)) return <div className="empty">Loading…</div>

  const pages = data.pages || Math.max(1, Math.ceil(data.total / data.page_size))
  const dayOpts = (data.days && data.days.length ? data.days : [data.day]).map(d => ({ value: d, label: fmtDay(d) }))
  const viewOpts = [
    { value: 'tradeable', label: 'Tradeable only' },
    { value: 'all', label: 'All signals' }
  ]
  const sortOpts = [
    { value: 'time', label: 'Newest first' },
    { value: 'score', label: 'Highest score' }
  ]

  return (
    <div className="panel">
      <div className="panel-h"><h2>Daily journal</h2>
        <span className="hint">Every opportunity the radar flagged — and the ones you traded
          {data.book ? ` (${BOOK[data.book] || data.book})` : ''}</span></div>
      <div className="panel-b">
        <div className="filterbar">
          <Select value={view} onChange={v => { setPage(1); setView(v) }} options={viewOpts} width={160} />
          <Select value={sort} onChange={v => { setPage(1); setSort(v) }} options={sortOpts} width={160} />
          <Select value={day} onChange={v => { setPage(1); setDay(v) }} options={dayOpts} width={180} />
          <SearchInput value={f.q} onChange={v => { setPage(1); setF({ ...f, q: v }) }} placeholder="Search symbol…" />
          <Select value={f.side} onChange={v => { setPage(1); setF({ ...f, side: v }) }} width={140}
            options={[{ value: '', label: 'Both sides' }, { value: 'LONG', label: 'Long' }, { value: 'SHORT', label: 'Short' }]} />
          <span className="spring" />
          <span className="dim" style={{ fontSize: 13 }}>
            {data.total} {view === 'all' ? 'signals' : 'tradeable'}
          </span>
        </div>

        {data.items.length === 0 ? (
          <div className="empty">
            {view === 'tradeable'
              ? 'No tradeable signals (CONFIRMED/RETEST_READY) for this day. Switch to "All signals" to see pre-signals (READY/BREAKOUT_PENDING).'
              : 'No signals match your filters. The journal fills up live during market hours once your broker is connected.'}
          </div>
        ) : (
          <div className="tbl-wrap" style={{ maxHeight: 'none' }}>
            <table>
              <thead><tr>
                <th>Symbol</th><th>Via</th><th>Side</th><th>Best signal</th><th className="num">Score</th>
                <th className="num">Entry / Stop / Target</th><th className="num">R:R</th><th>Acted</th><th></th>
              </tr></thead>
              <tbody>
                {data.items.map(s => (
                  <React.Fragment key={s.id}>
                    <tr className={hot.has(s.id) ? 'row-new' : undefined}>
                      <td className="sym-cell">{(s.symbol || '').split(':').pop().replace('-EQ', '')}</td>
                      <td><span className={'chip via-' + (s.via || 'ORB')}>{s.via || 'ORB'}</span></td>
                      <td><span className={'chip ' + (s.side === 'LONG' ? 'CONFIRMED' : 'WATCH')}>{label(s.side)}</span></td>
                      <td><Chip state={s.state} prov={s.provisional} />
                        {s.outcome === 'withdrawn' && <span className="chip WATCH" style={{ marginLeft: 6 }}
                          title="This retest was announced on a live candle and then withdrawn: the official candle did not confirm it.">Retest withdrawn</span>}
                        {s.outcome === 'retracted' && <span className="chip WATCH" style={{ marginLeft: 6 }}
                          title="This signal was announced on a live candle and then retracted: the official candle did not confirm it.">Retracted</span>}</td>
                      <td className="num">{s.score}</td>
                      <td className="num">{s.entry || '—'} / {s.stop || '—'} / {s.target || '—'}</td>
                      <td className="num">{s.net_rr || '—'}</td>
                      <td>{s.acted ? <span className="chip CONFIRMED" title={`An order on this side filled that day (${BOOK[data.book] || 'this book'}).`}>traded</span> : <span className="chip">—</span>}</td>
                      <td className="num">
                        <div className="row" style={{ gap: 8, justifyContent: 'flex-end', flexWrap: 'nowrap' }}>
                          <button className="btn" onClick={() => { track('chart_opened', { source: 'journal' }); setChartFor(s) }}>Chart</button>
                          <button className="btn" onClick={() => { track('replay_opened', { source: 'journal' }); setReplayFor(s) }}>Replay</button>
                          <button className="btn" onClick={() => { if (open !== s.id) track('journal_timeline_opened'); setOpen(open === s.id ? null : s.id) }}>{open === s.id ? 'Hide' : 'Timeline'}</button>
                        </div>
                      </td>
                    </tr>
                    {open === s.id && (
                      <tr className="detail-row"><td colSpan={9}>
                        <div className="timeline">
                          {(s.timeline || []).length === 0 ? <span className="dim">No timeline recorded.</span>
                            : s.timeline.map((e, i) => (
                              <div className="tl-item" key={i}><span className="tl-t">{e.t}</span>
                                <span className="tl-ev">{label(e.event)}</span>
                                <span className="tl-d dim">{e.detail}</span></div>
                            ))}
                          {s.note && <div className="note" style={{ marginTop: 8 }}>{s.note}</div>}
                        </div>
                      </td></tr>
                    )}
                  </React.Fragment>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {pages > 1 && <Pager page={data.page} pages={pages} onPage={setPage} />}
      </div>
      {replayFor && <Replay symbol={replayFor.symbol} day={data.day}
        onClose={() => setReplayFor(null)} />}
      {chartFor && <Chart symbol={chartFor.symbol} day={chartFor.day || day}
        levels={{ entry: chartFor.entry, stop: chartFor.stop, target: chartFor.target }}
        onClose={() => setChartFor(null)} />}
    </div>
  )
}
