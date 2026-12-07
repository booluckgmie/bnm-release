"""Read-only JSON API over the committed BNM notices dataset (deployed on Vercel).

The API never scrapes. A GitHub Action runs the collector, commits ./data, and Vercel
redeploys on that push - so responses are always served from a consistent snapshot.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlencode

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse

DATA = Path(__file__).resolve().parent.parent / "data"
CATEGORIES = ("notice", "mps", "policy", "fmc", "fep", "speech", "press")
SUBDIRS = ("notices", "mps", "policy", "fmc", "fep", "speeches", "press")
CACHE = "public, s-maxage=900, stale-while-revalidate=3600"

app = FastAPI(
    title="BNM Public Notices API",
    version="1.0.0",
    description="Unofficial mirror of Bank Negara Malaysia public notices "
                "(https://www.bnm.gov.my/notices-announcements). Not affiliated with BNM; "
                "always confirm against the source `url` on each record.",
)


class RestorePath:
    """Vercel hands the function the rewrite destination (/api/index), not the requested URL.

    vercel.json forwards the requested path as ?__p=<path>; put it back before routing.
    Direct hits on /api/index[/...] are served at /... as a fallback.
    """

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            pairs = parse_qsl(scope.get("query_string", b"").decode(), keep_blank_values=True)
            forwarded = next((v for k, v in pairs if k == "__p"), None)
            path = scope["path"]
            if forwarded is not None:
                path = "/" + forwarded.lstrip("/")
                rest = [(k, v) for k, v in pairs if k != "__p"]
                scope = {**scope, "query_string": urlencode(rest).encode()}
            else:
                for prefix in ("/api/index", "/api"):
                    if path == prefix or path.startswith(prefix + "/"):
                        path = path[len(prefix):] or "/"
                        break
            scope = {**scope, "path": path}
        await self.inner(scope, receive, send)


app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET"], allow_headers=["*"])


# ------------------------------------------------------------------------ data
@lru_cache(maxsize=1)
def index() -> list[dict]:
    return json.loads((DATA / "index.json").read_text(encoding="utf-8")) if (DATA / "index.json").exists() else []


@lru_cache(maxsize=1)
def by_id() -> dict[str, dict]:
    return {r["id"]: r for r in index()}


@lru_cache(maxsize=32)
def year_file(year: int) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for sub in SUBDIRS:
        p = DATA / sub / f"{year}.json"
        if p.exists():
            out.update({r["id"]: r for r in json.loads(p.read_text(encoding="utf-8"))})
    return out


@lru_cache(maxsize=1)
def coverage() -> dict:
    p = DATA / "coverage.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _set_cache(resp: Response) -> None:
    resp.headers["Cache-Control"] = CACHE


# --------------------------------------------------------------------- endpoints
@app.get("/", include_in_schema=False)
def home():
    page = DATA.parent / "web" / "index.html"
    return HTMLResponse(page.read_text(encoding="utf-8"), headers={"Cache-Control": CACHE})


@app.get("/info", tags=["meta"])
def root(response: Response):
    _set_cache(response)
    return {
        "name": "BNM Public Notices API (unofficial)",
        "data_updated_at": coverage().get("updated_at"),
        "notices": len(index()),
        "by_category": {c: sum(r.get("category", "notice") == c for r in index()) for c in CATEGORIES},
        "endpoints": ["/", "/notices", "/notices/{id}", "/years", "/changes", "/health", "/docs"],
    }


@lru_cache(maxsize=1)
def collector_health() -> dict | None:
    p = DATA / "health.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


@app.get("/health", tags=["meta"])
def health(response: Response):
    """`ok` says the API itself can serve data. `collector` says whether the collector can still read BNM:
    its problems, and the last time every source worked (the page warns when that is old)."""
    _set_cache(response)
    h = collector_health()
    return {"ok": bool(index()), "notices": len(index()),
            "collector": None if h is None else {k: h.get(k) for k in ("ok", "problems", "notes", "last_success_at")}}


@app.get("/years", tags=["meta"])
def years(response: Response):
    """Per-year coverage: rows listed on BNM vs. stored, and fetch failures."""
    _set_cache(response)
    return coverage()


@app.get("/notices", tags=["notices"])
def list_notices(
    response: Response,
    year: int | None = Query(None, ge=2009, le=2100),
    q: str | None = Query(None, min_length=2, description="case-insensitive substring match"),
    scope: Literal["title", "all"] = Query("title", description="'all' also searches the body text"),
    category: Literal["notice", "mps", "policy", "fmc", "fep", "speech", "press"] | None = Query(
        None, description="notice = Public Notices, mps = Monetary Policy Statements (OPR), policy = policy "
                          "documents / exposure drafts / discussion papers, fmc = Financial Markets Committee "
                          "statements, fep = foreign exchange policy announcements, speech, press = press releases"),
    policy_type: str | None = Query(
        None, min_length=2, description="policy only: substring of the type, e.g. 'Exposure Draft', 'Discussion Paper'"),
    date_from: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="YYYY-MM-DD"),
    date_to: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="YYYY-MM-DD"),
    has_attachments: bool | None = None,
    sort: Literal["newest", "oldest"] = "newest",
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    _set_cache(response)
    rows = index()
    if year:
        rows = [r for r in rows if r["year"] == year]
    if category:
        rows = [r for r in rows if r.get("category", "notice") == category]
    if policy_type:
        rows = [r for r in rows if policy_type.lower() in (r.get("policy_type") or "").lower()]
    if date_from:
        rows = [r for r in rows if r["published_date"] >= date_from]
    if date_to:
        rows = [r for r in rows if r["published_date"] <= date_to]
    if has_attachments is not None:
        rows = [r for r in rows if (r["attachment_count"] > 0) == has_attachments]
    if q:
        needle = q.lower()

        def hit(r: dict) -> bool:
            if needle in r["title"].lower() or needle in (r.get("policy_type") or "").lower():
                return True
            return scope == "all" and needle in year_file(r["year"]).get(r["id"], {}).get("body_text", "").lower()

        rows = [r for r in rows if hit(r)]
    if sort == "oldest":
        rows = rows[::-1]
    return {"total": len(rows), "limit": limit, "offset": offset, "data": rows[offset: offset + limit]}


@app.get("/notices/{notice_id}", tags=["notices"])
def get_notice(notice_id: str, response: Response):
    """Full record including body_text and attachment links."""
    _set_cache(response)
    meta = by_id().get(notice_id)
    if not meta:
        raise HTTPException(404, "notice not found")
    return year_file(meta["year"]).get(notice_id, meta)


@app.get("/changes", tags=["events"])
def changes(
    response: Response,
    since: str | None = Query(None, description="ISO timestamp; only events after this"),
    event_type: Literal["notice.created", "notice.updated", "notice.removed",
                        "attachment.created", "attachment.removed"] | None = None,
    include_historical: bool = Query(False, description="include events from the initial backfill"),
    limit: int = Query(100, ge=1, le=500),
):
    """Newest-first event log. Historical (backfill) events are hidden unless requested."""
    _set_cache(response)
    p = DATA / "changes.jsonl"
    events = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line] if p.exists() else []
    if not include_historical:
        events = [e for e in events if not e.get("historical")]
    if since:
        events = [e for e in events if e["ts"] > since]
    if event_type:
        events = [e for e in events if e["event_type"] == event_type]
    events.reverse()
    return {"total": len(events), "data": events[:limit]}


# Vercel serves the ASGI callable named `app`; wrap it so the requested path is restored.
app = RestorePath(app)
