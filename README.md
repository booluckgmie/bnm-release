# BNM Public Notices API (unofficial)

Mirrors the announcements and publications of Bank Negara Malaysia (public notices, press releases, speeches,
Financial Markets Committee statements, and earlier OPR decisions and policy documents) into versioned JSON, and
serves them as a read-only JSON API with a simple search page.

- **Live site:** <https://bnm-release.vercel.app> (search page at `/`, API docs at `/docs`)
- **Dataset:** 3,564 documents (about 22 MB) committed in `data/`: 823 public notices, 1,667 press releases,
  630 speeches, 71 FMC statements, and, from before BNM's Nov 2026 website relaunch, 142 Monetary Policy Statements,
  214 policy documents and 17 foreign exchange policy announcements
- **Not affiliated with BNM.** Always confirm against the source `url` on each record.

```
GitHub Actions (cron)           GitHub repo                 Vercel
scraper/collect.py  ──commit──▶  data/*.json  ──push──▶  api/index.py (FastAPI) + web/index.html
  scrape BNM, diff, log events     source of truth          read-only, CDN-cached
```

**Why this shape:** Vercel functions are short-lived with a read-only filesystem, so they
can't run a crawler or keep state. The scraper runs in Actions and commits plain JSON;
every data commit redeploys the site. Git history doubles as an audit trail of what BNM changed.

## Repo layout

| Path | Purpose |
|---|---|
| `scraper/collect.py` | Collector: scrapes BNM, diffs against stored data, writes `data/`, the event log and `data/health.json` |
| `scraper/alert.py` | Opens, updates and closes the one GitHub issue that reports a broken source |
| `tests/` | Unit tests; `tests/fixtures` are real pages saved from the relaunched BNM site |
| `api/index.py` | FastAPI app (the Vercel function). Never scrapes; reads `data/` only |
| `web/index.html` | Search page served at `/` |
| `data/` | The dataset (see below). Committed on purpose: it is the product |
| `vercel.json` | Routing and bundling config for Vercel |
| `.github/workflows/update.yml` | Scheduled and manual collection; commits `data/` when it changes |
| `requirements.txt` | API dependencies (FastAPI only; keep lean for the function) |
| `requirements-scraper.txt` | Collector dependencies (requests, beautifulsoup4, lxml) |

## Data layout

| Path | Contents |
|---|---|
| `data/notices/{year}.json` | public notices: full records incl. `body_text`, attachments, hashes |
| `data/mps/{year}.json` | Monetary Policy Statements: same record shape, plus `opr_change`, `opr_level` and `category: "mps"` |
| `data/policy/{year}.json` | policy documents, exposure drafts, discussion papers: `policy_type`, `sectors`, the PDFs as `attachments`, no body text |
| `data/press/`, `data/speeches/`, `data/fmc/`, `data/fep/` | press releases, speeches, FMC statements, FEP announcements: same shape as notices |
| `data/index.json` | every source without `body_text` (used for list/search); each row has a `category` |
| `data/changes.jsonl` | append-only events: `notice.created/updated/removed`, `attachment.created/removed` |
| `data/coverage.json` | per-source and per-year counts of what is stored, plus listing failures |
| `data/health.json` | whether every source can be read, what is failing and since when, and the last time all worked |

Events from the initial backfill (and any notice older than 14 days when first seen) carry
`"historical": true`, so you can suppress them from live alerts.

## Search page

`/` is a small page over the same API: search by title or body text, filter by year, date range
and attachments, sort, page through results, and click a notice to read its full text with links
to the source page and PDFs.

## API

| Endpoint | Notes |
|---|---|
| `GET /` | search page (HTML) |
| `GET /info` | JSON summary: notice count, data update time, endpoint list |
| `GET /notices` | `category=notice\|mps\|policy\|press\|speech\|fmc\|fep`, `policy_type`, `year`, `q`, `scope=title\|all`, `date_from`, `date_to`, `has_attachments`, `sort`, `limit` (≤200), `offset` |
| `GET /notices/{id}` | full record with body + attachment URLs; 404 if unknown |
| `GET /changes` | `since`, `event_type`, `include_historical`, `limit` |
| `GET /years` | coverage report |
| `GET /health` | `{"ok": true, "notices": N}` |
| `GET /docs` | interactive OpenAPI |

