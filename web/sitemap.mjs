// sitemap.xml, generated at build time from the pages that actually exist (replaces the hand-written one).
//
// Pages: the home page (/), the blog index (/blog) and every web/public/blog/<slug>.html as /blog/<slug> - the same
// clean URLs server/main.py serves and each page's <link rel="canonical"> names. A page with <meta name="robots"
// content="noindex"> is left out.
//
// <lastmod> must "consistently match reality" (Google, 2023: developers.google.com/search/blog/2023/06/sitemaps-lastmod-ping).
// Per page, the newest of:
//   * the date the page itself declares (article:modified_time / JSON-LD dateModified), and
//   * the date its source file last changed: from web/.lastmod.json when present (written by `--write-lastmod` in the
//     deploy workflow, where .git exists - the Docker build has no .git), else from `git log`, else the file's mtime
//     (mtime is used only when nothing better exists).
// The home page's sources are web/index.html, src/Landing.jsx (prose changes only, best effort) and src/faq.json.
// No <changefreq>/<priority>: Google ignores both.
//
//   node web/sitemap.mjs                  print the sitemap (tests use this)
//   node web/sitemap.mjs --write-lastmod  write web/.lastmod.json from git (run before `docker build`)
// The Vite plugin `sitemap()` writes dist/sitemap.xml on every build.
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const WEB = path.dirname(fileURLToPath(import.meta.url))
const SITE_URL = (process.env.SITE_URL || 'https://intraday.live').replace(/\/+$/, '')
const LASTMOD_FILE = path.join(WEB, '.lastmod.json')
const HOME_SOURCES = ['index.html', 'src/Landing.jsx', 'src/faq.json']
// Best effort "content changes only" for the home page: index.html (meta + JSON-LD) and faq.json are content; in
// Landing.jsx only commits that touch a line of prose count (git log -G: four words in a row - JSX copy), so a
// code-only refactor does not move the home page's <lastmod>. A comment edit can still count (accepted).
const PROSE_ONLY = { 'src/Landing.jsx': '[A-Za-z]{2,} [A-Za-z]{2,} [A-Za-z]{2,} [A-Za-z]{2,}' }
const DAY = /^\d{4}-\d{2}-\d{2}$/

function blogFiles() {
  const dir = path.join(WEB, 'public', 'blog')
  return fs.readdirSync(dir).filter((f) => /^[a-z0-9-]+\.html$/.test(f)).sort()
    .map((f) => 'public/blog/' + f)
}

function allSources() {
  return [...HOME_SOURCES, ...blogFiles()]
}

function gitDate(rel) {
  try {
    const grep = PROSE_ONLY[rel] ? ['-G', PROSE_ONLY[rel]] : []
    const out = execFileSync('git', ['log', '-1', '--format=%cs', ...grep, '--', rel], { cwd: WEB, stdio: ['ignore', 'pipe', 'ignore'] })
      .toString().trim()
    if (!DAY.test(out)) return null
    // An uncommitted edit is newer than its last commit: use the file's mtime for it.
    const dirty = execFileSync('git', ['status', '--porcelain', '--', rel], { cwd: WEB, stdio: ['ignore', 'pipe', 'ignore'] })
      .toString().trim()
    return dirty ? mtimeDate(rel) : out
  } catch {
    return null
  }
}

function mtimeDate(rel) {
  try { return fs.statSync(path.join(WEB, rel)).mtime.toISOString().slice(0, 10) } catch { return null }
}

let lastmodMap
function mapDate(rel) {
  if (lastmodMap === undefined) {
    try { lastmodMap = JSON.parse(fs.readFileSync(LASTMOD_FILE, 'utf8')) } catch { lastmodMap = null }
  }
  const v = lastmodMap && lastmodMap[rel]
  return typeof v === 'string' && DAY.test(v) ? v : null
}

function sourceDate(rel) {
  return mapDate(rel) || gitDate(rel)
}

function declaredDate(html) {
  const m = html.match(/property="article:modified_time"\s+content="(\d{4}-\d{2}-\d{2})/) ||
            html.match(/"dateModified"\s*:\s*"(\d{4}-\d{2}-\d{2})/)
  return m ? m[1] : null
}

// <meta name="robots" content="...noindex..."> with the attributes in either order (and any quoting / spacing).
export function isNoindex(html) {
  for (const tag of html.match(/<meta\b[^>]*>/gi) || []) {
    if (/\bname\s*=\s*["']?robots["']?/i.test(tag) && /\bcontent\s*=\s*["'][^"']*\bnoindex\b/i.test(tag)) return true
  }
  return false
}

const newest = (dates) => dates.filter(Boolean).sort().pop() || null

export function pages() {
  const out = []
  const homeDate = newest(HOME_SOURCES.map(sourceDate)) || newest(HOME_SOURCES.map(mtimeDate))
  out.push({ loc: SITE_URL + '/', lastmod: homeDate })
  for (const rel of blogFiles()) {
    const html = fs.readFileSync(path.join(WEB, rel), 'utf8')
    if (isNoindex(html)) continue
    const slug = path.basename(rel, '.html')
    const declared = declaredDate(html)
    const src = sourceDate(rel)
    const lastmod = newest([declared, src]) || mtimeDate(rel)
    out.push({ loc: SITE_URL + (slug === 'index' ? '/blog' : '/blog/' + slug), lastmod })
  }
  // home first, then /blog, then the posts in name order
  return [out[0], ...out.slice(1).filter((p) => p.loc.endsWith('/blog')), ...out.slice(1).filter((p) => !p.loc.endsWith('/blog'))]
}

const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')

export function buildSitemap() {
  const rows = pages().map((p) => `  <url>\n    <loc>${esc(p.loc)}</loc>\n` +
    (p.lastmod ? `    <lastmod>${p.lastmod}</lastmod>\n` : '') + '  </url>')
  return '<?xml version="1.0" encoding="UTF-8"?>\n' +
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + rows.join('\n') + '\n</urlset>\n'
}

export function writeLastmod() {
  const map = {}
  for (const rel of allSources()) {
    const d = gitDate(rel)
    if (d) map[rel] = d
  }
  fs.writeFileSync(LASTMOD_FILE, JSON.stringify(map, null, 2) + '\n')
  return map
}

export function sitemap() {
  return {
    name: 'sitemap',
    apply: 'build',
    writeBundle(options) {
      fs.writeFileSync(path.join(options.dir, 'sitemap.xml'), buildSitemap())
    },
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  if (process.argv.includes('--write-lastmod')) {
    const map = writeLastmod()
    console.log(`wrote ${path.relative(process.cwd(), LASTMOD_FILE)} (${Object.keys(map).length} files)`)
  } else {
    process.stdout.write(buildSitemap())
  }
}
