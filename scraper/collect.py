#!/usr/bin/env python3
"""Collector for Bank Negara Malaysia (BNM) announcements.

Sources (see README "Scope"). Since BNM's Nov 2026 relaunch, public notices, press releases and speeches come
from one paged list, https://www.bnm.gov.my/news/ (25 rows a page, newest first); each row
links to /news/<slug>/. Financial Markets Committee statements come from their own list.
The Monetary Policy Statement, policy-document and FEP sources are retired (their pages are gone; see RETIRED).

Output (all under ./data, committed to git):
  notices/ press/ speeches/ fmc/ {year}.json   full records incl. body_text and attachments
  mps/ policy/ fep/ {year}.json                retired sources, kept as stored
  index.json            every record without body_text (fast list/search)
  changes.jsonl         append-only event log (notice.created / notice.updated / ...)
  coverage.json         per-source and per-year counts
  health.json           can every source be read? what is failing, since when (scraper.alert reads this)

Usage:
  python -m scraper.collect                      # newest pages of the list; adds what is new
  python -m scraper.collect --recheck-days 45    # also re-fetch recent articles to detect edits
  python -m scraper.collect --full               # read the whole list (about 180 pages) and count its rows
  python -m scraper.collect --sources notice,fmc # only some sources
  python -m scraper.collect --listing-only       # discovery only, no article fetch
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse

from http.cookiejar import DefaultCookiePolicy

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BASE = "https://www.bnm.gov.my"
FMC_URL = BASE + "/committees/fmc/statements"
# BNM relaunched its website on 27 Nov 2026. Public notices, press releases and speeches now share one
# paged list (25 rows a page, newest first); the address of an article is /news/<slug>/ (it was /news-publications/all-news/<slug>/
# until mid-Dec 2026; the slug is unchanged, so ids stay stable).
ALLNEWS_URL = BASE + "/news/"
ALLNEWS_PATH = "/news/"
LEGACY_ALLNEWS_PATH = "/news-publications/all-news/"
SITE_CATEGORY = {"public notices": "notice", "press release": "press", "press releases": "press",
                 "speeches": "speech", "speech": "speech"}
ALLNEWS_MAX_PAGES = 15  # a normal run reads a few pages; --full reads them all
RETIRED = {  # source -> why it is no longer collected on its own (data already stored is kept)
    "mps": "BNM removed the OPR decisions table in its Nov 2026 relaunch; new Monetary Policy "
           "Statements are published as press releases and are collected with them.",
    "policy": "BNM merged the policy-document tables into Standards & Guidelines; new policy documents, "
              "exposure drafts and discussion papers are published as public notices and are collected with them.",
    "fep": "BNM removed the foreign exchange policy announcements page in its Nov 2026 relaunch.",
}
ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("BNM_DATA_DIR", ROOT / "data"))
UA = os.environ.get(
    "BNM_USER_AGENT",
    "bnm-notices-collector/1.0 (personal research; set BNM_USER_AGENT to add contact)",
)
ATTACH_EXT = {"pdf", "doc", "docx", "xls", "xlsx", "xlsm", "csv", "zip", "ppt", "pptx"}
HISTORICAL_AFTER_DAYS = 14  # notices published longer ago than this are "historical imports"

log = logging.getLogger("bnm")


# --------------------------------------------------------------------------- http
class Client:
    def __init__(self, delay: float = 0.8, timeout: int = 40):
        self.delay, self.timeout, self._last = delay, timeout, 0.0
        self.s = requests.Session()
        # BNM sits behind Cloudflare. Verified: (1) UA + Accept-Language header -> 403, and
        # (2) persisting cookies (__cf_bm) makes later requests 403. So: minimal headers, no cookie jar.
        self.s.headers.update({"User-Agent": UA})
        self.s.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
        retry = Retry(total=4, backoff_factor=1.5, status_forcelist=(429, 500, 502, 503, 504),
                      allowed_methods=("GET", "HEAD"), respect_retry_after_header=True)
        self.s.mount("https://", HTTPAdapter(max_retries=retry))

    def get(self, url: str) -> requests.Response:
        wait = self.delay - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        try:
            # Cloudflare returns 403 when it throttles sustained crawling (seen after ~700 requests).
            # Back off and retry instead of recording a failure; urllib3's Retry ignores 403.
            for attempt, pause in enumerate((0, 30, 90)):
                if pause:
                    log.warning("403 from BNM, backing off %ss (attempt %s) %s", pause, attempt + 1, url[-60:])
                    time.sleep(pause)
                resp = self.s.get(url, timeout=self.timeout)
                if resp.status_code != 403:
                    break
            return resp
        finally:
            self._last = time.monotonic()


# ------------------------------------------------------------------------ parsing
def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def notice_id(url: str) -> str:
    """Stable id: the slug of a BNM article (/-/slug, or the last segment of a new-style address), else a
    short hash of the URL."""
    m = re.match(re.escape(BASE) + r"/-/([^?#]+)", url) or re.match(
        re.escape(BASE) + r"/(?:news|news-publications/all-news|our-roles/[a-z0-9/-]+?)/([a-z0-9][^/?#]*)/?$", url)
    if m:
        slug = m.group(1).strip("/")
        if re.fullmatch(r"[A-Za-z0-9._~-]+", slug):  # URL-safe slug only
            return slug
    # a few legacy 2009 URLs embed raw HTML fragments in the slug -> use a stable hash instead
    return "x-" + hashlib.sha1(url.encode()).hexdigest()[:12]


def parse_listing(html: str, year: int) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    if soup.select_one('[class*="pagination"], a[href*="_cur="]'):
        log.warning("year %s: pagination markers found - listing may be incomplete", year)
    items, seen = [], set()
    for tr in soup.select("tr"):
        tds = tr.find_all("td")
        if len(tds) < 2:
            continue
        try:
            d = datetime.strptime(_clean(tds[0].get_text()), "%d %b %Y").date()
        except ValueError:
            continue
        links = [(a.get_text(strip=True), urldefrag(urljoin(BASE, a["href"]))[0])
                 for a in tr.find_all("a", href=True)]
        if not links:
            continue
        cell = _clean(tds[1].get_text())
        label = cell or next((t for t, _ in links if t), "")
        link_url = next((u for t, u in links if t), links[0][1])
        # canonical = the BNM article page if present, else whatever the row links to
        url = next((u for _, u in links if u.startswith((BASE + "/-/", BASE + "/our-roles/"))), link_url)
        if url in seen:
            continue
        seen.add(url)
        items.append({
            "id": notice_id(url), "url": url, "link_url": link_url,
            "title": _clean(label), "published_date": d.isoformat(), "year": d.year,
        })
    return items




def parse_allnews_listing(html: str) -> list[dict]:
    """Rows of BNM's All News list: date | category | title, each row a link to the article."""
    soup = BeautifulSoup(html, "lxml")
    items, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"].split("#")[0]
        m = re.fullmatch(r"(?:%s|%s)([^/?]+)/?" % (re.escape(ALLNEWS_PATH), re.escape(LEGACY_ALLNEWS_PATH)), href)
        if not m or href in seen:
            continue
        texts = [_clean(x.get_text()) for x in a.find_all("span") if _clean(x.get_text())]
        if len(texts) < 3:
            continue
        try:
            d = datetime.strptime(texts[0], "%d %b %Y").date()
        except ValueError:
            continue
        seen.add(href)
        rest = texts[1:]                      # the category pill appears twice (mobile and desktop layouts)
        title = max(rest, key=len)
        site_cat = next((t for t in rest if t != title), rest[0])
        url = BASE + href if href.endswith("/") else BASE + href + "/"
        items.append({
            "id": m.group(1), "url": url, "link_url": url,
            "title": title,
            "published_date": d.isoformat(), "year": d.year,
            "site_category": site_cat, "category": SITE_CATEGORY.get(site_cat.lower(), "notice"),
        })
    return items


