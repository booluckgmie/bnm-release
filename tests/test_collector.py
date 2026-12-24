"""Tests for the collector against real pages saved from BNM's relaunched site (tests/fixtures).

Run:  python -m unittest discover -s tests -v

The fixtures are the real HTML BNM served on 7 Dec 2026 (trimmed to the list rows / article body).
If BNM changes its layout again, the live run fails these checks first in production (see
scraper/collect.py update_health) and these tests show what the readers expect.
"""
import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

from scraper import alert, collect

FIX = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


class Parsers(unittest.TestCase):
    def test_allnews_rows(self):
        rows = collect.parse_allnews_listing(fixture("allnews_page.html"))
        self.assertEqual(len(rows), 6)
        first = rows[0]
        self.assertEqual(first["published_date"], "2026-12-01")
        self.assertEqual(first["site_category"], "Public Notices")
        self.assertEqual(first["category"], "notice")
        self.assertTrue(first["url"].startswith("https://www.bnm.gov.my/news-publications/all-news/"))
        self.assertTrue(first["url"].endswith("/"))
        self.assertEqual(first["id"], first["url"].rstrip("/").rsplit("/", 1)[1])
        self.assertGreater(len(first["title"]), 20)
        self.assertNotIn(first["title"], ("Public Notices", "Speeches", "Press Release"))

    def test_allnews_categories_and_pages(self):
        html = fixture("allnews_page.html")
        cats = {r["category"] for r in collect.parse_allnews_listing(html)}
        self.assertTrue(cats <= {"notice", "press", "speech"} and "notice" in cats, cats)
        self.assertGreater(collect.allnews_last_page(html), 100)

    def test_unknown_category_is_filed_as_notice_but_kept_visible(self):
        html = fixture("allnews_page.html").replace("Public Notices", "Brand New Category")
        row = collect.parse_allnews_listing(html)[0]
        self.assertEqual((row["category"], row["site_category"]), ("notice", "Brand New Category"))

    def test_article_v2(self):
        a = collect.parse_article_v2(fixture("article_v2.html"))
        self.assertIn("Stablecoins", a["page_title"])
        self.assertTrue(a["body_text"].startswith("This discussion paper sets out"))
        self.assertEqual([x["ext"] for x in a["attachments"]], ["pdf"])
        self.assertIn("/media/", a["attachments"][0]["url"])

    def test_article_v2_without_a_title_is_not_an_article(self):
        self.assertIsNone(collect.parse_article_v2("<html><body><main><p>Page not found</p></main></body></html>"))

    def test_fmc_list_in_the_new_layout(self):
        rows = collect.parse_listing(fixture("fmc_list.html"), 0)
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0]["title"], "Discussion Summary of IFMC Meeting 3/2026")
        self.assertEqual(rows[0]["published_date"], "2026-10-07")
        self.assertIn("/our-roles/", rows[0]["url"])
        self.assertEqual(rows[0]["id"], "discussion-summary-of-ifmc-meeting-32026")


class Matching(unittest.TestCase):
    """Does a row of the new list count as an item we already hold? Real titles from the data."""

    def row(self, title, category="speech"):
        return {"title": title, "category": category}

    def test_a_reworded_speech_title_is_the_same_item(self):
        new = self.row("Keynote Address by Governor Dato' Sri Abdul Rasheed Ghaffour at the 103rd Reunion Dinner "
                       "of the Malay College Kuala Kangsar Old Boys Association")
        old = "Governor's Keynote Address at the 103rd Reunion Dinner of the Malay College Kuala Kangsar Old Boys Association"
        self.assertTrue(collect.same_item(new, old, "speech"))

    def test_the_same_event_with_another_speaker_is_a_different_speech(self):
        pm = self.row("Keynote Address by the Prime Minister at Sasana Symposium 2025")
        self.assertFalse(collect.same_item(pm, "Governor's Welcoming Address at Sasana Symposium 2025", "speech"))
        dg = self.row("Welcoming Remarks by Deputy Governor Adnan Zaylani at the Global Symposium 2017")
        self.assertFalse(collect.same_item(dg, "Governor's Special Address at the Global Symposium 2017", "speech"))

    def test_series_notices_are_never_merged(self):
        a = self.row("Imposition of Administrative Monetary Penalty on Smile Honesty Forex Sdn. Bhd.", "notice")
        b = "Imposition of Administrative Monetary Penalty on TML Remittance Center Sdn. Bhd."
        self.assertFalse(collect.same_item(a, b, "notice"))

    def test_the_same_notice_with_different_punctuation_is_the_same_item(self):
        a = self.row("Policy Document on Open Finance", "notice")
        self.assertTrue(collect.same_item(a, "policy document on  OPEN finance.", "notice"))

    def test_a_speech_is_not_matched_to_another_kind_of_item_by_event(self):
        self.assertFalse(collect.same_item(self.row("Keynote Address by Governor Ghaffour at the Reunion Dinner 2026"),
                                           "Governor's Keynote Address at the Reunion Dinner 2026", "press"))

    def test_a_title_with_no_event_part_needs_an_exact_match(self):
        self.assertFalse(collect.same_item(self.row("Ucapan Timbalan Gabenor Adnan Zaylani"), "Deputy Governor's Speech", "speech"))


