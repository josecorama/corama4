"""Tests for Public Notice Illinois radar -> il_local_sync (with Playwright JS fallback)."""

from datetime import date
from types import SimpleNamespace

import daily_ingest
import il_local_sync as L
import ingest_worker


def test_pni_radar_rows_resolves_and_deduplicates(tmp_path):
    reg_csv = tmp_path / "sources.csv"
    reg_csv.write_text(
        "Code,UnitName,Description,bids_url\n"
        "101/035/30,Rockford,City,https://www.rockfordil.gov/Bids.aspx\n"
        "016/075/32,Buffalo Grove,Village,https://www.vbg.org/Bids.aspx\n",
        encoding="utf-8",
    )
    notices = [
        SimpleNamespace(
            title="City Hall Painting",
            issuing_entity="City of Rockford",
            registry_code="101/035/30",
            official_bids_url="https://www.rockfordil.gov/Bids.aspx",
        ),
        SimpleNamespace(
            title="City Hall Carpet",
            issuing_entity="City of Rockford",
            registry_code="101/035/30",
            official_bids_url="https://www.rockfordil.gov/Bids.aspx/",
        ),
        SimpleNamespace(
            title="No official URL lead",
            issuing_entity="Tiny Township",
            registry_code="",
            official_bids_url="",
        ),
        SimpleNamespace(
            title="Direct public bids link",
            issuing_entity="Sample Sanitary District",
            registry_code="",
            official_bids_url="https://samplesanitary.gov/bids",
        ),
    ]

    rows = ingest_worker.pni_radar_rows(notices, str(reg_csv))
    assert len(rows) == 2
    assert rows[0]["Code"] == "101/035/30"
    assert rows[0]["UnitName"] == "Rockford"
    assert rows[1]["Code"] == "PNI-samplesanitary.gov"
    assert rows[1]["bids_url"] == "https://samplesanitary.gov/bids"


def test_playwright_fallback_renders_empty_js_page_but_skips_http_errors():
    row = {"Code": "999/001/30", "UnitName": "Sample", "Description": "City", "bids_url": "https://sample.gov/bids"}
    detail_html = (
        "<html><body><h1>Invitation to Bid - Street Resurfacing 2027</h1>"
        "<p>Sealed bids will be received by the City of Sample Public Works Department for the 2027 Street "
        "Resurfacing Program including asphalt milling, hot-mix asphalt paving, curb and gutter replacement, "
        "ADA sidewalk ramps, pavement markings, and traffic control across designated arterial roadways. "
        "Bid documents are available from the City Clerk. Bids are due January 20, 2027 at 2:00 PM.</p>"
        "</body></html>"
    )
    rendered_list = (
        "<html><body><a href='/bids/street-resurfacing-2027'>Invitation to Bid - Street Resurfacing 2027</a></body></html>"
    )

    class FakeFetcher(L.Fetcher):
        def __init__(self, list_html, playwright_fallback=True):
            super().__init__(delay=0, url_check=lambda u: True, playwright_fallback=playwright_fallback)
            self.list_html = list_html
            self.rendered_calls = 0

        def html(self, url):
            if url == "https://sample.gov/bids":
                return (self.list_html, url) if self.list_html is not None else None
            if url == "https://sample.gov/bids/street-resurfacing-2027":
                return (detail_html, url)
            return None

        def rendered_html(self, url, timeout_ms=20000):
            self.rendered_calls += 1
            return (rendered_list, url)

    # 1. Static HTTP returns empty JS shell (200 OK) -> Playwright fallback extracts the notice
    f_js = FakeFetcher("<html><body><div id='app'>Loading...</div></body></html>", playwright_fallback=True)
    notices = L.fetch_source(row, f_js, today=date(2026, 12, 15))
    assert f_js.rendered_calls == 1
    assert len(notices) == 1 and notices[0]["reject"] is None
    assert notices[0]["payload"]["due_date"] == "20/01/2027"

    # 2. Static HTTP returns None (e.g. 403/WAF/timeout) -> Playwright is NOT called
    f_err = FakeFetcher(None, playwright_fallback=True)
    assert L.fetch_source(row, f_err, today=date(2026, 12, 15)) == []
    assert f_err.rendered_calls == 0

    # 3. Static HTTP already finds links -> Playwright is NOT called
    f_ok = FakeFetcher(rendered_list, playwright_fallback=True)
    notices_ok = L.fetch_source(row, f_ok, today=date(2026, 12, 15))
    assert f_ok.rendered_calls == 0
    assert len(notices_ok) == 1


def test_rendered_html_blocks_non_public_url():
    f = L.Fetcher(delay=0, url_check=lambda u: False, playwright_fallback=True)
    assert f.rendered_html("http://127.0.0.1/internal") is None