def allnews_last_page(html: str) -> int:
    pages = [int(n) for n in re.findall(r"pageNumber=(\d+)", html)]
    return max(pages) if pages else 1


def parse_article_v2(html: str) -> dict | None:
    """An article on the relaunched site: <h1> title, body in div.prose, files linked under /media/."""
    soup = BeautifulSoup(html, "lxml")
    main = soup.find("main")
    h1 = main.find("h1") if main else None
    if main is None or h1 is None:
        return None
    prose = max(main.select("div.prose"), key=lambda d: len(d.get_text()), default=None)
    attachments, seen = [], set()
    for a in main.find_all("a", href=True):
        href = urldefrag(urljoin(BASE, a["href"]))[0]
        path = href.split("?")[0]
        ext = path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""
        if href in seen or not (ext in ATTACH_EXT or "/media/" in path or "/documents/" in path):
            continue
        seen.add(href)
        attachments.append({"url": href, "label": _clean(a.get_text()),
                            "filename": path.rsplit("/", 1)[-1], "ext": ext})
    text = ""
    if prose is not None:
        for t in prose.select("script, style"):
            t.decompose()
        text = "\n".join(ln for ln in (_clean(x) for x in prose.get_text("\n").splitlines()) if ln)
    return {"page_title": _clean(h1.get_text()), "release_date": None, "body_text": text, "attachments": attachments}


