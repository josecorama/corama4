import os
from datetime import date

import pytest

import il_local_sync as L

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "il_local")
TODAY = date(2026, 11, 25)
ROW = {"Code": "049/010/32", "UnitName": "Fox Lake", "Description": "Village", "County": "Lake",
       "City": "Fox Lake", "ZIP": "60020-1234", "bids_url": "https://www.foxlake.org/Bids.aspx"}

NOTICE = (
    "INVITATION TO BID. Sealed bids will be received by the Village for the 2027 Street Resurfacing "
    "Program, including milling, HMA surface course, curb replacement and pavement markings on 14 "
    "village streets. Plans and specifications are available from the Public Works Department. "
    "Bids must be received no later than 10:00 AM on Thursday, December 17, 2026 at Village Hall, "
    "and will be publicly opened and read aloud. Bid No. 2026-PW-14. The Village reserves the right "
    "to reject any and all bids."
)


def fixture(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        return fh.read()


class FakeFetcher:
    def __init__(self, pages=None, pdfs=None):
        self.pages = pages or {}
        self.pdfs = pdfs or {}
        self.requested = []

    def html(self, url):
        self.requested.append(url)
        return (self.pages[url], url) if url in self.pages else None

    def pdf_text(self, url):
        self.requested.append(url)
        return self.pdfs.get(url)


# --- dates -----------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("December 17, 2026", date(2026, 12, 17)),
    ("Sept. 3, 2026", date(2026, 9, 3)),
    ("June 10th, 2026", date(2026, 6, 10)),
    ("12/1/2026", date(2026, 12, 1)),
    ("2026-12-01", date(2026, 12, 1)),
])
def test_parse_date(raw, expected):
    assert L.parse_date(raw) == expected


def test_find_due_date_uses_due_language_and_latest_date():
    text = ("Issued November 2, 2026. Questions due November 30, 2026. "
            "Responses due no later than December 14, 2026 at 2 PM.")
    assert L.find_due_date(text, TODAY) == date(2026, 12, 14)
    assert L.find_due_date("Board meeting on December 1, 2026.", TODAY) is None


def test_fmt_date_is_day_first():
    assert L.fmt_date(date(2026, 12, 1)) == "01/12/2026"


# --- CivicPlus -------------------------------------------------------------

def test_civicplus_list_url_detection():
    assert L.civicplus_list_url("https://www.cityofplanoil.com/bids.aspx?bidID=19") == "https://www.cityofplanoil.com/Bids.aspx"
    assert L.civicplus_list_url("https://x.org/bids", '<a href="/Bids.aspx">Bids</a>') == "https://x.org/Bids.aspx"
    assert L.civicplus_list_url("https://x.org/bids", '<a href="https://other.org/Bids.aspx">Bids</a>') is None


def test_parse_civicplus_list():
    urls = L.parse_civicplus_list(fixture("civicplus_list.html"), "https://www.foxlake.org/Bids.aspx")
    assert "https://www.foxlake.org/Bids.aspx?bidID=110" in urls


def test_parse_civicplus_detail_fields_and_documents():
    url = "https://www.foxlake.org/Bids.aspx?bidID=110"
    info = L.parse_civicplus_detail(fixture("civicplus_detail_docs.html"), url)
    f = info["fields"]
    assert f["Bid Title"] == "Design-Build High School Lift Station Rehabilitation Project RFP"
    assert f["Status"] == "Open"
    assert f["Closing Date/Time"].startswith("12/18/2026")
    assert info["documents"][0]["url"] == "https://www.foxlake.org/DocumentCenter/View/7875?bidId=110"


def test_civicplus_uses_pdf_text_when_description_is_see_attached():
    list_url = "https://www.foxlake.org/Bids.aspx"
    detail = "https://www.foxlake.org/Bids.aspx?bidID=110"
    doc = "https://www.foxlake.org/DocumentCenter/View/7875?bidId=110"
    fetcher = FakeFetcher({list_url: fixture("civicplus_list.html"), detail: fixture("civicplus_detail_docs.html")},
                          {doc: "REQUEST FOR PROPOSALS for DESIGN-BUILD CONTRACT. " + NOTICE})
    notices = L.fetch_civicplus(ROW, list_url, fetcher, TODAY, 12, set())
    n = [x for x in notices if x["payload"]["detail_url"] == detail][0]
    p = n["payload"]
    assert n["reject"] is None
    assert p["description_source"] == "pdf_text"
    assert "Street Resurfacing" in p["description"]
    assert p["due_date"] == "18/12/2026"
    assert p["posted_date"] == "20/11/2026"
    assert p["primary_document_url"] == doc
    assert p["point_key"] == "il-local:049/010/32:bid-110"


def test_civicplus_official_description():
    url = "https://www.vopf.com/Bids.aspx?bidID=417"
    row = dict(ROW, Code="016/150/32", UnitName="Park Forest", bids_url="https://www.vopf.com/Bids.aspx")
    fetcher = FakeFetcher({"https://www.vopf.com/Bids.aspx": '<a href="bids.aspx?bidID=417">x</a>',
                           url: fixture("civicplus_detail_desc.html")})
    [n] = L.fetch_civicplus(row, "https://www.vopf.com/Bids.aspx", fetcher, TODAY, 12, set())
    assert n["reject"] is None
    assert n["payload"]["description_source"] == "civicplus_detail"
    assert n["payload"]["description"].startswith("INVITATION FOR BIDS")
    assert n["payload"]["due_date"] == "01/12/2026"


def test_civicplus_closed_and_known_ids_skipped():
    list_url = "https://www.foxlake.org/Bids.aspx"
    fetcher = FakeFetcher({list_url: fixture("civicplus_list.html")})
    notices = L.fetch_civicplus(ROW, list_url, fetcher, TODAY, 12, {"il-local:049/010/32:bid-110"})
    assert "https://www.foxlake.org/Bids.aspx?bidID=110" not in fetcher.requested
    assert all(n["payload"]["point_key"] != "il-local:049/010/32:bid-110" for n in notices)
    closed = L.build_notice(ROW, native_id="bid-1", title="X", text=NOTICE, description_source="civicplus_detail",
                            detail_url="u", documents=[], today=TODAY, status="Closed")
    assert closed["reject"] == "closed"