def test_playwright_route_blocks_redirect_to_private_network():
    f = L.Fetcher(delay=0, url_check=lambda u: "169.254.169.254" not in u, playwright_fallback=True)

    class FakeRoute:
        def __init__(self, url, responses, is_nav=True):
            self.request = SimpleNamespace(url=url, is_navigation_request=lambda: is_nav)
            self._responses = responses
            self.aborted = False
            self.fulfilled = None
            self.fulfilled_body = None
            self.fetched = []

        def fetch(self, url, max_redirects=0):
            assert max_redirects == 0
            self.fetched.append(url)
            return self._responses[url]

        def abort(self):
            self.aborted = True

        def fulfill(self, response=None, body=None):
            self.fulfilled = response
            self.fulfilled_body = body

        def continue_(self):
            pass

    # Multi-hop redirect where the 2nd hop targets private metadata IP -> aborted before connecting
    r_bad = FakeRoute(
        "https://public.gov/bids",
        {
            "https://public.gov/bids": SimpleNamespace(status=302, headers={"location": "https://public.gov/step2"}),
            "https://public.gov/step2": SimpleNamespace(status=302, headers={"location": "http://169.254.169.254/latest/meta-data/"}),
        },
    )
    f._handle_playwright_route(r_bad)
    assert r_bad.aborted is True
    assert r_bad.fulfilled is None
    assert r_bad.fetched == ["https://public.gov/bids", "https://public.gov/step2"]

    # Validated multi-hop navigation redirect injects <base href> and records final URL
    nav_state = {}
    r_ok = FakeRoute(
        "https://public.gov/bids",
        {
            "https://public.gov/bids": SimpleNamespace(status=302, headers={"location": "https://public.gov/procurement/open-bids"}),
            "https://public.gov/procurement/open-bids": SimpleNamespace(
                status=200,
                headers={"content-type": "text/html"},
                text=lambda: "<html><head><title>Bids</title></head><body></body></html>",
            ),
        },
    )
    f._handle_playwright_route(r_ok, nav_state)
    assert r_ok.aborted is False
    assert r_ok.fulfilled is not None and r_ok.fulfilled.status == 200
    assert nav_state["url"] == "https://public.gov/procurement/open-bids"
    assert '<base href="https://public.gov/procurement/open-bids">' in (r_ok.fulfilled_body or "")


def test_fetch_new_local_payloads_for_rows_dedupes_and_skips_unchanged(monkeypatch):
    captured = {}

    def fake_collect(rows, fetcher=None, max_seconds=None):
        captured["rows"] = rows
        captured["pw"] = getattr(fetcher, "playwright_fallback", False)
        return (
            [
                {"point_key": "il-local:101/035/30:bid-1", "due_date": "2027-01-05", "title": "Painting"},
                {"point_key": "il-local:101/035/30:bid-2", "due_date": "2027-01-10", "title": "Carpet"},
            ],
            [{"agency": "Rockford City", "review": False}],
        )

    monkeypatch.setattr(L, "collect_local_candidates", fake_collect)
    import ingest_approval
    import sam_gov_sync
    monkeypatch.setattr(sam_gov_sync, "_get_qdrant_client", lambda: object())
    monkeypatch.setattr(sam_gov_sync, "collapse_solicitation_versions", lambda x: x)
    monkeypatch.setattr(L, "existing_due_dates", lambda c, keys, col: {"il-local:101/035/30:bid-1": "2027-01-05"})
    monkeypatch.setattr(ingest_approval, "pending_point_due_dates", lambda: {})

    rows = [
        {"Code": "101/035/30", "bids_url": "https://www.rockfordil.gov/Bids.aspx"},
        {"Code": "101/035/30", "bids_url": "https://www.rockfordil.gov/Bids.aspx/"},
    ]
    accepted, reports, checked = L.fetch_new_local_payloads_for_rows(rows, max_seconds=60, playwright_fallback=True)
    assert len(captured["rows"]) == 1
    assert captured["pw"] is True
    assert checked == 1
    assert [p["point_key"] for p in accepted] == ["il-local:101/035/30:bid-2"]

    # If bid-2 is already awaiting approval (even across multiple pending deadlines), radar skips it
    monkeypatch.setattr(
        ingest_approval,
        "pending_point_due_dates",
        lambda: {"il-local:101/035/30:bid-2": {"2027-01-10", "2027-01-15"}},
    )
    accepted2, _, _ = L.fetch_new_local_payloads_for_rows(rows, max_seconds=60, playwright_fallback=True)
    assert accepted2 == []