def parse_article(html: str) -> dict | None:
    soup = BeautifulSoup(html, "lxml")
    # Strict + scoped. The page contains TWO div.journal-content-article: the first is the
    # "Filter by year" widget (site chrome), the real article is inside div.asset-full-content.
    # No fallback to wider containers: that would silently store chrome as "content".
    node = soup.select_one("div.asset-full-content div.journal-content-article")
    if node is None:
        return None
    wrap = soup.select_one("div.asset-full-content")
    m = re.search(r"Release Date:?\s*(\d{1,2} [A-Za-z]{3} \d{4})", wrap.get_text(" ") if wrap else "")
    release = None
    if m:
        try:
            release = datetime.strptime(m.group(1), "%d %b %Y").date().isoformat()
        except ValueError:
            pass
    for t in node.select("script, style"):
        t.decompose()
    attachments, seen = [], set()
    for a in node.find_all("a", href=True):
        href = urldefrag(urljoin(BASE, a["href"]))[0]
        path = href.split("?")[0]
        ext = path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""
        if href in seen or not (ext in ATTACH_EXT or "/documents/" in href):
            continue
        seen.add(href)
        attachments.append({"url": href, "label": _clean(a.get_text()),
                            "filename": path.rsplit("/", 1)[-1], "ext": ext})
    text = "\n".join(ln for ln in (_clean(x) for x in node.get_text("\n").splitlines())
                     if ln and ln not in ("Reading:", "Share:"))
    h2 = soup.select_one("div.asset-full-content h2, div.asset-content h2")
    return {"page_title": _clean(h2.get_text()) if h2 else "", "release_date": release,
            "body_text": text, "attachments": attachments}


def sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------------ storage
def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_json(path: Path, obj, indent=1) -> bool:
    """Write only if content changed (keeps git history and Vercel deploys quiet)."""
    new = json.dumps(obj, ensure_ascii=False, indent=indent, sort_keys=True) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == new:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new, encoding="utf-8")
    return True


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# -------------------------------------------------------------------------- core
ARTICLE_PREFIXES = (BASE + "/-/", BASE + ALLNEWS_PATH, BASE + LEGACY_ALLNEWS_PATH, BASE + "/our-roles/")


def fetch_article(client: Client, rec: dict) -> None:
    """Fill body/attachments/hashes on rec in place; record failure instead of raising."""
    rec["last_checked_at"] = now_iso()
    if not rec["url"].startswith(ARTICLE_PREFIXES):
        # row links straight to a PDF / external site / other BNM page: nothing to scrape
        rec.update(fetch_status="not_an_article", fetch_error=None)
        rec.setdefault("body_text", "")
        rec.setdefault("attachments", [])
        if rec["url"].split("?")[0].lower().rsplit(".", 1)[-1] in ATTACH_EXT:
            rec["attachments"] = [{"url": rec["url"], "label": rec["title"],
                                   "filename": rec["url"].rsplit("/", 1)[-1],
                                   "ext": rec["url"].split("?")[0].rsplit(".", 1)[-1].lower()}]
        rec["body_hash"] = sha(rec["body_text"])
        rec["content_hash"] = sha(rec["body_hash"] + "|" + "|".join(a["url"] for a in rec["attachments"]))
        return
    try:
        r = client.get(rec["url"])
        if r.status_code == 404:  # genuinely dead link: don't retry on every run
            rec.update(fetch_status="not_found", fetch_error="HTTP 404")
            rec.setdefault("body_text", "")
            rec.setdefault("attachments", [])
            rec["body_hash"] = sha(rec["body_text"])
            rec["content_hash"] = sha(rec["body_hash"])
            return
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        parsed = parse_article(r.text) if rec["url"].startswith(BASE + "/-/") else parse_article_v2(r.text)
        if parsed is None:
            raise RuntimeError("article container not found")
    except Exception as e:  # noqa: BLE001 - record and move on
        rec["fetch_status"], rec["fetch_error"] = "error", str(e)[:200]
        rec.setdefault("body_text", "")
        rec.setdefault("attachments", [])
        return
    rec.update(fetch_status="ok", fetch_error=None, body_text=parsed["body_text"],
               attachments=parsed["attachments"], release_date=parsed["release_date"])
    rec["body_hash"] = sha(parsed["body_text"])
    rec["content_hash"] = sha(rec["body_hash"] + "|" + "|".join(sorted(a["url"] for a in parsed["attachments"])))