# --- PDF-first -------------------------------------------------------------

def test_notice_links_pdf_titles():
    pdfs, _ = L.notice_links(fixture("pdf_listing.html"), "https://www.tinleyparkdistrict.org/bid-notices/")
    url, anchor = pdfs[0]
    assert url.endswith("2026-Prime-Consultant-RFQ-Legal-Notice.pdf")
    assert L._anchor_title(anchor, url) == "Request For Qualifications Prime Consultant – Remediate 280"


def test_notice_links_generic_anchor_and_project_manual_excluded():
    pdfs, _ = L.notice_links(fixture("pdf_listing_generic_anchor.html"),
                             "https://jjc.edu/community/vendors/current-solicitations")
    urls = [u for u, _ in pdfs]
    assert not any("Project%20Manual" in u for u in urls)
    title = L._anchor_title(dict(pdfs)[urls[0]], urls[0])
    assert title.startswith("B2700")


def test_pdf_notices_accept_reject_and_skip():
    row = dict(ROW, bids_url="https://x.org/bids")
    links = [("https://x.org/a.pdf", "2027 Street Resurfacing ITB"), ("https://x.org/scan.pdf", "Mowing RFP"),
             ("https://x.org/minutes.pdf", "Notes"), ("https://x.org/expired.pdf", "Old bid")]
    fetcher = FakeFetcher(pdfs={
        "https://x.org/a.pdf": NOTICE,
        "https://x.org/scan.pdf": "",
        "https://x.org/minutes.pdf": "The board met and approved the budget. " * 20,
        "https://x.org/expired.pdf": NOTICE.replace("December 17, 2026", "March 3, 2025"),
    })
    notices = L.fetch_pdf_notices(row, links, row["bids_url"], fetcher, TODAY, 12, set())
    by_url = {n["payload"]["detail_url"]: n for n in notices}
    assert by_url["https://x.org/a.pdf"]["reject"] is None
    assert by_url["https://x.org/a.pdf"]["payload"]["contract_number"] == "2026-PW-14"
    assert by_url["https://x.org/scan.pdf"]["reject"] == "needs_ocr"
    assert by_url["https://x.org/expired.pdf"]["reject"] == "expired"
    assert "https://x.org/minutes.pdf" not in by_url


def test_pdf_bytes_to_text():
    fitz = pytest.importorskip("fitz")
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "INVITATION TO BID - Salt Dome Roof")
    data = doc.tobytes()
    assert "Salt Dome Roof" in L.pdf_bytes_to_text(data)


# --- HTML detail -----------------------------------------------------------

DETAIL_HTML = f"""<html><body><nav>Home Bids</nav><main><h1>2027 Street Resurfacing Program</h1>
<p>{NOTICE}</p><a href="/files/itb.pdf">Bid documents</a><a href="/files/plan-holders.pdf">Plan holders</a>
</main><footer>Village Hall</footer></body></html>"""


def test_html_detail_from_listing():
    row = dict(ROW, bids_url="https://village.org/bids")
    listing = '<main><a href="/bids/2027-street-resurfacing">2027 Street Resurfacing Bid</a><a href="/about">About</a></main>'
    fetcher = FakeFetcher({row["bids_url"]: listing, "https://village.org/bids/2027-street-resurfacing": DETAIL_HTML})
    [n] = L.fetch_source(row, fetcher, TODAY)
    p = n["payload"]
    assert n["reject"] is None
    assert p["title"] == "2027 Street Resurfacing Program"
    assert p["description_source"] == "html_detail"
    assert "Village Hall" not in p["description"].split("Bids must")[0]
    assert [d["url"] for d in p["document_urls"]] == ["https://village.org/files/itb.pdf"]
    assert p["agency"] == "Fox Lake Village"
    assert p["zip_code"] == "60020"


def test_title_only_page_is_rejected():
    html = "<main><h1>Request for Proposals: Audit Services</h1><p>Due December 10, 2026.</p></main>"
    n = L.notice_from_html(ROW, html, "https://x.org/rfp/audit", FakeFetcher(), TODAY)
    assert n["reject"] == "no_description"


def test_unreachable_page_yields_nothing():
    assert L.fetch_source(dict(ROW, bids_url="https://blocked.org/bids"), FakeFetcher(), TODAY) == []


# --- quality gate, ids, registry --------------------------------------------

def _n(reject):
    return {"payload": {"point_key": reject or "ok"}, "reject": reject}


def test_evaluate_source_holds_low_quality_source_for_review():
    r = L.evaluate_source(ROW, [_n(None), _n("no_description"), _n("needs_ocr"), _n("expired")])
    assert r["review"] is True and r["accepted"] == [] and r["current"] == 3
    ok = L.evaluate_source(ROW, [_n(None), _n("expired"), _n("no_due_date")])
    assert ok["review"] is False and len(ok["accepted"]) == 1


def test_point_ids_stable_and_scoped_by_unit():
    import sam_gov_sync

    a = {"point_key": "il-local:049/010/32:bid-110"}
    b = {"point_key": "il-local:016/150/32:bid-110"}
    assert sam_gov_sync._point_id(a) == sam_gov_sync._point_id(dict(a)) == L.point_id(a)
    assert sam_gov_sync._point_id(a) != sam_gov_sync._point_id(b)
    assert sam_gov_sync._point_id({"sam_notice_id": "abc"}) == sam_gov_sync._deterministic_uuid("abc")
    ka = sam_gov_sync._solicitation_key({"source": "Illinois Local", "source_unit_code": "1", "contract_number": "2026-01"})
    kb = sam_gov_sync._solicitation_key({"source": "Illinois Local", "source_unit_code": "2", "contract_number": "2026-01"})
    assert ka != kb


