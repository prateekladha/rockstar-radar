"""The public, crawlable content stays consistent with itself (web/index.html, web/src/faq.json, web/public/*).

These are the pages search engines and AI assistants read. The checks are the ones that silently rot:
  * the FAQ on the landing page (faq.json) and the FAQPage JSON-LD in index.html say the same thing;
  * every JSON-LD block is valid JSON;
  * every blog post is in the sitemap, on the blog index and in llms.txt, with a canonical URL of its own;
  * every internal link points at a page that exists;
  * the risk / not-advice statement is on every public page, and no page promises a result.
"""
import json
import os
import re
import shutil
import subprocess
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / 'web'
BLOG = WEB / 'public' / 'blog'
BASE = 'https://intraday.live'
LD = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.S)

# SPA routes a public page may link to (server/main.py serves the app shell for them).
SPA_ROUTES = {'/', '/login'}


def _posts():
    return sorted(p.stem for p in BLOG.glob('*.html') if p.stem != 'index')


def _ld(path: Path):
    return [json.loads(m) for m in LD.findall(path.read_text(encoding='utf-8'))]


def _text(html: str) -> str:
    html = re.sub(r'<(script|style)\b.*?</\1>', ' ', html, flags=re.S)
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', html))


class PublicContentTest(unittest.TestCase):
    def test_every_json_ld_block_parses(self):
        pages = [WEB / 'index.html'] + sorted(BLOG.glob('*.html'))
        for page in pages:
            blocks = LD.findall(page.read_text(encoding='utf-8'))
            self.assertTrue(blocks, f'{page.name}: no structured data')
            for b in blocks:
                try:
                    json.loads(b)
                except ValueError as e:                       # pragma: no cover - the failure message
                    self.fail(f'{page.name}: invalid JSON-LD: {e}')

    def test_every_guide_has_the_same_header_and_footer(self):
        seen = {'header': set(), 'footer': set()}
        for page in sorted(BLOG.glob('*.html')):
            html = page.read_text(encoding='utf-8')
            self.assertIn('href="/guides.css"', html, page.name)
            for tag, found in seen.items():
                blocks = re.findall(rf'<{tag}\b.*?</{tag}>', html, re.S)
                self.assertEqual(len(blocks), 1, f'{page.name}: one <{tag}>')
                found.add(blocks[0])
        self.assertEqual({k: len(v) for k, v in seen.items()}, {'header': 1, 'footer': 1})
        # ... and it is the home page's: the same section links, all of which exist there
        landing = (WEB / 'src' / 'Landing.jsx').read_text(encoding='utf-8')
        for ref, label in re.findall(r'class="site-link[^"]*" href="([^"]+)">([^<]+)<', next(iter(seen['header']))):
            self.assertIn(f'>{label}</a>', landing)
            if '#' in ref:
                self.assertIn(f'id="{ref.split("#")[1]}"', landing)

    def test_landing_faq_and_its_json_ld_are_the_same(self):
        faq = json.loads((WEB / 'src' / 'faq.json').read_text(encoding='utf-8'))
        self.assertEqual(len({f['id'] for f in faq}), len(faq), 'duplicate FAQ id')
        graph = _ld(WEB / 'index.html')[0]['@graph']
        page = next(g for g in graph if g['@type'] == 'FAQPage')
        shown = [(f['q'], f['a']) for f in faq]
        marked_up = [(q['name'], q['acceptedAnswer']['text']) for q in page['mainEntity']]
        self.assertEqual(shown, marked_up, 'web/src/faq.json and the FAQPage JSON-LD in web/index.html differ')

    def test_faq_questions_are_in_the_detailed_ai_summary(self):
        full = (WEB / 'public' / 'llms-full.txt').read_text(encoding='utf-8')
        for f in json.loads((WEB / 'src' / 'faq.json').read_text(encoding='utf-8')):
            self.assertIn(f['q'], full, 'llms-full.txt is missing a FAQ question')

    def test_sitemap_is_valid_and_lists_every_post(self):
        # The sitemap is generated at build time (web/sitemap.mjs, a Vite plugin) - run the same generator here.
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        env = {k: v for k, v in os.environ.items() if k != 'SITE_URL'}
        xml = subprocess.run([node, str(WEB / 'sitemap.mjs')], capture_output=True, text=True, check=True,
                             timeout=60, env=env).stdout
        ns = {'s': 'http://www.sitemaps.org/schemas/sitemap/0.9'}
        root = ET.fromstring(xml)
        locs = [u.find('s:loc', ns).text for u in root.findall('s:url', ns)]
        self.assertEqual(len(locs), len(set(locs)), 'duplicate URL in the sitemap')
        self.assertEqual(set(locs), {BASE + '/', BASE + '/blog'} | {f'{BASE}/blog/{s}' for s in _posts()})
        self.assertEqual(locs[:2], [BASE + '/', BASE + '/blog'])
        for u in root.findall('s:url', ns):
            self.assertRegex(u.find('s:lastmod', ns).text, r'^\d{4}-\d{2}-\d{2}$')
            self.assertIsNone(u.find('s:priority', ns))          # Google ignores priority/changefreq
        self.assertFalse((WEB / 'public' / 'sitemap.xml').exists(), 'remove web/public/sitemap.xml: the build '
                         'writes dist/sitemap.xml from the real pages')

    def test_sitemap_lastmod_is_never_older_than_the_declared_modified_date(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        xml = subprocess.run([node, str(WEB / 'sitemap.mjs')], capture_output=True, text=True, check=True,
                             timeout=60).stdout
        ns = {'s': 'http://www.sitemaps.org/schemas/sitemap/0.9'}
        lastmod = {u.find('s:loc', ns).text: u.find('s:lastmod', ns).text
                   for u in ET.fromstring(xml).findall('s:url', ns)}
        for slug in _posts():
            m = re.search(r'"dateModified"\s*:\s*"(\d{4}-\d{2}-\d{2})', (BLOG / f'{slug}.html').read_text('utf-8'))
            if m:
                self.assertGreaterEqual(lastmod[f'{BASE}/blog/{slug}'], m.group(1), slug)

    def test_sitemap_noindex_detection_accepts_either_attribute_order(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        script = ("import(process.argv[1]).then(m => console.log(JSON.stringify([" 
                  "m.isNoindex('<meta name=\"robots\" content=\"noindex\" />'),"
                  "m.isNoindex('<meta content=\"noindex, follow\" name=\"robots\">'),"
                  "m.isNoindex(\"<meta name='robots' content='index,follow'>\"),"
                  "m.isNoindex('<meta name=\"googlebot\" content=\"noindex\">')])))")
        out = subprocess.run([node, '-e', script, (WEB / 'sitemap.mjs').as_uri()], capture_output=True, text=True,
                             check=True, timeout=60).stdout
        self.assertEqual(json.loads(out), [True, True, False, False])

    def test_robots_points_at_the_sitemap_and_keeps_the_app_private(self):
        robots = (WEB / 'public' / 'robots.txt').read_text(encoding='utf-8')
        self.assertIn(f'Sitemap: {BASE}/sitemap.xml', robots)
        for path in ('/api/', '/auth/', '/ingest/'):
            self.assertIn(f'Disallow: {path}', robots)
        self.assertNotRegex(robots, r'(?m)^Disallow: /\s*$')

    def test_indexnow_key_file_is_at_the_site_root(self):
        keys = [p for p in (WEB / 'public').glob('*.txt')
                if re.fullmatch(r'[A-Za-z0-9-]{8,128}', p.stem) and p.read_text('utf-8').strip() == p.stem]
        self.assertEqual(len(keys), 1, 'exactly one IndexNow key file (scripts/indexnow.py keygen)')

    def test_every_post_is_listed_and_canonical(self):
        index = (BLOG / 'index.html').read_text(encoding='utf-8')
        llms = (WEB / 'public' / 'llms.txt').read_text(encoding='utf-8')
        for slug in _posts():
            html = (BLOG / f'{slug}.html').read_text(encoding='utf-8')
            self.assertRegex(slug, r'^[a-z0-9-]+$')                      # what /blog/{slug} will serve
            self.assertIn(f'<link rel="canonical" href="{BASE}/blog/{slug}" />', html, slug)
            self.assertIn(f'<meta property="og:url" content="{BASE}/blog/{slug}" />', html, slug)
            self.assertIn('<meta name="twitter:card"', html, slug)
            self.assertIn('<meta name="viewport"', html, slug)
            self.assertEqual(html.count('<h1'), 1, slug)
            self.assertIn(f'href="/blog/{slug}"', index, f'{slug} is not on the blog index')
            self.assertIn(f'{BASE}/blog/{slug}', llms, f'{slug} is not in llms.txt')
            kinds = {b.get('@type') for b in _ld(BLOG / f'{slug}.html')}
            self.assertIn('BreadcrumbList', kinds, slug)
            self.assertTrue(kinds & {'BlogPosting', 'Article', 'HowTo'}, slug)

    def test_internal_links_point_at_pages_that_exist(self):
        posts = set(_posts())
        for page in sorted(BLOG.glob('*.html')):
            html = page.read_text(encoding='utf-8')
            for href in re.findall(r'href="(/[^"#]*)', html):
                if href in SPA_ROUTES or href == '/blog':
                    continue
                if href.startswith('/blog/'):
                    self.assertIn(href[len('/blog/'):], posts, f'{page.name}: broken link {href}')
                else:
                    self.assertTrue((WEB / 'public' / href.lstrip('/')).is_file(), f'{page.name}: broken link {href}')
        landing = (WEB / 'src' / 'Landing.jsx').read_text(encoding='utf-8')
        guides = landing[landing.index('const GUIDES = ['):]
        guides = guides[:guides.index('\n]')]
        linked = re.findall(r"^\s*\['([a-z0-9-]+)',", guides, flags=re.M) + re.findall(r'href="/blog/([a-z0-9-]+)"', landing)
        self.assertGreaterEqual(len(linked), len(posts))
        for slug in linked:
            self.assertIn(slug, posts, f'Landing.jsx links to a missing post: {slug}')

    def test_every_public_page_carries_the_risk_statement(self):
        for page in sorted(BLOG.glob('*.html')):
            t = _text(page.read_text(encoding='utf-8')).lower()
            self.assertIn('not investment advice', t, page.name)
            self.assertIn('lose money', t, page.name)
        for name in ('llms.txt', 'llms-full.txt'):
            t = (WEB / 'public' / name).read_text(encoding='utf-8').lower()
            self.assertIn('not investment advice', t.replace('\n', ' '), name)
            self.assertIn('experimental', t, name)
        faq = (WEB / 'src' / 'faq.json').read_text(encoding='utf-8').lower()
        self.assertIn('not investment advice', faq)
        self.assertIn('lose money', faq)

    def test_no_public_page_promises_a_result(self):
        banned = re.compile(r'guaranteed (profit|return)|assured return|risk[- ]free|sure[- ]shot|double your|'
                            r'\b\d{1,3}\s?% (win rate|accuracy|returns?)\b|never lose|no[- ]loss', re.I)
        sources = sorted(BLOG.glob('*.html')) + [WEB / 'index.html', WEB / 'src' / 'faq.json',
                                                  WEB / 'public' / 'llms.txt', WEB / 'public' / 'llms-full.txt']
        for page in sources:
            raw = page.read_text(encoding='utf-8')
            m = banned.search(_text(raw) if page.suffix == '.html' else raw)
            self.assertIsNone(m, f'{page.name}: "{m.group(0) if m else ""}"')


if __name__ == '__main__':
    unittest.main()