def is_historical(published: str) -> bool:
    return date.fromisoformat(published) < date.today() - timedelta(days=HISTORICAL_AFTER_DAYS)


# Sources other than the per-year Public Notices listing share one engine. A source says where its
# listing pages are and how to parse them; the engine does create / edit / removal bookkeeping, writes
# data/<dir>/{year}.json and emits the same events as notices.
DATA_DIRS = {"notice": "notices", "mps": "mps", "policy": "policy", "fmc": "fmc", "fep": "fep",
             "speech": "speeches", "press": "press"}


def _path(u: str) -> str:
    return urlparse(u).path.rstrip("/") or "/"


def _get_ok(client: Client, url: str) -> str:
    """Fetch a listing page. A page that redirects elsewhere counts as a failure: that is exactly how
    BNM's Nov 2026 relaunch broke us (old list addresses started landing on different pages)."""
    resp = client.get(url)
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code} {url[-60:]}")
    if _path(resp.url) != _path(url):
        raise RuntimeError(f"moved: {_path(url)} now lands on {_path(resp.url)}")
    return resp.text


def _tag(items: list[dict], category: str) -> list[dict]:
    for it in items:
        it["category"] = category
    return items


def listing_single(url: str, parser, category: str, keep=None):
    """One page that lists everything. `keep` drops rows we already hold, but only AFTER the check that the
    page itself still has rows: "nothing new" is normal, "nothing on the page" means the layout changed."""
    def run(client, args):
        items = _tag(parser(_get_ok(client, url)), category)
        if not items:
            raise RuntimeError("listing parsed to 0 rows (layout change?)")
        client.raw_listed = {**getattr(client, "raw_listed", {}), category: len(items)}
        if keep:
            items = keep(items)
        if args.years:
            wanted = set(parse_years(args.years))
            items = [i for i in items if i["year"] in wanted]
        # rows dropped by `keep` are held under another address, so absence says nothing about them:
        # an empty `covered` set means "judge no stored item as removed"
        return items, (set() if keep else None)
    return run


FIRST_DATE = "2009-01-01"  # our data starts here; BNM's list goes back to 1996
ALLNEWS_OVERLAP_DAYS = 3  # re-look this far behind the newest stored item; matching drops what we already hold


def norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (t or "").lower())


_FILLER = {"a", "an", "the", "of", "and", "or", "for", "to", "in", "on", "at", "by", "with", "from", "as", "is", "are"}


def speech_event(title: str) -> set[str] | None:
    """The part of a speech title after "at": BNM reworded speech titles in the relaunch ("Governor's Keynote
    Address at the 103rd Reunion Dinner" is now "Keynote Address by Governor Dato' Sri ... at the 103rd Reunion
    Dinner"), but the event stays the same. None when the title has no event part."""
    _, sep, event = (title or "").lower().replace("\u2019", "'").partition(" at ")
    words = {w for w in re.findall(r"[a-z0-9]+", event) if w not in _FILLER and len(w) > 1}
    return words if sep and len(words) >= 2 else None


def speaker_role(title: str) -> str | None:
    """"deputy governor" / "assistant governor" / "governor" if the title names one before the event, else None."""
    head = (title or "").lower().replace("\u2019", "'").partition(" at ")[0]
    for role in ("deputy governor", "assistant governor", "governor"):
        if role in head:
            return role
    return None


def same_item(row: dict, title: str, category: str) -> bool:
    """Is this row of the new list an item we already hold (title and category of the stored one given)?
    Exact title, ignoring punctuation and case. Speeches are also compared by event, because their titles
    were reworded. Anything looser is deliberately NOT done: items in a series ("Imposition of Administrative
    Monetary Penalty on A" / "... on B") share most words, and dropping one as a copy would lose a real notice."""
    if norm_title(row["title"]) == norm_title(title):
        return True
    if row["category"] == "speech" and category == "speech":
        a, b = speech_event(row["title"]), speech_event(title)
        same_event = bool(a and b and (a == b or (len(a & b) >= 3 and len(a & b) / len(a | b) >= 0.6)))
        # two speakers at one event on one day are two speeches: only call it the same item when both
        # titles name the same, known BNM role
        role = speaker_role(row["title"])
        return same_event and role is not None and role == speaker_role(title)
    return False


def stored_ids() -> set[str]:
    return {r["id"] for r in read_json(DATA / "index.json", [])}