def test_registry_load_and_rotate(tmp_path):
    path = tmp_path / "reg.csv"
    path.write_text("Code,UnitName,Description,County,City,ZIP,adapter,bids_url\n"
                    "1,A,Village,,,,pdf_first,https://a.org/bids\n"
                    "2,B,City,,,,html_detail,\n"
                    "3,C,City,,,,civicplus_bids,https://a.org/bids\n"
                    "4,D,City,,,,civicplus_bids,https://d.org/Bids.aspx\n", encoding="utf-8")
    rows = L.load_registry(str(path))
    assert [r["Code"] for r in rows] == ["1", "4"]
    assert len(L.rotate(rows, 1, date(2026, 1, 1))) == 1
    assert L.load_registry(str(tmp_path / "missing.csv")) == []


def test_run_propose_local_creates_pending_batch_without_ingest(monkeypatch):
    import daily_ingest

    payload = L.build_notice(ROW, native_id="bid-110", title="Lift Station RFP", text=NOTICE,
                             description_source="civicplus_detail", detail_url="https://www.foxlake.org/Bids.aspx?bidID=110",
                             documents=[], today=TODAY)["payload"]
    review = {"code": "9", "agency": "Y Village", "bids_url": "https://y.org", "found": 2, "current": 2,
              "passed": 0, "pass_rate": 0.0, "review": True, "reasons": {"needs_ocr": 2}}
    calls = {}
    monkeypatch.setattr(daily_ingest, "fetch_new_local_payloads", lambda per_run, max_seconds: ([payload], [review], 2))
    monkeypatch.setattr(daily_ingest, "create_pending_batch",
                        lambda payloads, source, extra=None: calls.update(payloads=payloads, source=source, extra=extra) or "tok")
    monkeypatch.setattr(daily_ingest, "send_mail", lambda r, subject, body: calls.update(subject=subject, body=body))
    monkeypatch.setattr(daily_ingest, "ingest_payloads", lambda *a, **k: pytest.fail("must not ingest"), raising=False)
    assert daily_ingest.run_propose_local(["a@b.c"], "https://app", True) == 0
    assert calls["source"] == "Illinois Local"
    assert calls["payloads"][0]["point_key"] == "il-local:049/010/32:bid-110"
    assert calls["extra"]["sources_review"] == [review]
    assert "/api/ingest/confirm/tok" in calls["body"] and "Y Village" in calls["body"]


def test_contract_number_keeps_alphanumeric_suffix():
    assert L.contract_number("Bid No. 2026-123A for paving") == "2026-123A"
    assert L.contract_number("RFP No. ABC for audit") == ""


def test_bid_validity_until_is_not_the_due_date():
    text = ("Bids will be received no later than December 3, 2026 at 10 AM. "
            "Bid prices shall remain valid until March 1, 2027.")
    assert L.find_due_date(text, TODAY) == date(2026, 12, 3)


def test_redirect_to_private_host_is_blocked():
    class Resp:
        def __init__(self, status, location=None):
            self.status_code, self.headers = status, {"Location": location} if location else {}
            self.is_redirect = location is not None
        def close(self):
            pass

    class Session:
        headers = {}
        def get(self, url, **kw):
            assert kw["allow_redirects"] is False
            return Resp(302, "http://169.254.169.254/latest/meta-data/")

    f = L.Fetcher(delay=0, url_check=lambda u: "169.254" not in u)
    f.session = Session()
    assert f.get("https://village.org/bid.pdf") is None


def test_drop_unchanged_keeps_new_and_extended_notices():
    a = {"point_key": "k1", "due_date": "10/12/2026"}
    b = {"point_key": "k2", "due_date": "17/12/2026"}
    c = {"point_key": "k3", "due_date": "01/12/2026"}
    assert L.drop_unchanged([a, b, c], {"k1": "10/12/2026", "k2": "03/12/2026"}) == [b, c]


def test_accepted_until_and_placeholder_numbers():
    assert L.find_due_date("Bids will be accepted until December 9, 2026.", TODAY) == date(2026, 12, 9)
    assert L.contract_number("Project No. TBD. Bid No. 2026-07 for sidewalks") == "2026-07"


def test_redirected_detail_keeps_listed_identity():
    row = dict(ROW, bids_url="https://village.org/bids")
    listed = "https://village.org/bids/2027-street-resurfacing"
    final = "https://village.org/new/bids/2027-street-resurfacing/"

    class Redirecting(FakeFetcher):
        def html(self, url):
            got = super().html(url)
            return (got[0], final) if got and url == listed else got

    listing = f'<main><a href="{listed}">2027 Street Resurfacing Bid</a></main>'
    fetcher = Redirecting({row["bids_url"]: listing, listed: DETAIL_HTML.replace("/files/itb.pdf", "itb.pdf")})
    [n] = L.fetch_source(row, fetcher, TODAY)
    assert n["payload"]["point_key"] == f"il-local:049/010/32:{listed}"
    assert n["payload"]["document_urls"][0]["url"] == final + "itb.pdf"


def test_due_date_prefers_submission_over_completion_and_questions():
    from datetime import date
    text = ("Questions due by March 1, 2027.\nProposals are due no later than March 10, 2027 at 2:00 PM.\n"
            "All work shall be completed no later than December 31, 2027.")
    assert L.find_due_date(text, date(2027, 1, 5)) == date(2027, 3, 10)


def test_due_date_extension_wins():
    from datetime import date
    text = "Bids due February 2, 2027. Addendum 1: the bid due date is extended to February 9, 2027."
    assert L.find_due_date(text, date(2027, 1, 5)) == date(2027, 2, 9)


def test_generic_title_replaced_from_pdf_heading():
    assert L.title_from_text("REQUEST FOR BIDS\n\u200b\nfor\nApparatus Bay Painting\nBid No. 26-01") == \
        "REQUEST FOR BIDS – Apparatus Bay Painting"


