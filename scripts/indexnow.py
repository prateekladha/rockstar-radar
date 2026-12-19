#!/usr/bin/env python3
"""IndexNow: tell Bing, Yandex and the other IndexNow engines which public pages changed (Google does not use IndexNow).

Protocol (https://www.indexnow.org/documentation): the key is PUBLIC by design - it is served as /<key>.txt at the
site root (web/public/<key>.txt here) and the file holds the key itself. Submissions are
  POST https://api.indexnow.org/indexnow   {"host", "key", "keyLocation", "urlList": [...]}   (<= 10,000 URLs per POST)
and one engine shares them with the others. Answers: 200 OK, 202 accepted (key check pending), 400 bad request,
403 key invalid, 422 URLs not on this host, 429 too many requests. Bing asks for CHANGED URLs only
(https://www.bing.com/indexnow/getstarted), so a deploy submits only the pages whose source changed since the previous
deploy; with no previous commit to compare (a manual run, the first run) it submits every URL in the live sitemap.

    python3 scripts/indexnow.py keygen                           # once: writes web/public/<key>.txt
    python3 scripts/indexnow.py submit --site https://intraday.live --since <git sha>   # after a deploy
    python3 scripts/indexnow.py submit --site https://intraday.live --all --dry-run     # show what would be sent

Standard library only. `submit` never exits non-zero (it must never fail a deploy) unless --strict is given.
"""
from __future__ import annotations

import argparse
import json
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / 'web' / 'public'
ENDPOINT = 'https://api.indexnow.org/indexnow'
KEY_RE = re.compile(r'^[A-Za-z0-9-]{8,128}$')
MAX_URLS = 10_000
SM_NS = '{http://www.sitemaps.org/schemas/sitemap/0.9}'
UA = 'rockstar-radar-indexnow/1.0'
MEANING = {
    200: 'OK - URLs submitted',
    202: 'accepted - the engine is still checking the key file',
    400: 'bad request - invalid format',
    403: 'forbidden - key not valid (key file missing or wrong content)',
    422: 'unprocessable - URLs do not belong to the host, or key does not match',
    429: 'too many requests - slow down',
}
# Source files whose change changes the home page.
HOME_SOURCES = {'web/index.html', 'web/src/Landing.jsx', 'web/src/faq.json'}


def log(msg: str) -> None:
    print(f'indexnow: {msg}', flush=True)


# ------------------------------------------------------------------------------------------------ key
def find_key(public: Path = PUBLIC) -> str | None:
    """The key file is the root .txt whose name (without .txt) is a valid key and whose content is that same key."""
    found = []
    for f in sorted(public.glob('*.txt')):
        stem = f.stem
        if KEY_RE.match(stem):
            try:
                if f.read_text(encoding='utf-8').strip() == stem:
                    found.append(stem)
            except OSError:
                pass
    if len(found) > 1:
        log(f'more than one key file in {public} - using {found[0]}')
    return found[0] if found else None


def keygen(public: Path = PUBLIC) -> str:
    existing = find_key(public)
    if existing:
        log(f'a key already exists: {public / (existing + ".txt")} (not creating another)')
        return existing
    key = secrets.token_hex(16)                                   # 32 hex chars, within the 8-128 rule
    (public / f'{key}.txt').write_text(key, encoding='utf-8')
    log(f'wrote {public / (key + ".txt")}')
    return key


# ------------------------------------------------------------------------------------------------ URLs
def url_for_file(path: str, site: str) -> str | None:
    """Map a changed repo file to the public URL it renders, or None if it is not a public page."""
    m = re.fullmatch(r'web/public/blog/([a-z0-9-]+)\.html', path)
    if m:
        return site + ('/blog' if m.group(1) == 'index' else '/blog/' + m.group(1))
    if path in HOME_SOURCES:
        return site + '/'
    return None


def changed_files(since: str, cwd: Path = ROOT) -> list[str] | None:
    """Files changed between `since` and HEAD, or None when that cannot be worked out (unknown / all-zero sha)."""
    if not since or not re.fullmatch(r'[0-9a-f]{7,40}', since) or set(since) == {'0'}:
        return None
    try:
        out = subprocess.run(['git', 'diff', '--name-only', f'{since}..HEAD'], cwd=cwd, capture_output=True,
                             text=True, timeout=30)
    except Exception:
        return None
    if out.returncode != 0:
        return None
    return [ln.strip() for ln in out.stdout.splitlines() if ln.strip()]