def canon(url: str) -> str:
    """The current address of an article: the list moved from /news-publications/all-news/ to /news/ in Dec
    2026 and the slug stayed, so a stored old-path address and the new row are the same article."""
    return BASE + ALLNEWS_PATH + url[len(BASE + LEGACY_ALLNEWS_PATH):] if url.startswith(BASE + LEGACY_ALLNEWS_PATH) else url


def stored_lookup() -> tuple[set[str], dict[str, list[tuple[str, str]]], str | None]:
    """From data/index.json: the addresses we store, the (title, category) of items stored under an OLD address
    by date, and the newest stored date. Matching on date and title is how we avoid storing an item twice now
    that BNM gave every article a new address."""
    idx = read_json(DATA / "index.json", [])
    old: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for r in idx:
        if not r["url"].startswith((BASE + ALLNEWS_PATH, BASE + LEGACY_ALLNEWS_PATH)):
            old[r["published_date"]].append((r["title"], r.get("category", "notice")))
    return {canon(r["url"]) for r in idx}, old, max((r["published_date"] for r in idx), default=None)


def _near(d: str) -> list[str]:
    day = date.fromisoformat(d)
    return [(day + timedelta(days=n)).isoformat() for n in (-1, 0, 1)]


def held(row: dict, old: dict[str, list[tuple[str, str]]]) -> bool:
    """Do we hold this row under an old address? Allows a one-day difference: the new list dates some items a
    day earlier than the old pages did (22 vs 23 Oct 2026, 15 vs 16 Oct 2015)."""
    return any(same_item(row, t, c) for d in _near(row["published_date"]) for t, c in old.get(d, ()))


def drop_stored_duplicates(items: list[dict]) -> list[dict]:
    urls, old, _ = stored_lookup()
    return [i for i in items if i["url"] in urls or not held(i, old)]


def allnews_rows(client: Client, args) -> list[dict]:
    """Read the All News list (all three categories, newest first) once per run and keep the rows worth
    processing: new ones, plus ones already stored under their new address (so edits are still noticed).
    Rows we hold under an old address are skipped; rows older than the cutoff are only counted."""
    if getattr(client, "_allnews", None) is not None:
        return client._allnews
    urls, old, newest = stored_lookup()
    ids = stored_ids()
    cutoff = date.fromisoformat(newest) - timedelta(days=ALLNEWS_OVERLAP_DAYS) if newest else date.min
    cutoff = min(cutoff, date.today() - timedelta(days=args.recheck_days))
    if args.years:
        cutoff = date(min(parse_years(args.years)), 1, 1)
    kept, stats = [], {"rows": 0, "matched_old": 0, "unmatched_old": 0, "gap_filled": 0, "pages": 0,
                       "unknown_categories": set()}
    totals: dict[str, int] = defaultdict(int)
    page, last = 1, None
    while True:
        html = _get_ok(client, ALLNEWS_URL if page == 1 else f"{ALLNEWS_URL}?pageNumber={page}")
        rows = parse_allnews_listing(html)
        if not rows:
            if page == 1:
                raise RuntimeError("All News list parsed to 0 rows (layout change?)")
            break
        stats["pages"] += 1
        last = last or allnews_last_page(html)
        for r in rows:
            stats["rows"] += 1
            totals[r["category"]] += 1
            seen_url = canon(r["url"]) in urls
            if r["id"] in ids and not seen_url:   # an old item already has this id: keep them apart
                r["id"] = f"{r['id']}-{hashlib.sha1(r['url'].encode()).hexdigest()[:6]}"
            if r["site_category"].lower() not in SITE_CATEGORY:
                stats["unknown_categories"].add(r["site_category"])
            if seen_url:
                if r["published_date"] >= cutoff.isoformat():
                    kept.append(r)
            elif held(r, old):
                stats["matched_old"] += 1
            elif r["published_date"] >= cutoff.isoformat():
                kept.append(r)
            elif args.full and r["published_date"] >= FIRST_DATE and not any(old.get(d) for d in _near(r["published_date"])):
                kept.append(r)            # nothing of ours on that day or either side: a real gap
                stats["gap_filled"] += 1
            else:
                stats["unmatched_old"] += 1
        reached_cutoff = min(r["published_date"] for r in rows) < cutoff.isoformat()
        if page >= (last if args.full else ALLNEWS_MAX_PAGES) or (reached_cutoff and not args.full):
            break
        page += 1
    client._allnews, client.allnews_stats, client.allnews_totals = kept, stats, totals
    log.info("all-news: %s rows over %s pages, %s kept (%s filling gaps), %s matched old, %s older and unmatched",
             stats["rows"], stats["pages"], len(kept), stats["gap_filled"], stats["matched_old"], stats["unmatched_old"])
    return kept