def test_run_pni_leads_triggers_radar_propose(monkeypatch, tmp_path):
    reg_csv = tmp_path / "sources.csv"
    reg_csv.write_text(
        "Code,UnitName,Description,bids_url\n101/035/30,Rockford,City,https://www.rockfordil.gov/Bids.aspx\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("IL_LOCAL_SOURCES_CSV", str(reg_csv))
    monkeypatch.setenv("PNI_RADAR_INGEST_ENABLED", "true")
    monkeypatch.setenv("PNI_RADAR_PLAYWRIGHT", "true")
    monkeypatch.setenv("IL_LOCAL_INGEST_ENABLED", "true")

    fake_notices = [
        SimpleNamespace(
            title="City Hall Painting",
            issuing_entity="City of Rockford",
            publication_date="2026-12-15",
            registry_code="101/035/30",
            official_bids_url="https://www.rockfordil.gov/Bids.aspx",
        )
    ]

    import sys

    async def fake_scrape(days=7, registry=None):
        return fake_notices

    fake_scraper = SimpleNamespace(scrape=fake_scrape, write_outputs=lambda notices, out: None)
    monkeypatch.setitem(sys.modules, "public_notice_illinois.scraper", fake_scraper)
    monkeypatch.setattr(ingest_worker, "upload_leads", lambda path, day: None)
    sent = []
    monkeypatch.setattr(ingest_worker, "send_mail", lambda rec, subj, body: sent.append(subj))
    radar_calls = []
    monkeypatch.setattr(
        ingest_worker,
        "run_propose_local_rows",
        lambda rows, recipients, base_url, send_email, label="PNI radar", playwright_fallback=False: (
            radar_calls.append((rows, label, playwright_fallback)) or 0
        ),
    )

    rc = ingest_worker.run_pni_leads(["admin@corama.ai"], True, "2026-12-15")
    assert rc == 0
    assert len(sent) == 1
    assert len(radar_calls) == 1
    assert radar_calls[0][0][0]["Code"] == "101/035/30"
    assert radar_calls[0][1] == "PNI radar"
    assert radar_calls[0][2] is True


def test_run_propose_local_rows_creates_pending_batch(monkeypatch):
    monkeypatch.setenv("IL_LOCAL_INGEST_ENABLED", "true")
    monkeypatch.setattr(
        daily_ingest,
        "fetch_new_local_payloads_for_rows",
        lambda rows, max_seconds, playwright_fallback=False: (
            [{"point_key": "il-local:101/035/30:1", "title": "City Hall Painting", "due_date": "2027-01-05"}],
            [{"agency": "Rockford City", "review": False}],
            1,
        ),
    )
    monkeypatch.setattr(daily_ingest, "dedupe", lambda c: c)
    monkeypatch.setattr(daily_ingest, "collapse_solicitation_versions", lambda c: c)
    created = []
    monkeypatch.setattr(
        daily_ingest,
        "create_pending_batch",
        lambda c, source, extra=None: created.append((c, source, extra)) or "tok-123",
    )
    emailed = []
    monkeypatch.setattr(daily_ingest, "build_preview_html", lambda c, conf, rej: f"<html><body>{conf}</body></html>")
    monkeypatch.setattr(daily_ingest, "send_mail", lambda rec, subj, body: emailed.append(subj))

    rc = daily_ingest.run_propose_local_rows(
        [{"Code": "101/035/30", "bids_url": "https://www.rockfordil.gov/Bids.aspx"}],
        ["admin@corama.ai"],
        "https://corama.ai",
        True,
        label="PNI radar",
        playwright_fallback=True,
    )
    assert rc == 0
    assert len(created) == 1
    assert created[0][2]["trigger"] == "PNI radar"
    assert "PNI radar" in emailed[0]


def test_run_propose_local_rows_sends_review_email_when_only_flagged(monkeypatch):
    monkeypatch.setenv("IL_LOCAL_INGEST_ENABLED", "true")
    monkeypatch.setattr(
        daily_ingest,
        "fetch_new_local_payloads_for_rows",
        lambda rows, max_seconds, playwright_fallback=False: (
            [],
            [{"agency": "East St. Louis City", "code": "088/050/30", "passed": 0, "current": 5,
              "reasons": {"no_description": 5}, "bids_url": "https://www.cesl.us/bids.aspx", "review": True}],
            1,
        ),
    )
    monkeypatch.setattr(daily_ingest, "dedupe", lambda c: c)
    monkeypatch.setattr(daily_ingest, "collapse_solicitation_versions", lambda c: c)
    emailed = []
    monkeypatch.setattr(daily_ingest, "send_mail", lambda rec, subj, body: emailed.append((subj, body)))

    rc = daily_ingest.run_propose_local_rows(
        [{"Code": "088/050/30", "bids_url": "https://www.cesl.us/bids.aspx"}],
        ["admin@corama.ai"],
        "https://corama.ai",
        True,
        label="PNI radar",
    )
    assert rc == 0
    assert len(emailed) == 1
    assert "need review" in emailed[0][0] and "PNI radar" in emailed[0][0]
    assert "East St. Louis City" in emailed[0][1]