class FakeResp:
    def __init__(self, url, text, status=200):
        self.url, self.text, self.status_code = url, text, status


class FakeClient:
    """Serves one page for every address (or a redirect / error)."""
    def __init__(self, text="", land_on=None, status=200):
        self.text, self.land_on, self.status = text, land_on, status
        self.asked = []

    def get(self, url):
        self.asked.append(url)
        if "pageNumber=" in url:   # the fixture is page 1; every later page is empty, which ends the read
            return FakeResp(url, "<html><body><main></main></body></html>")
        return FakeResp(self.land_on or url, self.text, self.status)


def args(**kw):
    base = dict(full=False, years=None, recheck_days=0)
    return SimpleNamespace(**{**base, **kw})


class Listing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._data = collect.DATA
        collect.DATA = Path(self.tmp.name)
        self.addCleanup(setattr, collect, "DATA", self._data)
        self.page = fixture("allnews_page.html")
        self.rows = collect.parse_allnews_listing(self.page)

    def store(self, rows):
        """Write data/index.json; real rows always carry an id (the last part of the address)."""
        collect.write_json(collect.DATA / "index.json",
                           [{"id": r["url"].rstrip("/").rsplit("/", 1)[-1], **r} for r in rows])

    def test_new_rows_are_kept(self):
        self.store([{"url": "https://www.bnm.gov.my/-/old", "title": "Something else", "published_date": "2026-11-25"}])
        kept = collect.allnews_rows(FakeClient(self.page), args())
        self.assertEqual({r["id"] for r in kept}, {r["id"] for r in self.rows if r["published_date"] >= "2026-11-22"})

    def test_rows_stored_under_the_old_list_path_are_the_same_article(self):
        """Dec 2026: the list moved to /news/ and the slug stayed. An article stored under the old path must not
        come back as a new item with a suffixed id."""
        legacy = [dict(r) for r in self.rows]
        self.assertTrue(all("/news-publications/all-news/" in r["url"] for r in legacy))
        self.store(legacy)
        moved = self.page.replace("/news-publications/all-news/", "/news/")
        kept = collect.allnews_rows(FakeClient(moved), args(recheck_days=3650))
        self.assertEqual({r["id"] for r in kept}, {r["id"] for r in legacy})   # same ids, no hash suffix
        self.assertTrue(all(r["url"].startswith("https://www.bnm.gov.my/news/") for r in kept))
        self.assertEqual(collect.canon(legacy[0]["url"]), legacy[0]["url"].replace("/news-publications/all-news/", "/news/"))

    def test_rows_stored_under_an_old_address_are_not_stored_twice(self):
        target = self.rows[0]
        self.store([{"url": "https://www.bnm.gov.my/-/old-slug", "title": target["title"].upper() + " .",
                     "published_date": target["published_date"]}])
        kept = collect.allnews_rows(FakeClient(self.page), args())
        self.assertNotIn(target["id"], {r["id"] for r in kept})

    def test_rows_already_stored_under_the_new_address_stay_in_the_list_so_edits_are_seen(self):
        target = self.rows[0]
        self.store([{"url": target["url"], "title": target["title"], "published_date": target["published_date"]}])
        kept = collect.allnews_rows(FakeClient(self.page), args())
        self.assertIn(target["id"], {r["id"] for r in kept})

    def test_a_one_day_date_difference_still_counts_as_held(self):
        target = self.rows[0]
        day_before = (date.fromisoformat(target["published_date"]) - timedelta(days=1)).isoformat()
        self.store([{"url": "https://www.bnm.gov.my/-/old-slug", "title": target["title"], "published_date": day_before}])
        kept = collect.allnews_rows(FakeClient(self.page), args())
        self.assertNotIn(target["id"], {r["id"] for r in kept})

    NEWEST = {"url": "https://www.bnm.gov.my/-/newest", "title": "Newest item", "published_date": "2026-12-07"}

    def old_row_page(self, day="5 Mar 2015"):
        """The fixture page with its first row moved to an old date."""
        first = self.rows[0]
        return self.page.replace(">1 Dec 2026<", f">{day}<", 1), first

    def test_a_full_read_fills_a_real_gap_with_an_old_item(self):
        page, first = self.old_row_page()
        self.store([self.NEWEST, {"url": "https://www.bnm.gov.my/-/x", "title": "Unrelated", "published_date": "2015-01-02"}])
        kept = collect.allnews_rows(FakeClient(page), args(full=True))
        self.assertIn(first["id"], {r["id"] for r in kept})
        self.assertNotIn(first["id"], {r["id"] for r in collect.allnews_rows(FakeClient(page), args(full=False))})

    def test_a_full_read_does_not_fill_a_gap_next_to_something_we_hold(self):
        page, first = self.old_row_page()
        self.store([self.NEWEST, {"url": "https://www.bnm.gov.my/-/x", "title": "Unrelated", "published_date": "2015-03-06"}])
        kept = collect.allnews_rows(FakeClient(page), args(full=True))
        self.assertNotIn(first["id"], {r["id"] for r in kept})

    def test_a_full_read_does_not_import_items_from_before_2009(self):
        page, first = self.old_row_page("5 Mar 2005")
        self.store([self.NEWEST])
        kept = collect.allnews_rows(FakeClient(page), args(full=True))
        self.assertNotIn(first["id"], {r["id"] for r in kept})

    def test_a_new_address_whose_slug_is_already_an_old_id_gets_its_own_id(self):
        target = self.rows[0]
        self.store([{"id": target["id"], "url": "https://www.bnm.gov.my/-/" + target["id"], "title": "A different item",
                     "published_date": "2017-01-05"}])
        kept = {r["url"]: r["id"] for r in collect.allnews_rows(FakeClient(self.page), args())}
        self.assertIn(target["url"], kept)
        self.assertNotEqual(kept[target["url"]], target["id"])
        self.assertTrue(kept[target["url"]].startswith(target["id"] + "-"))

    def test_nothing_new_is_not_a_failure(self):
        self.store([{"url": r["url"], "title": r["title"], "published_date": r["published_date"]} for r in self.rows]
                   + [{"url": "https://www.bnm.gov.my/-/x", "title": "x", "published_date": "2099-01-01"}])
        collect.allnews_rows(FakeClient(self.page), args())  # must not raise

    def test_news_list_after_the_dec_2026_move(self):
        """BNM moved the list to /news/ (25 rows a page, 177 pages); the slug, and so the id, is unchanged."""
        html = fixture("news_list_v3.html")
        rows = collect.parse_allnews_listing(html)
        self.assertEqual(len(rows), 25)
        self.assertEqual(collect.allnews_last_page(html), 177)
        first = rows[0]
        self.assertEqual(first["published_date"], "2026-12-22")
        self.assertEqual(first["category"], "notice")
        self.assertTrue(first["url"].startswith("https://www.bnm.gov.my/news/"))
        self.assertEqual(first["id"], first["url"].rstrip("/").rsplit("/", 1)[1])
        self.assertEqual({r["category"] for r in rows}, {"notice", "press", "speech"})
        self.assertEqual(collect.notice_id(first["url"]), first["id"])
        legacy = first["url"].replace("/news/", "/news-publications/all-news/")
        self.assertEqual(collect.notice_id(legacy), first["id"])

    def test_an_empty_page_is_a_failure(self):
        with self.assertRaisesRegex(RuntimeError, "0 rows"):
            collect.allnews_rows(FakeClient("<html><body><main>Welcome</main></body></html>"), args())

    def test_a_list_that_moved_is_a_failure(self):
        client = FakeClient(self.page, land_on="https://www.bnm.gov.my/news-publications/something-else/")
        with self.assertRaisesRegex(RuntimeError, "moved"):
            collect.allnews_rows(client, args())

    def test_an_http_error_is_a_failure(self):
        with self.assertRaisesRegex(RuntimeError, "HTTP 404"):
            collect.allnews_rows(FakeClient("not found", status=404), args())

    def test_fmc_rows_we_hold_are_dropped_but_an_empty_page_still_fails(self):
        fmc = fixture("fmc_list.html")
        listed = collect.parse_listing(fmc, 0)
        self.store([{"url": "https://www.bnm.gov.my/-/old", "title": r["title"], "published_date": r["published_date"]}
                    for r in listed])
        run = collect.SOURCES["fmc"]
        items, covered = run(FakeClient(fmc), args())
        self.assertEqual(items, [])       # all held already: normal
        self.assertEqual(covered, set())  # and none of ours may be judged "removed" because of it
        with self.assertRaisesRegex(RuntimeError, "0 rows"):
            run(FakeClient("<html><body><table></table></body></html>"), args())