def listing_allnews(category: str):
    def run(client, args):
        return [dict(r) for r in allnews_rows(client, args) if r["category"] == category], set()
    return run


SOURCES = {
    "fmc": listing_single(FMC_URL, lambda h: parse_listing(h, 0), "fmc", keep=drop_stored_duplicates),
    "notice": listing_allnews("notice"),
    "speech": listing_allnews("speech"),
    "press": listing_allnews("press"),
}
ALLNEWS_SOURCES = ("notice", "speech", "press")


def load_owners() -> dict[str, str]:
    """id -> category for everything already stored, so a document listed in two places is kept once."""
    owners: dict[str, str] = {}
    for cat, sub in DATA_DIRS.items():
        for f in sorted((DATA / sub).glob("*.json")):
            for r in read_json(f, []):
                owners.setdefault(r["id"], cat)
    return owners


def process_source(client: Client, args, events: list[dict], name: str, owners: dict[str, str]) -> dict:
    """Create / edit / removal bookkeeping for one source."""
    stats = {"listed": 0, "stored": 0, "ok": 0, "errors": 0, "not_an_article": 0, "created": 0,
             "updated": 0, "removed": 0, "listing_error": None, "partial": False}
    ddir = DATA / DATA_DIRS[name]
    existing: dict[str, dict] = {}
    for f in sorted(ddir.glob("*.json")):
        existing.update({r["id"]: r for r in read_json(f, [])})
    try:
        listing, covered = SOURCES[name](client, args)
    except Exception as e:  # noqa: BLE001
        log.error("%s listing failed: %s", name, e)
        stats["listing_error"] = str(e)[:300]
        stats["stored"] = len(existing)
        return stats  # keep existing data untouched

    listing = [i for i in listing if owners.get(i["id"], name) == name]   # skip docs another source already owns
    stats["listed"] = len(listing)
    if name in getattr(client, "raw_listed", {}):   # rows on the page, before dropping ones we already hold
        stats["listed"] = client.raw_listed[name]
    if name in ALLNEWS_SOURCES and args.full:       # a full read of the All News list counts every row of this kind
        stats["listed"] = getattr(client, "allnews_totals", {}).get(name, 0)
    # per-year sources list only some years unless --full: that count says nothing about the whole source
    stats["partial"] = name in ALLNEWS_SOURCES and not args.full
    ts = now_iso()
    recheck_cutoff = date.today() - timedelta(days=args.recheck_days)
    listed_ids = set()

    for item in listing[: args.limit or None]:
        listed_ids.add(item["id"])
        rec = existing.get(item["id"])
        if rec is None:
            rec = {**item, "first_seen_at": ts, "last_changed_at": ts, "listed": True}
            if not args.listing_only:
                fetch_article(client, rec)
            existing[rec["id"]] = rec
            owners[rec["id"]] = name
            stats["created"] += 1
            events.append(_event("notice.created", rec, ts))
            for a in rec.get("attachments", []):
                events.append(_event("attachment.created", rec, ts, attachment=a["url"]))
            continue

        changed = False
        rec["listed"] = True
        if canon(rec["url"]) == item["url"]:   # stored under the old list path: move it to the current address
            rec["url"] = item["url"]
        for k, v in item.items():
            if k in ("id", "url", "attachments"):
                continue
            if rec.get(k) != v:
                rec[k], changed = v, True

        before_atts = {a["url"] for a in rec.get("attachments", [])}
        before_hash, before_status = rec.get("content_hash"), rec.get("fetch_status")
        refreshed = (not args.listing_only and (
            rec.get("fetch_status") in ("error", None)
            or args.recheck_all
            or date.fromisoformat(rec["published_date"]) >= recheck_cutoff))
        if refreshed:
            fetch_article(client, rec)
        if refreshed and rec["fetch_status"] != "error" and before_status != "error" \
                and rec.get("content_hash") != before_hash:
            changed = True
            after_atts = {a["url"] for a in rec["attachments"]}
            for u in sorted(after_atts - before_atts):
                events.append(_event("attachment.created", rec, ts, attachment=u))
            for u in sorted(before_atts - after_atts):
                events.append(_event("attachment.removed", rec, ts, attachment=u))
        if changed:
            rec["last_changed_at"] = ts
            stats["updated"] += 1
            events.append(_event("notice.updated", rec, ts))

    if not args.limit:   # only rows of years we actually listed can be judged "removed"
        scope_years = covered if covered is not None else (set(parse_years(args.years)) if args.years else None)
        for nid, rec in existing.items():
            if (scope_years is None or rec["year"] in scope_years) and nid not in listed_ids and rec.get("listed", True):
                rec["listed"], rec["last_changed_at"] = False, ts
                stats["removed"] += 1
                events.append(_event("notice.removed", rec, ts))

    by_year: dict[int, list[dict]] = {}
    for r in existing.values():
        by_year.setdefault(r["year"], []).append(r)
    for y, rows in by_year.items():
        rows.sort(key=lambda r: (r["published_date"], r["id"]), reverse=True)
        write_json(ddir / f"{y}.json", rows)
    stats["stored"] = len(existing)
    stats["ok"] = sum(r.get("fetch_status") == "ok" for r in existing.values())
    stats["errors"] = sum(r.get("fetch_status") == "error" for r in existing.values())
    stats["not_an_article"] = sum(r.get("fetch_status") == "not_an_article" for r in existing.values())
    return stats