def test_property_sale_is_not_procurement():
    from datetime import date
    row = {"Code": "X", "UnitName": "Village", "City": "Town", "County": "C", "ZIP": "60000"}
    text = "The Village invites offers to purchase village-owned vacant land. Bids due March 3, 2027. " + "x " * 200
    n = L.build_notice(row, native_id="u", title="Notice", text=text, description_source="pdf_text",
                       detail_url="https://a.gov/x.pdf", documents=[], today=date(2027, 1, 5))
    assert n["reject"] == "not_procurement"


def test_dedupe_across_sources_keeps_owner_copy():
    a = {"title": "Roof Repair", "due_date": "2027-03-01", "city": "Elgin",
         "primary_document_url": "https://www.elgin.gov/doc.pdf", "detail_url": "https://www.elgin.gov/doc.pdf",
         "bids_page_url": "https://county.gov/bids", "point_key": "il-local:A:1"}
    b = dict(a, primary_document_url="https://elgin.gov/doc.pdf", bids_page_url="https://elgin.gov/bids",
             point_key="il-local:B:1")
    c = dict(a, title="Snow Removal", primary_document_url="https://elgin.gov/s.pdf", detail_url="https://elgin.gov/s.pdf")
    kept = L.dedupe_across_sources([a, b, c])
    assert [p["point_key"] for p in kept] == ["il-local:B:1", "il-local:A:1"] or len(kept) == 2
    assert {p["bids_page_url"] for p in kept if p["title"] == "Roof Repair"} == {"https://elgin.gov/bids"}


def test_listing_page_is_not_a_notice():
    listing = "<html><body><h1>Bid/RFP/RFI Opportunities</h1><main>Proposals are due March 3, 2027. " + "x " * 200 + "</main></body></html>"
    single = "<html><body><h1>Roof Replacement at Station 2</h1><main>Sealed bids will be received until March 3, 2027. " + "x " * 200 + "</main></body></html>"
    assert not L.is_single_notice_page(listing)
    assert L.is_single_notice_page(single)


def test_extension_from_to_uses_new_date():
    from datetime import date
    text = "Addendum 2: the proposal due date has been extended from March 1, 2027 to March 15, 2027."
    assert L.find_due_date(text, date(2027, 1, 5)) == date(2027, 3, 15)


def test_shared_attachment_does_not_merge_distinct_bids():
    base = {"due_date": "2027-03-01", "city": "Elgin", "primary_document_url": "https://elgin.gov/insurance.pdf",
            "bids_page_url": "https://elgin.gov/bids"}
    a = dict(base, title="Roof Repair", detail_url="https://elgin.gov/bids/roof", point_key="k1")
    b = dict(base, title="Snow Removal", detail_url="https://elgin.gov/bids/snow", point_key="k2")
    assert len(L.dedupe_across_sources([a, b])) == 2


def test_extension_ignores_completion_date_in_next_sentence():
    from datetime import date
    text = "The bid due date is extended to March 8, 2027. Work completed by December 1, 2027."
    assert L.find_due_date(text, date(2027, 1, 5)) == date(2027, 3, 8)


def test_shared_cdn_does_not_merge_towns():
    a = {"title": "Snow Removal", "due_date": "2027-03-01", "detail_url": "https://cdn.example.com/a.pdf",
         "bids_page_url": "https://towna.gov/bids", "point_key": "a"}
    b = dict(a, detail_url="https://cdn.example.com/b.pdf", bids_page_url="https://townb.gov/bids", point_key="b")
    assert len(L.dedupe_across_sources([a, b])) == 2


def test_titles_from_generic_anchors():
    assert L.clean_title("Click Here for Bid Packet") == "Bid Packet"
    assert L.title_from_text("ADVERTISEMENT/NOTICE TO BIDDERS\nThe Downers Grove Park District is accepting bids for the Fishel Park Pavilion Roof. Bids due") \
        == "Fishel Park Pavilion Roof"
    assert L.title_from_text("The District is accepting sealed bids for the Fishel Park Pavilion Roof. Bids due") == "Fishel Park Pavilion Roof"
    assert L.title_from_text("REQUEST FOR BIDS\nfor\nApparatus Bay Painting\nNon-Mandatory Pre-Bid Walkthrough:") == \
        "REQUEST FOR BIDS – Apparatus Bay Painting"


def test_bid_tabulation_title_rejected():
    from datetime import date
    row = {"Code": "X", "UnitName": "V", "City": "T", "County": "C", "ZIP": "1"}
    n = L.build_notice(row, native_id="u", title="Sewer Cleaning Bid Tabuation", text="Bids due March 3, 2027. " + "x " * 200,
                       description_source="pdf_text", detail_url="https://a.gov/x.pdf", documents=[], today=date(2027, 1, 5))
    assert n["reject"] == "not_procurement"


def test_extension_with_pm_and_wrapped_line():
    from datetime import date
    text = "The bid due date is extended from March 1, 2027 at 2:00 p.m. to Monday, March 8, 2027."
    assert L.find_due_date(text, date(2027, 1, 5)) == date(2027, 3, 8)
    text2 = "Proposal due date extended from March 1, 2027\nto March 8, 2027 at 2:00 p.m."
    assert L.find_due_date(text2, date(2027, 1, 5)) == date(2027, 3, 8)


def test_standalone_page_titled_bids():
    page = "<html><body><h1>Salt Dome Construction Bids</h1><main>Sealed bids will be received until March 3, 2027. " + "x " * 200 + "</main></body></html>"
    assert L.is_single_notice_page(page)
    assert not L.is_single_notice_page(page.replace("Salt Dome Construction Bids", "Public Bids"))