class Health(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._data = collect.DATA
        collect.DATA = Path(self.tmp.name)
        self.addCleanup(setattr, collect, "DATA", self._data)

    ok = {"listing_error": None}

    def test_a_failing_source_is_reported_and_keeps_the_last_good_time(self):
        h = collect.update_health({"notice": self.ok, "press": self.ok})
        self.assertTrue(h["ok"])
        good = h["last_success_at"]
        h = collect.update_health({"notice": {"listing_error": "moved: /a now lands on /b"}, "press": self.ok})
        self.assertFalse(h["ok"])
        self.assertEqual(h["problems"], ["notice: moved: /a now lands on /b"])
        self.assertEqual(h["last_success_at"], good)
        self.assertIsNotNone(h["sources"]["notice"]["failing_since"])

    def test_failing_since_does_not_move_while_it_keeps_failing_and_recovery_clears_it(self):
        bad = {"listing_error": "HTTP 404"}
        first = collect.update_health({"notice": bad})["sources"]["notice"]["failing_since"]
        again = collect.update_health({"notice": bad})["sources"]["notice"]["failing_since"]
        self.assertEqual(first, again)
        h = collect.update_health({"notice": self.ok})
        self.assertTrue(h["ok"])
        self.assertIsNone(h["sources"]["notice"]["failing_since"])

    def test_retired_sources_are_never_problems(self):
        h = collect.update_health({"notice": self.ok})
        self.assertEqual({n for n, s in h["sources"].items() if s["status"] == "retired"}, set(collect.RETIRED))
        self.assertTrue(h["ok"])

    def test_a_quiet_run_does_not_change_the_file(self):
        collect.update_health({"notice": self.ok})
        before = (collect.DATA / "health.json").read_text()
        collect.update_health({"notice": self.ok})
        self.assertEqual((collect.DATA / "health.json").read_text(), before)

    def test_an_unknown_category_is_a_note_not_a_problem(self):
        client = SimpleNamespace(allnews_stats={"unknown_categories": {"Reports"}})
        h = collect.update_health({"notice": self.ok}, client)
        self.assertTrue(h["ok"])
        self.assertIn("Reports", h["notes"][0])


class Alert(unittest.TestCase):
    """scraper.alert with a fake `gh`."""

    def run_alert(self, health, open_issues):
        calls = []

        def fake(cmd, **kw):
            calls.append(cmd[1:])
            out = json.dumps(open_issues) if cmd[1:3] == ["issue", "list"] else ""
            return SimpleNamespace(stdout=out)

        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "health.json"
            p.write_text(json.dumps(health))
            alert.main(run=fake, health_path=p)
        return [c for c in calls if c[1] != "list"]

    bad = {"ok": False, "problems": ["notice: moved"], "last_success_at": "2026-12-01T09:00:00+00:00",
           "sources": {"notice": {"status": "failed", "problem": "moved: /a now lands on /b",
                                  "failing_since": "2026-12-02T01:00:00+00:00"}}}

    def test_opens_one_issue_when_something_breaks(self):
        calls = self.run_alert(self.bad, [])
        self.assertEqual([c[:2] for c in calls], [["issue", "create"]])
        self.assertIn(alert.TITLE, calls[0])

    def test_does_nothing_when_the_issue_is_already_up_to_date(self):
        existing = [{"number": 7, "title": alert.TITLE, "body": alert.body(self.bad)}]
        self.assertEqual(self.run_alert(self.bad, existing), [])

    def test_comments_when_the_problems_change(self):
        existing = [{"number": 7, "title": alert.TITLE, "body": "older text"}]
        self.assertEqual([c[:2] for c in self.run_alert(self.bad, existing)], [["issue", "comment"], ["issue", "edit"]])

    def test_closes_the_issue_when_everything_works_again(self):
        good = {"ok": True, "problems": [], "last_success_at": "2026-12-08T00:00:00+00:00", "sources": {}}
        existing = [{"number": 7, "title": alert.TITLE, "body": "x"}]
        self.assertEqual([c[:2] for c in self.run_alert(good, existing)], [["issue", "close"]])

    def test_a_healthy_run_with_no_issue_does_nothing(self):
        good = {"ok": True, "problems": [], "last_success_at": None, "sources": {}}
        self.assertEqual(self.run_alert(good, []), [])


if __name__ == "__main__":
    unittest.main()
