# Search indexing: sitemaps, IndexNow, site verification

Last updated: **2026-12-19**

How intraday.live gets its public pages (the home page, `/blog` and every guide under `/blog/<slug>`) to Google,
Bing and Yandex. Everything else is the signed-in app and stays out of search (`robots.txt`).

## Facts this is built on (checked 2026-12-19)

| Fact | Source |
|---|---|
| Google retired the sitemap "ping" endpoint (it returns 404). Submit sitemaps in Search Console and list them in robots.txt. | [Google Search Central blog, June 2023](https://developers.google.com/search/blog/2023/06/sitemaps-lastmod-ping) |
| Google uses `<lastmod>` only when it "consistently matches reality"; it ignores `<changefreq>` and `<priority>`. | same post |
| Google does **not** take part in IndexNow. The participating engines are Bing, Yandex, Seznam, Naver, Yep, Internet Archive and Amazonbot. One engine shares what it receives with the others. | [indexnow.org/searchengines.json](https://www.indexnow.org/searchengines.json), [indexnow.org/documentation](https://www.indexnow.org/documentation) |
| IndexNow key: 8 to 128 characters (`a-z A-Z 0-9 -`), served as `/<key>.txt` at the site root, containing the key. `POST /indexnow` with `{host, key, keyLocation, urlList}`, at most 10,000 URLs per POST. Answers: 200 OK, 202 accepted (key check pending), 400 bad format, 403 key invalid, 422 URL not on this host, 429 too many requests. | [indexnow.org/documentation](https://www.indexnow.org/documentation) |
| `https://api.indexnow.org/indexnow` is the shared endpoint. Bing asks you to send only URLs that were added, updated or deleted. | [indexnow.org/faq](https://www.indexnow.org/faq), [bing.com/indexnow/getstarted](https://www.bing.com/indexnow/getstarted) |
| Bing Webmaster Tools can import a site that is already verified in Google Search Console, so it needs no separate verification. | [Bing Webmaster blog](https://blogs.bing.com/webmaster/september-2019/Import-sites-from-Search-Console-to-Bing-Webmaster-Tools) |

## What the code does

**sitemap.xml is generated at build time.** `web/sitemap.mjs` is a Vite plugin: `npm run build` writes
`dist/sitemap.xml` from the pages that really exist: `/`, `/blog` and one URL for each `web/public/blog/<slug>.html`.
A page with `<meta name="robots" content="...noindex...">` is left out, whatever the attribute order. The hand-written `web/public/sitemap.xml` is gone, so a new guide only needs its
HTML file. Each URL gets a `<lastmod>` date. It is the newer of the date the page declares (`dateModified`) and the
date its source file last changed in git. The deploy workflow records the git dates in `web/.lastmod.json` before the
Docker build, because the image has no `.git`. The home page's date comes from content only: `web/index.html`, `src/faq.json`, and
commits that change a line of prose in `src/Landing.jsx` (`git log -G`, four words in a row). A code-only refactor
doesn't move it. This is best effort: a comment edit can still count. There is no `<changefreq>` or `<priority>`, since Google ignores both.
To see the output, run `node web/sitemap.mjs`. `tests/test_public_content.py` checks it.

**robots.txt** (`web/public/robots.txt`) allows the site, blocks `/api/`, `/auth/` and `/ingest/`, and names
`https://intraday.live/sitemap.xml`. The same test checks this.

**IndexNow** (`scripts/indexnow.py`):
- The key is **public by design**. The current key file is `web/public/fd1445eabeef4617c518aea2def5aa6b.txt`, served at
  `https://intraday.live/fd1445eabeef4617c518aea2def5aa6b.txt`. To replace it, delete that file and run
  `python3 scripts/indexnow.py keygen`.
- After every **successful** production deploy, the last step of `.github/workflows/deploy-oke.yml` submits the public
  pages whose source changed since the previous deploy. A blog file maps to its `/blog/...` URL, and `web/index.html`,
  `src/Landing.jsx` or `src/faq.json` map to `/`. A deleted guide is submitted too, so engines drop it. On a manual
  "Run workflow" there is no previous commit to compare with, so it submits every URL in the live sitemap.
- Before it sends anything, it checks that the live key file answers with the key. If it doesn't, the step skips,
  because the engines would only answer 403.
- It cannot fail a deploy. The step is `continue-on-error`, the script always exits 0, and it is limited to 3 minutes.
  It retries 429, 5xx and network errors up to 3 times. It logs 4xx answers and does not retry them.
- To try it by hand without sending anything:
  `python3 scripts/indexnow.py submit --site https://intraday.live --all --dry-run`

**Site verification.** The DNS TXT route is preferred and needs no code (see below). If you use the meta-tag route
instead, set the GitHub **repository variables** `SITE_VERIFICATION_GOOGLE`, `SITE_VERIFICATION_BING` and
`SITE_VERIFICATION_YANDEX` (Settings → Secrets and variables → Actions → Variables) to just the token, meaning the
`content="..."` value. The deploy passes them to Helm (`siteVerification.*`), and the web pod adds
`<meta name="google-site-verification">`, `<meta name="msvalidate.01">` and `<meta name="yandex-verification">` to the
app shell (`server/main.py`). The codes are not kept in the repo. Values containing anything other than letters, digits,
`_` or `-` are ignored.

## Owner's step-by-step

### 1. Google Search Console (do this first, because Bing can import from it)
1. Open <https://search.google.com/search-console> and sign in with the Google account that should own the site.
2. Choose **Add property** → **Domain** and type `intraday.live`, without `https://`. A Domain property covers every
   subdomain and both http and https.
3. Google shows a TXT record such as `google-site-verification=AbC...`. At your domain registrar's DNS settings, add a
   **TXT** record for the root (`@`) with exactly that value. Leave any other TXT records in place.
4. Wait a few minutes (DNS can take up to a day), then click **Verify**.
5. In the property, open **Sitemaps**, enter `sitemap.xml` (the full URL is `https://intraday.live/sitemap.xml`) and click
   **Submit**. The status should become **Success** and show the number of discovered pages, currently 10.
6. Optional: use **URL inspection** on `https://intraday.live/` and click **Request indexing**.

### 2. Bing Webmaster Tools (it also feeds DuckDuckGo, Yahoo and others)
1. Open <https://www.bing.com/webmasters> and sign in.
2. On **My Sites**, choose **Import** (from Google Search Console), allow access and pick `intraday.live`. Bing imports
   the site and its sitemap, and keeps ownership in sync with Search Console.
   If you don't want to import, choose **Add your site manually** and verify with the **CNAME** DNS record Bing shows
   (or the meta tag, via the `SITE_VERIFICATION_BING` variable).
3. Open **Sitemaps** and make sure `https://intraday.live/sitemap.xml` is listed. If it isn't, **Submit sitemap**.
4. **Check that IndexNow works.** After the next production deploy that changes a public page, open the deploy run in
   GitHub Actions. The last step, "IndexNow - submit changed public pages", should log `HTTP 200` or `HTTP 202`. Then
   in Bing Webmaster Tools open **IndexNow** in the left menu. The submitted URLs appear there, usually within a few
   hours. `HTTP 403` in the log means the key file is not reachable: open
   `https://intraday.live/fd1445eabeef4617c518aea2def5aa6b.txt`, which must show the key and nothing else.

### 3. Yandex Webmaster
1. Open <https://webmaster.yandex.com> and sign in with a Yandex account.
2. **Add site** → `https://intraday.live`.
3. Choose the **DNS record** method: add a **TXT** record `yandex-verification: <code>` at the registrar, then click
   **Check**. The meta-tag method also works, via the `SITE_VERIFICATION_YANDEX` variable.
4. **Indexing → Sitemap files**: add `https://intraday.live/sitemap.xml`.
5. IndexNow submissions reach Yandex too, because the engines share them, so there is nothing more to set up.

### 4. After a new guide is published
Add the HTML file under `web/public/blog/`, link it from the blog index and `llms.txt` (the tests require this), and
merge. The build adds it to the sitemap and the deploy submits it to IndexNow. Google picks it up from the sitemap, so
there is nothing to do by hand. "Request indexing" in Search Console is optional.