def test_minutes_service_bid_kept():
    from datetime import date
    row = {"Code": "X", "UnitName": "V", "City": "T", "County": "C", "ZIP": "1"}
    kw = dict(native_id="u", text="Bids due March 3, 2027. " + "x " * 200, description_source="pdf_text",
              detail_url="https://a.gov/x.pdf", documents=[], today=date(2027, 1, 5))
    assert L.build_notice(row, title="Meeting Minutes Transcription Services", **kw)["reject"] is None
    assert L.build_notice(row, title="Pre-Bid Meeting Minutes", **kw)["reject"] == "not_procurement"


def test_sentence_after_heading_is_not_title():
    assert L.title_from_text("ADVERTISEMENT/NOTICE TO BIDDERS\nThe Downers Grove Park District is accepting bids for the Fishel Park Pavilion Roof. Bids due") \
        == "Fishel Park Pavilion Roof"


def test_extension_ignores_next_event_date():
    from datetime import date
    text = "Bid due date extended to March 8, 2027 at 2:00 p.m.\nBoard award meeting April 20, 2027."
    assert L.find_due_date(text, date(2027, 1, 5)) == date(2027, 3, 8)


def test_invitation_for_public_bids_is_standalone():
    page = "<html><body><h1>Invitation for Public Bids: Roof Replacement</h1><main>Sealed bids will be received until March 3, 2027. " + "x " * 200 + "</main></body></html>"
    assert L.is_single_notice_page(page)


def test_numbered_prebid_minutes_rejected():
    from datetime import date
    row = {"Code": "X", "UnitName": "V", "City": "T", "County": "C", "ZIP": "1"}
    kw = dict(native_id="u", text="Proposals due March 3, 2027. " + "x " * 200, description_source="html_detail",
              detail_url="https://a.gov/x", documents=[], today=date(2027, 1, 5))
    assert L.build_notice(row, title="Pre-Bid Meeting Minutes – RFP 27-01", **kw)["reject"] == "not_procurement"
    assert L.build_notice(row, title="Meeting Minutes Transcription Services", **kw)["reject"] is None


def test_heading_subject_skips_boilerplate_and_address():
    t = "ADVERTISEMENT/NOTICE TO BIDDERS\n\nThe Park District is accepting bids for the following identified project:\n\n2027 Camp Bus Transportation Services\n2455 Warrenville Road\n"
    assert L.title_from_text(t) == "ADVERTISEMENT/NOTICE TO BIDDERS – 2027 Camp Bus Transportation Services"
    t2 = "ADVERTISEMENT FOR BID\n\nProject Name: Veterans Park Court Reconstruction\n\nPublic notice is hereby given by the Board\n"
    assert L.title_from_text(t2) == "ADVERTISEMENT FOR BID – Veterans Park Court Reconstruction"


def test_press_release_title_rejected():
    from datetime import date
    row = {"Code": "X", "UnitName": "V", "City": "T", "County": "C", "ZIP": "1"}
    kw = dict(native_id="u", text="Proposals due March 3, 2027. " + "x " * 200, description_source="html_detail",
              detail_url="https://a.gov/x", documents=[], today=date(2027, 1, 5))
    assert L.build_notice(row, title="Partners Release RFP for Flyer Services", **kw)["reject"] == "not_procurement"


def test_release_valve_bid_kept():
    from datetime import date
    row = {"Code": "X", "UnitName": "V", "City": "T", "County": "C", "ZIP": "1"}
    kw = dict(native_id="u", text="Bids due March 3, 2027. " + "x " * 200, description_source="html_detail",
              detail_url="https://a.gov/x", documents=[], today=date(2027, 1, 5))
    assert L.build_notice(row, title="Air Release Valve Replacement", **kw)["reject"] is None
    assert L.build_notice(row, title="Air Release Valve Replacement Bid", **kw)["reject"] is None


def test_project_name_starting_with_the():
    t = "INVITATION TO BID\nThe Oaks Park Playground Replacement\nThe Village will receive sealed bids\n"
    assert L.title_from_text(t) == "INVITATION TO BID – The Oaks Park Playground Replacement"


def test_same_unit_same_title_kept():
    a = dict(point_key="il-local:X:1", title="Bid Notice", due_date="2027-03-03",
             detail_url="https://a.gov/1.pdf", bids_page_url="https://a.gov/bids")
    b = dict(a, point_key="il-local:X:2", detail_url="https://a.gov/2.pdf")
    c = dict(a, point_key="il-local:Y:9", detail_url="https://a.gov/9.pdf")
    assert len(L.dedupe_across_sources([a, b])) == 2
    assert len(L.dedupe_across_sources([a, c])) == 1


def test_announces_new_rfp_rejected():
    from datetime import date
    row = {"Code": "X", "UnitName": "V", "City": "T", "County": "C", "ZIP": "1"}
    kw = dict(native_id="u", text="Proposals due March 3, 2027. " + "x " * 200, description_source="html_detail",
              detail_url="https://a.gov/x", documents=[], today=date(2027, 1, 5))
    assert L.build_notice(row, title="Park District Announces New RFP for Mowing", **kw)["reject"] == "not_procurement"


def test_ocr_text_readability_gate():
    prose = ("The Board of Education will receive sealed bids for running track resurfacing "
             "until two o'clock on the due date at the district office. ") * 4
    assert L.ocr_text_is_readable(prose)
    assert not L.ocr_text_is_readable("oD v5 © +7 Ow : ta = £5 eee = wy UV s WY © G E 8g " * 5)
    assert not L.ocr_text_is_readable("Short text only")


def test_scanned_pdf_uses_ocr_and_marks_source(monkeypatch):
    import fitz
    doc = fitz.open()
    doc.new_page()
    data = doc.tobytes()
    text = ("Village of Example invitation to bid for snow removal services. Sealed bids "
            "will be received until the stated deadline at the village hall office. ") * 4
    monkeypatch.setattr(L, "_ocr_pages", lambda d: text)
    out = L.pdf_bytes_to_text(data)
    assert isinstance(out, L.OcrText) and L._pdf_source(out) == "pdf_ocr"
    monkeypatch.setenv("IL_LOCAL_OCR", "false")
    assert not isinstance(L.pdf_bytes_to_text(data), L.OcrText)