def select_urls(sitemap_urls: list[str], files: list[str] | None, site: str) -> list[str]:
    if files is None:
        return list(dict.fromkeys(sitemap_urls))
    urls = [u for u in (url_for_file(f, site) for f in files) if u]
    # A deleted post is still submitted (its URL now 404s, which tells the engines to drop it).
    return list(dict.fromkeys(urls))


def _get(url: str, timeout: float = 20.0) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(2_000_000)
    except urllib.error.HTTPError as e:
        return e.code, b''


def fetch_sitemap(site: str) -> list[str]:
    status, body = _get(site + '/sitemap.xml')
    if status != 200:
        raise RuntimeError(f'sitemap HTTP {status}')
    root = ET.fromstring(body)
    return [el.text.strip() for el in root.iter(SM_NS + 'loc') if el.text]


# ------------------------------------------------------------------------------------------------ submit
def post(endpoint: str, host: str, key: str, key_location: str, urls: list[str], *, attempts: int = 3,
         backoff: float = 5.0) -> int:
    """POST one batch; retries 429 / 5xx / network errors. Returns the last HTTP status (0 = never reached)."""
    body = json.dumps({'host': host, 'key': key, 'keyLocation': key_location, 'urlList': urls}).encode()
    status = 0
    for i in range(1, attempts + 1):
        req = urllib.request.Request(endpoint, data=body, method='POST', headers={
            'Content-Type': 'application/json; charset=utf-8', 'User-Agent': UA})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                status = r.status
        except urllib.error.HTTPError as e:
            status = e.code
        except Exception as e:
            status = 0
            log(f'attempt {i}/{attempts}: {type(e).__name__}')
        if status in (200, 202) or (400 <= status < 500 and status != 429):
            break
        if i < attempts:
            time.sleep(backoff * i)
    log(f'HTTP {status}: {MEANING.get(status, "unexpected answer")} ({len(urls)} URL(s))')
    return status


def submit(site: str, *, since: str | None = None, submit_all: bool = False, endpoint: str = ENDPOINT,
           dry_run: bool = False, public: Path = PUBLIC, backoff: float = 5.0) -> bool:
    site = site.rstrip('/')
    host = urlsplit(site).hostname or ''
    key = find_key(public)
    if not key:
        log(f'no key file in {public} - run `python3 scripts/indexnow.py keygen` first. Skipping.')
        return False
    key_location = f'{site}/{key}.txt'
    try:
        status, body = _get(key_location)
        if status != 200 or body.decode('utf-8', 'replace').strip() != key:
            log(f'{key_location} is not live yet (HTTP {status}) - the engines would answer 403. Skipping.')
            return False
        sitemap_urls = fetch_sitemap(site)
    except Exception as e:
        log(f'could not read the live site ({type(e).__name__}: {e}). Skipping.')
        return False
    files = None if submit_all else changed_files(since or '')
    if files is None:
        log('no previous deploy to compare with - submitting every URL in the sitemap')
    urls = [u for u in select_urls(sitemap_urls, files, site) if urlsplit(u).hostname == host]
    if not urls:
        log('no public page changed in this deploy - nothing to submit')
        return True
    log(f'{len(urls)} URL(s): ' + ', '.join(urls[:20]) + (' ...' if len(urls) > 20 else ''))
    if dry_run:
        log('dry run - not sent')
        return True
    ok = True
    for i in range(0, len(urls), MAX_URLS):
        ok = post(endpoint, host, key, key_location, urls[i:i + MAX_URLS], backoff=backoff) in (200, 202) and ok
    return ok


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('keygen', help='create web/public/<key>.txt (once)')
    s = sub.add_parser('submit', help='submit changed (or all) public URLs')
    s.add_argument('--site', required=True, help='e.g. https://intraday.live')
    s.add_argument('--since', default='', help='git sha of the previous deploy (github.event.before)')
    s.add_argument('--all', action='store_true', help='submit every URL in the live sitemap')
    s.add_argument('--endpoint', default=ENDPOINT)
    s.add_argument('--dry-run', action='store_true')
    s.add_argument('--strict', action='store_true', help='exit 1 when the submission did not succeed')
    a = ap.parse_args(argv)
    if a.cmd == 'keygen':
        keygen()
        return 0
    try:
        ok = submit(a.site, since=a.since, submit_all=a.all, endpoint=a.endpoint, dry_run=a.dry_run)
    except Exception as e:                       # never fail a deploy over IndexNow
        log(f'unexpected error: {type(e).__name__}: {e}')
        ok = False
    return 1 if (a.strict and not ok) else 0


if __name__ == '__main__':
    sys.exit(main())
