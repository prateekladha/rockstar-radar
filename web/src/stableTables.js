// Live prices change the length of what a cell shows ('—' -> '1,560', 999.95 -> 1,000.10, a minus sign), and a table re-fits every
// column to it, so the whole row jumps on each tick. For every table in the app: a column may grow to fit a longer value but never
// shrinks back while it is on screen - each header cell keeps, as its minimum width, the widest it has been. A table whose columns
// change (another page, another view) starts again, and so does every table when the window is resized.
const widest = new WeakMap()   // header cell -> widest width seen (px)
const pending = new Set()
let frame = 0

function settle() {
  frame = 0
  for (const table of pending) {
    const row = table.tHead && table.tHead.rows[0]
    if (!row || !table.isConnected) continue
    const cells = [...row.cells]
    const key = cells.length + '|' + cells.map(c => c.textContent).join('|')
    if (table.dataset.stableKey !== key) {          // other columns: forget what the old ones needed
      cells.forEach(c => { c.style.minWidth = ''; widest.delete(c) })
      table.dataset.stableKey = key
    }
    for (const c of cells) {
      const w = c.getBoundingClientRect().width
      if (w > (widest.get(c) || 0) + 0.5) { widest.set(c, w); c.style.minWidth = Math.ceil(w) + 'px' }
    }
  }
  pending.clear()
}

function touched(node) {
  const el = node.nodeType === 1 ? node : node.parentElement
  const table = el && el.closest && el.closest('table')
  if (table) pending.add(table)
  else if (el && el.querySelectorAll) el.querySelectorAll('table').forEach(t => pending.add(t))
}

export function keepTablesSteady() {
  if (typeof window === 'undefined' || !window.MutationObserver) return
  new MutationObserver(list => {
    for (const m of list) touched(m.target)
    if (pending.size && !frame) frame = requestAnimationFrame(settle)
  }).observe(document.body, { childList: true, subtree: true, characterData: true })
  window.addEventListener('resize', () => {
    document.querySelectorAll('table').forEach(t => { delete t.dataset.stableKey; pending.add(t) })
    if (!frame) frame = requestAnimationFrame(settle)
  })
}