def test_notice_links_keeps_content_inside_page_wide_form():
    links = "".join(f'<a href="/p{i}.html">Page {i}</a>' for i in range(5))
    html = (
        '<html><body><form id="Form">' + links
        + '<a href="/Portals/0/2027-Waste-Recycling-Bid.pdf">2027 Waste &amp; Recycling Bid Notice</a>'
        '</form><form><a href="/search.pdf">Search tips</a></form></body></html>'
    )
    pdfs, _ = L.notice_links(html, "https://www.example.org/bids")
    urls = [u for u, _ in pdfs]
    assert "https://www.example.org/Portals/0/2027-Waste-Recycling-Bid.pdf" in urls
    assert "https://www.example.org/search.pdf" not in urls


def test_generic_detail_heading_is_skipped_for_title():
    assert L.GENERIC_TITLE_RX.match("Bid Details")
    assert not L.GENERIC_TITLE_RX.match("Contract No. 11.02.2026 - Request for Quote for Mitigation Bank Credits")


class _NoFetch:
    def pdf_text(self, url):
        return None


def test_generic_first_heading_uses_procurement_heading_only():
    body = "<p>" + "Quotes are due January 15, 2027 at 2:00 PM. Scope of work: mitigation bank credits. " * 6 + "</p>"
    row = {"Code": "049/000/00", "UnitName": "Lake", "Description": "County", "City": "Waukegan"}
    html = f"<html><body><h1>Bid Details</h1><h1>Contract No. 11 - Request for Quote for Mitigation Credits</h1>{body}</body></html>"
    n = L.notice_from_html(row, html, "https://x.org/bid/1", _NoFetch(), date(2026, 12, 2))
    assert n["payload"]["title"].startswith("Contract No. 11")
    html = f"<html><body><h1>Request for Quotes</h1><h1>News Release Archive</h1>{body}</body></html>"
    n = L.notice_from_html(row, html, "https://x.org/bid/2", _NoFetch(), date(2026, 12, 2))
    assert n is not None and n["payload"]["title"] != "News Release Archive"


def test_partial_pdf_text_reads_first_pages_of_cut_off_download():
    import fitz
    from il_local_sync import partial_pdf_text, pdf_bytes_to_text

    doc = fitz.open()
    for i in range(15):
        page = doc.new_page()
        for j in range(20):
            page.insert_text((50, 60 + j * 20), f"Page {i + 1} of the solicitation describes the work to be performed here.",
                             fontsize=10)
    full = doc.tobytes(deflate=True)
    cut = full[: int(len(full) * 0.6)]
    try:
        assert pdf_bytes_to_text(cut) == ""
    except Exception:
        pass
    text = partial_pdf_text(cut, max_pages=10)
    assert "Page 1 of the solicitation describes the work" in text
    assert "Page 10 of" in text and "Page 11 of" not in text
    assert partial_pdf_text(b"%PDF-1.6 garbage") == ""


def test_content_text_keeps_nested_parentheses_and_tj_word_spaces():
    from il_local_sync import _content_text

    stream = (b"BT /F1 10 Tf 50 700 Td (Bidders must submit (a) a bond and (b) insurance.) Tj "
              b"0 -12 Td [(Bid)-30(s are)-300(due) -250 (Friday)] TJ ET")
    assert _content_text(stream) == "Bidders must submit (a) a bond and (b) insurance.\nBids are due Friday"


def test_content_text_survives_comments_inline_images_and_nul_separators():
    from il_local_sync import _content_text

    stream = (b"BT (Bids due) Tj\x00ET % a < comment\nBI /W 1 /H 1 ID \x01<(\xff EI "
              b"BT (Scope of work) Tj ET")
    assert _content_text(stream) == "Bids due\nScope of work"


def test_pdf_row_context_extracts_title_due_date_and_skips_closed():
    from datetime import date
    html = """
    <html><body>
      <p><strong>Revised Industrial Shear for Welding (RFP)</strong><br/>Jan. 13, 2027<br/>
        <a href="/pdfs/shear.pdf">View Documents</a></p>
      <p><strong>Campus-Wide Window Replacement (Bid)</strong><br/>Jan. 21, 2027<br/>
        <a href="/pdfs/window.pdf">View Documents</a></p>
      <p><strong>Old Scoreboard (RFP)</strong><br/>No Award — Nov. 17, 2026<br/>
        <a href="/pdfs/scoreboard.pdf">View Documents</a></p>
      <p><a href="/pdfs/Roofing-Bid-Opening-Sheets.pdf">View Documents</a></p>
    </body></html>
    """
    pdfs, _, row_titles, due_dates = L.notice_links_with_context(html, "https://kish.edu/business-services/")
    urls = [u for u, _ in pdfs]
    assert urls == ["https://kish.edu/pdfs/shear.pdf", "https://kish.edu/pdfs/window.pdf"]
    assert row_titles["https://kish.edu/pdfs/shear.pdf"] == "Revised Industrial Shear for Welding (RFP)"
    assert due_dates["https://kish.edu/pdfs/window.pdf"] == date(2027, 1, 21)

    multi_html = """
    <html><body>
      <p><strong>Roof Replacement (RFP)</strong> Posted Jan. 5, 2027. Pre-bid walk Jan. 10, 2027. Bids due Jan. 25, 2027 (Addendum Jan. 28, 2027)
        <a href="/pdfs/roof.pdf">View Documents</a></p>
    </body></html>
    """
    _, _, _, multi_dates = L.notice_links_with_context(multi_html, "https://kish.edu/business-services/")
    assert multi_dates["https://kish.edu/pdfs/roof.pdf"] == date(2027, 1, 25)

    mixed_html = """
    <html><body>
      <p><strong>Old Archive Bid</strong> Nov. 10, 2025 <a href="/pdfs/old.pdf">View Documents</a></p>
      <p><a href="/pdfs/undated-rfp.pdf">RFP Undated Open</a></p>
      <p><strong>Current Open Bid</strong> Jan. 25, 2027 <a href="/pdfs/open.pdf">View Documents</a></p>
    </body></html>
    """
    mixed_pdfs, _, _, _ = L.notice_links_with_context(
        mixed_html, "https://kish.edu/business-services/", today=date(2026, 12, 17)
    )
    assert [u for u, _ in mixed_pdfs] == [
        "https://kish.edu/pdfs/open.pdf",
        "https://kish.edu/pdfs/undated-rfp.pdf",
        "https://kish.edu/pdfs/old.pdf",
    ]