Invalid parameters return 422. Responses carry `Cache-Control: public, s-maxage=900,
stale-while-revalidate=3600`, so the CDN may serve data up to ~15 minutes old.

## Scope

BNM relaunched its website on 27 Nov 2026. Public notices, press releases and speeches now share one paged list,
[All News](https://www.bnm.gov.my/news-publications/all-news/), and every article has a new address under
`/news-publications/all-news/<slug>/`. Each document has a `category`, and `/notices?category=...` or the page's
Type filter selects one:

| `category` | Where it comes from now | Stored | Notes |
|---|---|---|---|
| `notice` | All News, category *Public Notices* | 2009– | new policy documents, exposure drafts and discussion papers are public notices here |
| `press` | All News, category *Press Release* | 2009– | includes the Monetary Policy Statement press release and recurring reserves disclosures |
| `speech` | All News, category *Speeches* | 2009– | |
| `fmc` | [Statements by the FMC](https://www.bnm.gov.my/committees/fmc/statements) | 2016– | Financial Markets Committee |
| `mps` | retired | 2004–2026 | BNM removed the OPR decisions table. Stored statements stay; new ones arrive as press releases (the next MPC meeting is 21 Jan 2027) |
| `policy` | retired | 2000–2026 | BNM merged the policy tables into Standards & Guidelines. Stored documents stay; new ones arrive as public notices |
| `fep` | retired | 2016–2026 | BNM removed the foreign exchange policy announcements page. Stored items stay |

Items stored before the relaunch keep their old `/-/slug` address and id. A row on the new list is skipped when we
already hold an item with the same date and title, so nothing is stored twice; anything else newer than three days
before our newest item is added.

Limits of the new site, and what that means here:
- The list shows 25 items a page, so a normal run reads only the first few pages. `--full` (weekly) reads all of them
  to count the rows; it does not re-import older items that do not match a stored title, because that would risk duplicates.
- The monthly `deep` run now re-reads articles on the recent part of the list only. Articles stored before the
  relaunch are no longer re-read to look for edits, because the pages that listed them are gone.
- Policy documents lost their sector labels (banking, insurance and takaful, payment systems).
- Still not collected: the Financial Consumer Alert List, procurement notices, the events calendar, the Statement of
  Assets & Liabilities, Malay-language pages (`/ms/`), publication PDFs, and the statistics now on
  [BNM Open Data](https://data.bnm.gov.my/) (a separate source worth adding; it has an API at `api.bnm.gov.my/v2/`).

## Update schedule

The `update-notices` workflow runs on these schedules (UTC). It commits to `data/` only when
something changed, and each commit redeploys the site.

| Frequency | When | What it does |
|---|---|---|
| Every 30 min | `*/30 * * * *` | Read the newest pages of All News and the FMC list; add what is new |
| Daily | 20:00 UTC (04:00 MYT) | Re-check items from the last 45 days for edits |
| Weekly | Sundays 21:00 UTC | Read the whole All News list (about 180 pages) and count its rows |
| Monthly | 1st, 22:00 UTC | Re-fetch the recent articles of every source to detect edits |

A new BNM notice should appear within a few hours at worst; the schedule asks for every 30 minutes, but GitHub
throttles scheduled runs (we have seen 2 to 6 hours between runs on a free repo). The search page shows when every
source was last confirmed working, and warns when one is failing, so a quiet day is distinguishable from a stuck pipeline. GitHub treats scheduled
runs as best-effort, so they can start late or be skipped under load. If the push is rejected, the workflow retries up to 4 times. You can also run it by hand:
Actions → *update-notices* → *Run workflow* with `mode` = `discover | recheck | reconcile | deep | backfill`.

## Run locally

```bash
pip install -r requirements-scraper.txt -r requirements.txt uvicorn
python -m scraper.collect --full          # backfill 2009 → now (~12 min, 0.8s between requests)
uvicorn api.index:app --reload            # http://127.0.0.1:8000  (docs at /docs)
```

Other collector modes: `--years 2015-2018`, `--recheck-days 45`, `--recheck-all`, `--listing-only`, and
`--sources notice,fmc` to run only some sources (`notice`, `fmc`, `speech`, `press`; `mps`, `policy` and `fep` are retired).
`--years 2025` takes everything on the list from that year on, which can add duplicates of older items, so use it on a copy first.

## Deploy

1. Push to GitHub (commit the generated `data/`).
2. Vercel → *Add New Project* → import the repo. No build settings needed.
3. Actions → *update-notices* → *Run workflow* (`mode: reconcile`) to confirm the bot can push.
   For that, set Settings → Actions → General → Workflow permissions to **Read and write**.

### How Vercel routing works (important)

`vercel.json` rewrites every path to the single function `api/index.py`, and bundles `data/` and
`web/` with it. Vercel hands the function the rewrite destination (`/api/index`), not the URL that
was requested, so the rewrite forwards the original path as `?__p=<path>`. A small ASGI wrapper
(`RestorePath` in `api/index.py`) restores that path before routing. Without it every URL
reached the app as `/api/index` and returned 404 or the home page. Direct requests to
`/api/index/...` also work as a fallback.

## Status and what is verified

| Item | Status |
|---|---|
| API endpoints, filters, 404/422 handling | Tested locally against the real data |
| Vercel deployment and routing | Tested on a preview and on production: `/health`, `/years`, `/notices` filters, 404 |
| Search page | Tested in a headless browser locally (search, expand a notice, no console errors); not re-checked on production |
| GitHub Action (`update.yml`) | **Not yet run.** First run needs *Read and write* workflow permissions; use `mode: reconcile` |
| Scheduled runs | Not yet observed; check the Actions tab after the first day |

## When BNM changes its website again

This broke once already: after the relaunch every run stayed green while collecting nothing, for about a week. So
the collector now treats "I could not read this" as a problem instead of quietly storing nothing:

- **Each source is checked every run.** A listing that errors, returns no rows, or *redirects somewhere else* (the
  old notices address now lands on All News) is recorded in `data/health.json` with when it started failing.
  "Nothing new" is normal and is not a problem; "nothing on the page" is.
- **One GitHub issue, not an email every 30 minutes.** After each run `python -m scraper.alert` opens one issue
  ("Collector health: BNM data is not updating") when something breaks, comments if the problems change, and closes it
  when everything works again. It needs the `issues: write` permission, which the workflow has.
- **The page says so.** `/health` includes the collector's problems and the last time every source worked. The page
  shows a warning banner when a source is failing, or when nothing has worked for 36 hours.
- **Subscribe to BNM's email alerts** (footer of bnm.gov.my). BNM announced this relaunch on 27 Nov 2026, and that
  notice is the earliest warning you will get.
- Tests run against real pages saved from the new site (`tests/fixtures`): `python -m unittest discover -s tests -t .`

## Verified gotchas about bnm.gov.my (Cloudflare)

These cost real debugging time; the collector already handles them.

- **No cookies.** Persisting `__cf_bm` makes follow-up requests return **403**. The client
  uses a cookie-less session.
- **No `Accept-Language`.** UA + `Accept-Language` returned 403 consistently; plain UA passes.
- **Two `div.journal-content-article` per page.** The first is the "Filter by year" widget;
  the article is the one inside `div.asset-full-content`. The parser is strict on purpose —
  falling back to a wider container silently stores site chrome as content.
- Year pages are **not paginated** (largest year ≈ 77 rows).
- `robots.txt` only disallows `/view.php?*` for generic bots at time of writing.

## Before you rely on it

- Read BNM's [Terms of Use](https://www.bnm.gov.my/terms-of-use) re: reuse/redistribution; this
  repo makes no claim to BNM content. Set `BNM_USER_AGENT` to include a contact.
- Attachments are **linked, not downloaded**. Replaced-in-place PDFs are not detected yet
  (would need HEAD/ETag or hashing).
- Treat `/years` as the completeness check; `fetch_status` ≠ `ok` rows need a look. A few early
  years have a handful of `not_found` / `not_an_article` entries (2009, 2010, 2017).
- If data changes often, the frequent commits could hit your Vercel plan's deployment limits;
  consider an hourly discovery cron (`0 * * * *`).