def _event(kind: str, rec: dict, ts: str, **extra) -> dict:
    return {"ts": ts, "event_type": kind, "notice_id": rec["id"], "title": rec["title"],
            "published_date": rec["published_date"], "url": rec["url"],
            "historical": is_historical(rec["published_date"]),
            **({"category": rec["category"]} if rec.get("category") else {}), **extra}


def rebuild_index() -> int:
    rows = []
    seen = set()
    for f in sorted(f for sub in DATA_DIRS.values() for f in (DATA / sub).glob("*.json")):
        for r in read_json(f, []):
            if r["id"] in seen:   # one document listed in two places: keep the first (notices sort first)
                continue
            seen.add(r["id"])
            slim = {k: v for k, v in r.items() if k != "body_text"}
            slim.setdefault("category", "notice")
            slim["body_length"] = len(r.get("body_text", ""))
            slim["attachment_count"] = len(r.get("attachments", []))
            rows.append(slim)
    rows.sort(key=lambda r: (r["published_date"], r["id"]), reverse=True)
    write_json(DATA / "index.json", rows, indent=None)
    return len(rows)


def append_events(events: list[dict]) -> None:
    if not events:
        return
    p = DATA / "changes.jsonl"
    with p.open("a", encoding="utf-8") as fh:
        for e in events:
            fh.write(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n")


def stored_years() -> dict[str, dict]:
    """Per-year counts of stored public notices. `listed` is unknown now that BNM lists notices in one
    paged feed, so it is not reported."""
    out: dict[str, dict] = {}
    for f in sorted((DATA / "notices").glob("*.json")):
        rows = read_json(f, [])
        if rows:
            out[f.stem] = {"stored": len(rows),
                           **{k: sum(r.get("fetch_status") == k for r in rows) for k in ("ok", "not_an_article", "not_found")},
                           "errors": sum(r.get("fetch_status") == "error" for r in rows)}
    return out


def update_coverage(source_stats: dict[str, dict] | None = None) -> None:
    old = read_json(DATA / "coverage.json", {})
    cov = {"years": stored_years(), "sources": dict(old.get("sources", {}))}
    for name, st in (source_stats or {}).items():
        entry = {k: st[k] for k in ("listed", "stored", "ok", "errors", "not_an_article", "listing_error")}
        prev = cov["sources"].get(name)
        if st.get("partial") and not st["listing_error"]:
            entry["listed"] = (prev or {}).get("listed") or None   # only a full read knows the total
        cov["sources"][name] = entry
    for name, why in RETIRED.items():
        stored = sum(len(read_json(f, [])) for f in (DATA / DATA_DIRS[name]).glob("*.json"))
        cov["sources"][name] = {"retired": True, "stored": stored, "note": why}
    cov["total_stored"] = sum(y["stored"] for y in cov["years"].values())
    # timestamp only moves when numbers move, so no-op runs create no commit
    unchanged = {k: v for k, v in old.items() if k != "updated_at"} == cov
    cov["updated_at"] = old.get("updated_at") if unchanged else now_iso()
    write_json(DATA / "coverage.json", cov)


# ------------------------------------------------------------------------------ health
HEALTH_REFRESH_HOURS = 6  # last_ok_at moves at most this often, so quiet runs do not commit


def update_health(source_stats: dict[str, dict], client: Client | None = None) -> dict:
    """Write data/health.json: one status per source, the problems, and when everything last worked.
    A source is 'failed' when its listing errored, could not be read, or moved. Nothing here fails the
    run (it runs every 30 minutes); scraper.alert turns a persistent problem into one GitHub issue and the
    page shows a banner, so a break is noticed within hours instead of staying green and silent."""
    prev = read_json(DATA / "health.json", {})
    now, sources = now_iso(), dict(prev.get("sources", {}))
    for name, st in source_stats.items():
        old = sources.get(name, {})
        if st["listing_error"]:
            sources[name] = {"status": "failed", "problem": st["listing_error"],
                             "failing_since": old.get("failing_since") if old.get("status") == "failed" else now,
                             "last_ok_at": old.get("last_ok_at")}
        else:
            fresh = old.get("status") == "ok" and old.get("last_ok_at") and (
                datetime.fromisoformat(now) - datetime.fromisoformat(old["last_ok_at"])
            ) < timedelta(hours=HEALTH_REFRESH_HOURS)
            sources[name] = {"status": "ok", "problem": None, "failing_since": None,
                             "last_ok_at": old["last_ok_at"] if fresh else now}
    for name, why in RETIRED.items():
        sources[name] = {"status": "retired", "note": why}
    active = {n: e for n, e in sources.items() if e["status"] != "retired"}
    problems = [f"{n}: {e['problem']}" for n, e in sorted(active.items()) if e["status"] == "failed"]
    oks = [e["last_ok_at"] for e in active.values() if e.get("last_ok_at")]
    notes = prev.get("notes", [])
    if hasattr(client, "allnews_stats"):   # recomputed only when the All News list was read this run
        unknown = sorted(client.allnews_stats["unknown_categories"])
        notes = [f"All News has categories we do not know ({', '.join(unknown)}); filed as public notices."] if unknown else []
    health = {"ok": not problems, "problems": problems, "notes": notes,
              "last_success_at": min(oks) if len(oks) == len(active) and oks else prev.get("last_success_at"),
              "sources": dict(sorted(sources.items()))}
    write_json(DATA / "health.json", health)
    return health


def parse_years(spec: str) -> list[int]:
    out: list[int] = []
    for part in spec.split(","):
        a, _, b = part.partition("-")
        out += range(int(a), int(b or a) + 1)
    return sorted(set(out))


ORDER = ["notice", "mps", "policy", "fmc", "fep", "speech", "press"]  # also the dedupe priority between sources


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--full", action="store_true", help="read the whole All News list (slow) and count every row")
    ap.add_argument("--years", help="e.g. 2015-2018 or 2009,2020: take everything on the list from that year on")
    ap.add_argument("--recheck-days", type=int, default=0,
                    help="re-fetch articles published within N days to detect edits")
    ap.add_argument("--recheck-all", action="store_true", help="re-fetch every article")
    ap.add_argument("--listing-only", action="store_true", help="discover only; skip article fetch")
    ap.add_argument("--sources", default="all",
                    help="comma list of notice,fmc,speech,press (default: all; mps, policy and fep are retired)")
    ap.add_argument("--delay", type=float, default=0.8, help="seconds between requests")
    ap.add_argument("--limit", type=int, default=0, help="max rows per source (testing)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")

    initial_import = not (DATA / "index.json").exists()  # empty store => everything is a backfill
    client, events = Client(delay=args.delay), []
    names = [n for n in ORDER if n not in RETIRED] if args.sources == "all" else [n.strip() for n in args.sources.split(",")]
    unknown = [n for n in names if n not in SOURCES and n not in RETIRED]
    if unknown:
        ap.error(f"unknown source(s): {', '.join(unknown)}")
    for n in names:
        if n in RETIRED:
            log.warning("source %s is retired and was skipped: %s", n, RETIRED[n])
    owners = load_owners()
    source_stats: dict[str, dict] = {}
    for name in ORDER:   # fixed order: a document in two listings is kept by the first source
        if name in names and name not in RETIRED:
            st = source_stats[name] = process_source(client, args, events, name, owners)
            log.info("%s listed=%s stored=%s created=%s updated=%s removed=%s errors=%s%s", name, st["listed"],
                     st["stored"], st["created"], st["updated"], st["removed"], st["errors"],
                     f" LISTING_ERROR={st['listing_error']}" if st["listing_error"] else "")

    if initial_import:
        for e in events:
            e["historical"] = True
    append_events(events)
    n = rebuild_index()
    update_coverage(source_stats)
    health = update_health(source_stats, client)
    for p in health["problems"]:
        log.error("PROBLEM %s", p)
    log.info("done: %s events, %s notices in index, health %s", len(events), n, "ok" if health["ok"] else "PROBLEMS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