def test_fetch_pdf_notices_uses_row_due_date_when_pdf_date_missing_or_extended():
    from datetime import date

    class _FakeFetcher:
        def __init__(self, texts):
            self._texts = texts
        def pdf_text(self, url):
            return self._texts[url]

    row = {"Code": "019/019/53", "UnitName": "Kishwaukee College", "Description": "Community College",
           "County": "Dekalb", "City": "Malta", "ZIP": "60150", "bids_url": "https://kish.edu/bids/"}
    today = date(2026, 12, 17)
    u1 = "https://kish.edu/pdfs/window.pdf"
    u2 = "https://kish.edu/pdfs/landscape.pdf"
    u3 = "https://kish.edu/pdfs/extended.pdf"
    fetcher = _FakeFetcher({
        u1: "ADVERTISEMENT FOR BIDS. Sealed bids will be received until November 24, 2026. " + "scope " * 80,
        u2: "INVITATION FOR BID. Opening Date: Thursday, January28th at 10:00a.m. " + "scope " * 80,
        u3: "ADVERTISEMENT FOR BIDS. Sealed bids will be received until January 10, 2027. " + "scope " * 80,
    })
    notices = L.fetch_pdf_notices(
        row,
        [
            (u1, "Campus-Wide Window Replacement (Bid)"),
            (u2, "3-Year Landscaping Maintenance Contract"),
            (u3, "HVAC Chiller Replacement (Bid)"),
        ],
        row["bids_url"], fetcher, today, limit=5, skip_ids=set(),
        pdf_due_dates={u1: date(2027, 1, 21), u2: date(2027, 1, 28), u3: date(2027, 1, 25)},
    )
    assert [n["reject"] for n in notices] == [None, None, None]
    assert [n["payload"]["due_date"] for n in notices] == ["21/01/2027", "28/01/2027", "10/01/2027"]
    assert notices[0]["payload"]["title"] == "Campus-Wide Window Replacement (Bid)"


def _make_docx(paragraphs):
    import io, zipfile
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    xml = f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", xml)
    return buf.getvalue()


def test_docx_bytes_to_text_extracts_paragraphs_and_marks_source():
    data = _make_docx(["Legal Notice", "Sealed bids will be received until January 8, 2027."])
    out = L.docx_bytes_to_text(data)
    assert isinstance(out, L.DocxText)
    assert L._pdf_source(out) == "docx_text"
    assert "Legal Notice" in out and "January 8, 2027" in out
    assert L.docx_bytes_to_text(b"not a zip") is None


def test_notice_links_supports_docx_and_excludes_bids_results():
    html = (
        '<html><body>'
        '<a href="https://cdn.example.org/files/notice1.docx">View notice , Vehicle Replacement (PDF, opens in new tab)</a>'
        '<a href="https://example.org/results.pdf">Bids results , Fitness First Equipment</a>'
        '</body></html>'
    )
    docs, _ = L.notice_links(html, "https://www.skokieparks.org/bidding-and-projects")
    assert [u for u, _ in docs] == ["https://cdn.example.org/files/notice1.docx"]
    assert L.clean_title(docs[0][1]) == "Vehicle Replacement"


def test_find_due_date_weekday_verified_yearless_fallback():
    today = date(2026, 12, 26)
    good = "Bids will be received until exactly 11:00 A.M. Friday, January 8th at the Park Services Facility."
    abbrev_month = "Bids will be received until 11:00 A.M. Friday, Jan. 8th at the Park Services Facility."
    next_line = "Submission Deadline:\nFriday, January 8th at 11:00 A.M."
    wrong_wd = "Bids will be received until exactly 11:00 A.M. Wednesday, January 8th at the Park Services Facility."
    next_sentence_visit = "Bids will be received at the Park Services Facility. A mandatory site visit will be held Friday, January 8th."
    extended = "Bid opening extended from Friday, January 8th to Friday, January 15th at 11:00 A.M."
    earlier = "Bid opening rescheduled from Friday, January 15th to Friday, January 8th at 11:00 A.M."
    assert L.find_due_date(good, today) == date(2027, 1, 8)
    assert L.find_due_date(abbrev_month, today) == date(2027, 1, 8)
    assert L.find_due_date(next_line, today) == date(2027, 1, 8)
    assert L.find_due_date(wrong_wd, today) is None
    assert L.find_due_date(next_sentence_visit, today) is None
    assert L.find_due_date(extended, today) == date(2027, 1, 15)
    assert L.find_due_date(earlier, today) == date(2027, 1, 8)
    assert L.find_due_date(good, today, allow_yearless=False) is None


def test_docx_rejects_dtd_entity_declaration():
    import io, zipfile
    xml = '<?xml version="1.0" encoding="utf-16"?><!DOCTYPE foo [<!ENTITY x "y">]><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>&x;</w:t></w:r></w:p></w:body></w:document>'
    for enc in ("utf-8", "utf-16"):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("word/document.xml", xml.replace("utf-16", enc).encode(enc))
        assert L.docx_bytes_to_text(buf.getvalue()) is None


def test_fetch_pdf_notices_accepts_docx_notice():
    class _FakeFetcher:
        def __init__(self, texts):
            self._texts = texts
        def pdf_text(self, url):
            return self._texts[url]

    row = {"Code": "016/114/08", "UnitName": "Skokie", "Description": "Park District",
           "County": "Cook", "City": "Skokie", "ZIP": "60077",
           "bids_url": "https://www.skokieparks.org/bidding-and-projects"}
    url = "https://cdn.sanity.io/files/rd2jp19s/production/abc.docx"
    text = L.DocxText(
        "Legal Notice\nThe Skokie Park District will receive sealed bids for the 2027 Vehicle Replacements. "
        "Bids will be received until exactly 11:00 A.M. Friday, January 8th at the Park Services Facility. "
        + "Scope of work includes providing two municipal utility vehicles. " * 6
    )
    notices = L.fetch_pdf_notices(
        row, [(url, "View notice , Vehicle Replacement (PDF, opens in new tab)")],
        row["bids_url"], _FakeFetcher({url: text}), date(2026, 12, 26), limit=5, skip_ids=set(),
    )
    assert len(notices) == 1 and notices[0]["reject"] is None
    p = notices[0]["payload"]
    assert p["title"] == "Vehicle Replacement"
    assert p["due_date"] == "08/01/2027"
    assert p["description_source"] == "docx_text"
    assert p["document_urls"][0]["kind"] == "docx"


def test_notice_links_allows_audit_host_and_auditing_rfp_but_excludes_audit_reports():
    html = (
        '<html><body>'
        '<a href="2027-RFP-Files/26-RFP-27-01-DHS-Full-Text.pdf">RFP 27-01 DHS</a>'
        '<a href="https://chiexec.com/wp-content/uploads/2026/11/CEA-RFP-For-Auditing-Services-FY27-FY29.pdf">RFP for Auditing Services FY27-FY29</a>'
        '<a href="https://example.org/rfps/FY2025-Annual-Audit.pdf">FY2025 Annual Financial Audit</a>'
        '<a href="https://example.org/RFP-Auditing-Services-Addendum-1.pdf">RFP Auditing Services Addendum 1</a>'
        '</body></html>'
    )
    pdfs, _ = L.notice_links(html, "https://www.auditor.illinois.gov/Procurement-Bulletin/RFPs/Opps-Full-Text.asp")
    urls = [u for u, _ in pdfs]
    assert "https://www.auditor.illinois.gov/Procurement-Bulletin/RFPs/2027-RFP-Files/26-RFP-27-01-DHS-Full-Text.pdf" in urls
    assert "https://chiexec.com/wp-content/uploads/2026/11/CEA-RFP-For-Auditing-Services-FY27-FY29.pdf" in urls
    assert "https://example.org/rfps/FY2025-Annual-Audit.pdf" not in urls
    assert "https://example.org/RFP-Auditing-Services-Addendum-1.pdf" not in urls


def test_notice_links_matches_opportunities_and_procurement_detail_and_keeps_main_in_header():
    pbc_html = (
        '<html><body><header><main><article>'
        '<a href="/opportunities/costestimating_ps3107/">Request for Proposals (RFP) - Construction Cost Estimating</a>'
        '<a href="/opportunities/careers/">Employment Opportunities</a>'
        '</article></main></header></body></html>'
    )
    _, pbc_details = L.notice_links(pbc_html, "https://pbcchicago.com/current-opportunities-1-0/")
    assert [u for u, _ in pbc_details] == ["https://pbcchicago.com/opportunities/costestimating_ps3107/"]

    courts_html = (
        '<html><body>'
        '<a href="/17617/Probation-Services-Division-Request-for-Proposals/procurement-detail/">Learn More</a>'
        '</body></html>'
    )
    _, courts_details = L.notice_links(courts_html, "https://www.illinoiscourts.gov/about-the-courts/procurement/")
    assert [u for u, _ in courts_details] == [
        "https://www.illinoiscourts.gov/17617/Probation-Services-Division-Request-for-Proposals/procurement-detail/"
    ]

    sidebar_html = (
        '<html><body>'
        '<aside><article>Sidebar news item without deadline</article></aside>'
        '<article>Sealed bids are due January 15, 2027.</article>'
        '</body></html>'
    )
    assert "January 15, 2027" in L.main_text(L.page_soup(sidebar_html))


def test_notice_from_html_keeps_auditing_rfp_pdf_on_detail_page():
    class _FakeFetcher:
        def pdf_text(self, url):
            return (
                "Request for Proposals for Auditing Services. Proposals are due January 20, 2027 at 2:00 PM. "
                + "Scope covers annual financial statement auditing services for fiscal years 2027-2029. " * 5
            )

    html = (
        '<html><body><main><h1>RFP for Auditing Services</h1>'
        '<p>Sealed proposals requested.</p>'
        '<a href="/files/RFP-Auditing-Services-FY27.pdf">RFP for Auditing Services</a>'
        '</main></body></html>'
    )
    row = {"Code": "CHI-PBC", "UnitName": "PBC", "Description": "Commission",
           "County": "Cook", "City": "Chicago", "ZIP": "60602",
           "bids_url": "https://pbcchicago.com/current-opportunities-1-0/"}
    notice = L.notice_from_html(
        row, html, "https://pbcchicago.com/opportunities/rfp-auditing/", _FakeFetcher(), date(2026, 12, 27)
    )
    assert notice is not None and notice["reject"] is None
    assert notice["payload"]["due_date"] == "20/01/2027"
    assert notice["payload"]["primary_document_url"] == "https://pbcchicago.com/files/RFP-Auditing-Services-FY27.pdf"

    rel_html = (
        '<html><body><main><h1>RFP for Auditing Services</h1>'
        '<p>Sealed proposals requested.</p>'
        '<a href="specs.pdf">Download PDF</a>'
        '</main></body></html>'
    )
    rel_notice = L.notice_from_html(
        row, rel_html, "https://pbcchicago.com/opportunities/audit-services/", _FakeFetcher(), date(2026, 12, 27)
    )
    assert rel_notice is not None and rel_notice["reject"] is None
    assert rel_notice["payload"]["primary_document_url"] == "https://pbcchicago.com/opportunities/audit-services/specs.pdf"

