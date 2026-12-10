from datetime import date

import il_dedicated_adapters as D
import il_local_sync as L

TODAY = date(2026, 12, 10)
LONG_BODY = (
    "Invitation to Bid for municipal infrastructure improvements, electrical upgrades, "
    "and site restoration. Sealed bids are due January 15, 2027 at 2:00 PM CST. "
) * 5


class _Resp:
    def __init__(self, *, text="", data=None):
        self.text = text
        self._data = data

    def json(self):
        return self._data


class FakeFetcher:
    def __init__(self, *, html_map=None, json_map=None, post_map=None, pdf_map=None):
        self.html_map = html_map or {}
        self.json_map = json_map or {}
        self.post_map = post_map or {}
        self.pdf_map = pdf_map or {}

    def html(self, url):
        body = self.html_map.get(url)
        return (body, url) if body is not None else None

    def json(self, url):
        return self.json_map.get(url)

    def post(self, url, data=None, json=None):
        val = self.post_map.get(url)
        if callable(val):
            return val(data=data, json=json)
        return val

    def pdf_text(self, url):
        return self.pdf_map.get(url)


def test_url_matchers():
    assert D.opengov_slug("https://procurement.opengov.com/portal/naperville") == "naperville"
    assert D.opengov_slug("https://procurement.opengov.com/portal/embed/villageofschaumburg/project-list?status=open") == "villageofschaumburg"
    assert D.is_opengov("https://procurement.opengov.com/portal/aurorail")
    assert not D.is_opengov("https://www.naperville.il.us/295/Purchasing-Bids")
    assert D.is_will_county("https://willcounty.gov/County-Offices/Administration/Purchasing/Current-Bids")
    assert D.is_mwrd("https://apps.mwrd.org/ContractAnnouncements/")
    assert D.is_mwrd("https://mwrd.org/doing-business/procurement-and-materials-management")
    assert D.is_cdb("https://cdb.illinois.gov/procurement/solicitations.html")
    assert D.is_idot_wctb("https://webapps1.dot.illinois.gov/WCTB/ConstructionSupportProcurementRequest/BulletinItems")
    assert D.is_tollway("https://www.illinoistollwaybidding.com/projects/public")
    assert D.is_pheb("https://www.procure.stateuniv.state.il.us/npo.cfm")


def test_fetch_opengov_filters_open_and_extracts_sections():
    row = {"Code": "022/080/30", "UnitName": "Naperville", "Description": "City",
           "County": "DuPage", "City": "Naperville", "ZIP": "60540",
           "bids_url": "https://procurement.opengov.com/portal/naperville"}
    fetcher = FakeFetcher(
        post_map={
            f"{D.OPENGOV_API_BASE}/project/list": _Resp(data={
                "count": 2,
                "projects": [
                    {"id": 101, "title": "Well #26 Improvements", "status": "open",
                     "proposalDeadline": "2027-01-15T19:00:00.000Z", "releaseProjectDate": "2026-12-09T06:00:00.000Z"},
                    {"id": 102, "title": "Closed Bid", "status": "closed",
                     "proposalDeadline": "2026-11-01T19:00:00.000Z"},
                ],
            }),
        },
        json_map={
            f"{D.OPENGOV_API_BASE}/project/101": {
                "id": 101, "title": "Well #26 Improvements", "financialId": "26-279",
                "departmentName": "Water Utilities", "type": "purchase",
                "proposalDeadline": "2027-01-15T19:00:00.000Z",
                "releaseProjectDate": "2026-12-09T06:00:00.000Z",
                "summary": f"<p>{LONG_BODY}</p>",
                "documentAttachment": {"url": "https://example.s3.amazonaws.com/snapshot.pdf"},
            },
        },
    )
    notices = L.fetch_source(row, fetcher, TODAY)
    assert len(notices) == 1
    assert notices[0]["reject"] is None
    p = notices[0]["payload"]
    assert p["title"] == "Well #26 Improvements"
    assert p["due_date"] == "15/01/2027"
    assert p["posted_date"] == "09/12/2026"
    assert p["detail_url"] == "https://procurement.opengov.com/portal/naperville/projects/101"


def test_fetch_opengov_paginates_past_closed_first_page():
    row = {"Code": "016/440/32", "UnitName": "Schaumburg", "Description": "Village",
           "County": "Cook", "City": "Schaumburg", "ZIP": "60193",
           "bids_url": "https://procurement.opengov.com/portal/villageofschaumburg"}
    page1 = [{"id": i, "title": f"Closed {i}", "status": "closed", "proposalDeadline": "2026-10-01T19:00:00.000Z"} for i in range(1, 51)]
    page2 = [{"id": 501, "title": "Page 2 Open Bid", "status": "open", "proposalDeadline": "2027-01-20T19:00:00.000Z"}]

    def _post(data=None, json=None):
        offset = (json or {}).get("offset", 0)
        return _Resp(data={"count": 51, "projects": page1 if offset == 0 else page2})

    fetcher = FakeFetcher(
        post_map={f"{D.OPENGOV_API_BASE}/project/list": _post},
        json_map={
            f"{D.OPENGOV_API_BASE}/project/501": {
                "id": 501, "title": "Page 2 Open Bid", "proposalDeadline": "2027-01-20T19:00:00.000Z",
                "summary": f"<p>{LONG_BODY}</p>",
            },
        },
    )
    notices = L.fetch_source(row, fetcher, TODAY)
    assert len(notices) == 1
    assert notices[0]["reject"] is None
    assert notices[0]["payload"]["title"] == "Page 2 Open Bid"


def test_fetch_will_county_skips_addenda_and_attachments():
    url = "https://willcounty.gov/County-Offices/Administration/Purchasing/Current-Bids"
    row = {"Code": "099/000/00", "UnitName": "Will", "Description": "County",
           "County": "Will", "City": "Joliet", "ZIP": "60432", "bids_url": url}
    html = """
    <html><body>
      <a href="/County-Offices/Administration/Purchasing/Current-Bids/FileId/10">2026-85 BAS System Replacement ITB.pdf</a>
      <a href="/County-Offices/Administration/Purchasing/Current-Bids/FileId/11">2026-85 BAS System Replacement Addendum #1.pdf</a>
      <a href="/County-Offices/Administration/Purchasing/Current-Bids/FileId/12">2026-85 Attachment 1 - Controls.pdf</a>
      <a href="/County-Offices/Administration/Purchasing/Current-Bids/FileId/14">2026-85 Pre-Bid Meeting Minutes.pdf</a>
      <a href="/County-Offices/Administration/Purchasing/Current-Bids/FileId/15">2026-85 Supplemental Bid Package Notes.pdf</a>
      <a href="/County-Offices/Administration/Purchasing/Current-Bids/FileId/16">2026-90 Asbestos Abatement Services ITB.pdf</a>
      <a href="/County-Offices/Administration/Purchasing/Current-Bids/FileId/17">2026-90 Asbestos Survey Report.pdf</a>
      <a href="/County-Offices/Administration/Purchasing/Current-Bids/FileId/13">2027-22 Pricing Sheet.xlsx</a>
    </body></html>
    """
    pdf_url = "https://willcounty.gov/County-Offices/Administration/Purchasing/Current-Bids/FileId/10"
    asbestos_url = "https://willcounty.gov/County-Offices/Administration/Purchasing/Current-Bids/FileId/16"
    fetcher = FakeFetcher(html_map={url: html}, pdf_map={pdf_url: LONG_BODY, asbestos_url: LONG_BODY})
    notices = L.fetch_source(row, fetcher, TODAY)
    assert len(notices) == 2
    assert all(n["reject"] is None for n in notices)
    assert {n["payload"]["detail_url"] for n in notices} == {pdf_url, asbestos_url}
    assert notices[0]["payload"]["description_source"] == "pdf_text"


def test_fetch_will_county_unreadable_pdf_counts_against_pass_rate():
    url = "https://willcounty.gov/County-Offices/Administration/Purchasing/Current-Bids"
    row = {"Code": "099/000/00", "UnitName": "Will", "Description": "County",
           "County": "Will", "City": "Joliet", "ZIP": "60432", "bids_url": url}
    html = """
    <html><body>
      <a href="/County-Offices/Administration/Purchasing/Current-Bids/FileId/10">2026-85 BAS System Replacement ITB.pdf</a>
      <a href="/County-Offices/Administration/Purchasing/Current-Bids/FileId/11">2026-86 Scanned Bid ITB.pdf</a>
    </body></html>
    """
    u1 = "https://willcounty.gov/County-Offices/Administration/Purchasing/Current-Bids/FileId/10"
    u2 = "https://willcounty.gov/County-Offices/Administration/Purchasing/Current-Bids/FileId/11"
    fetcher = FakeFetcher(html_map={url: html}, pdf_map={u1: LONG_BODY, u2: ""})
    notices = L.fetch_source(row, fetcher, TODAY)
    assert len(notices) == 2
    assert notices[1]["reject"] == "needs_ocr"
    report = L.evaluate_source(row, notices)
    assert report["review"] is True
    assert report["pass_rate"] == 0.5


def test_fetch_mwrd_uses_itb_pdf_and_detail_metadata():
    row = {"Code": "016/001/40", "UnitName": "MWRD", "Description": "Water Reclamation District",
           "County": "Cook", "City": "Chicago", "ZIP": "60611", "bids_url": D.MWRD_LIST_URL}
    list_html = """
    <html><body><table>
      <tr><th>Contract</th><th>Desc</th><th>Adv</th><th>Due</th><th>Docs</th></tr>
      <tr>
        <td>27-691-11</td>
        <td>TRUCK HAULING OF PROCESSED SOLIDS</td>
        <td>11/25/2026 12:00:00 AM</td>
        <td>1/5/2027 11:00:00 AM</td>
        <td>
          <a href="BidDetails.aspx?contractID=2919">General Information</a>
          <a href="Bid_Documents/27-691-11%20ITB.pdf">Invitation to Bid *</a>
        </td>
      </tr>
    </table></body></html>
    """
    detail_url = "https://apps.mwrd.org/ContractAnnouncements/BidDetails.aspx?contractID=2919"
    pdf_url = "https://apps.mwrd.org/ContractAnnouncements/Bid_Documents/27-691-11%20ITB.pdf"
    fetcher = FakeFetcher(
        html_map={D.MWRD_LIST_URL: list_html, detail_url: "<html><body>Estimated Cost: $500,000</body></html>"},
        pdf_map={pdf_url: LONG_BODY},
    )
    notices = L.fetch_source(row, fetcher, TODAY)
    assert len(notices) == 1
    assert notices[0]["reject"] is None
    p = notices[0]["payload"]
    assert p["due_date"] == "05/01/2027"
    assert p["posted_date"] == "25/11/2026"
    assert p["description_source"] == "pdf_text"
    assert p["primary_document_url"] == pdf_url


def test_fetch_cdb_reads_aem_json_and_pdf():
    row = {"Code": "STATE-CDB", "UnitName": "Illinois Capital Development Board", "Description": "State Agency",
           "County": "Sangamon", "City": "Springfield", "ZIP": "62706",
           "bids_url": "https://cdb.illinois.gov/procurement/solicitations.html"}
    pdf_url = "https://cdb.illinois.gov/content/dam/soi/en/web/cdb/810-006-007.pdf"
    fetcher = FakeFetcher(
        json_map={
            D.CDB_MODEL_URL: {
                "listItems": [
                    {
                        "project": "810-006-007",
                        "bidDate": "Tuesday, December 15, 2026 11:00 AM",
                        "bidDateOnlyDate": "Tuesday, December 15, 2026",
                        "desc": "Replace Flooring and HVAC Units",
                        "city": "Galva",
                        "county": "Henry",
                        "trade": "General",
                        "estimate": "Less than $2,000,000",
                        "meta": {"detailsLink": "/content/dam/soi/en/web/cdb/810-006-007.pdf"},
                    },
                    {
                        "project": "810-006-007",
                        "bidDate": "Tuesday, December 22, 2026 11:00 AM",
                        "bidDateOnlyDate": "Tuesday, December 22, 2026",
                        "desc": "Replace Flooring and HVAC Units",
                        "city": "Galva",
                        "county": "Henry",
                        "trade": "Electrical",
                        "estimate": "Less than $500,000",
                        "meta": {"detailsLink": "/content/dam/soi/en/web/cdb/810-006-007.pdf"},
                    },
                    {
                        "project": "810-000-001",
                        "bidDateOnlyDate": "Tuesday, November 10, 2026",
                        "desc": "Expired project",
                        "trade": "General",
                    },
                ],
            },
        },
        pdf_map={pdf_url: LONG_BODY},
    )
    notices = L.fetch_source(row, fetcher, TODAY)
    assert len(notices) == 2
    assert all(n["reject"] is None for n in notices)
    deduped = L.dedupe_across_sources([n["payload"] for n in notices])
    assert len(deduped) == 2
    assert {p["due_date"] for p in deduped} == {"15/12/2026", "22/12/2026"}
    assert all(p["primary_document_url"] == pdf_url for p in deduped)


def test_fetch_idot_wctb_skips_expired_and_canceled():
    url = "https://webapps1.dot.illinois.gov/WCTB/ConstructionSupportProcurementRequest/BulletinItems"
    row = {"Code": "STATE-IDOT", "UnitName": "Illinois Department of Transportation", "Description": "State Agency",
           "County": "Sangamon", "City": "Springfield", "ZIP": "62764", "bids_url": url}
    detail_url = "https://webapps1.dot.illinois.gov/WCTB/ConstructionSupportProcurementRequest/BulletinItem/abc?page=1"
    list_html = """
    <html><body><table>
      <tr><th>Title</th><th>Type</th><th>Desc</th><th>Pub</th><th>Due</th><th>Add</th><th>Pre</th><th>Award</th></tr>
      <tr>
        <td><a href="/WCTB/ConstructionSupportProcurementRequest/BulletinItem/abc?page=1">Ready Mix Concrete 2027-09</a></td>
        <td>IFB</td><td>Short summary</td><td>12/01/2026 09:00AM</td><td>01/15/2027 01:00PM</td><td></td><td></td><td></td>
      </tr>
      <tr>
        <td><a href="/WCTB/ConstructionSupportProcurementRequest/BulletinItem/def?page=1">Old Bid Canceled</a></td>
        <td>IFB</td><td>Canceled</td><td>12/01/2026</td><td>01/15/2027</td><td></td><td></td><td></td>
      </tr>
    </table></body></html>
    """
    fetcher = FakeFetcher(html_map={url: list_html, detail_url: f"<html><body><main>{LONG_BODY}</main></body></html>"})
    notices = L.fetch_source(row, fetcher, TODAY)
    assert len(notices) == 1
    assert notices[0]["reject"] is None
    assert notices[0]["payload"]["due_date"] == "15/01/2027"


def test_fetch_tollway_parses_open_projects_and_skips_closed_and_manuals():
    url = "https://www.illinoistollwaybidding.com/projects/public"
    row = {"Code": "STATE-TOLLWAY", "UnitName": "Illinois Tollway", "Description": "State Authority",
           "County": "DuPage", "City": "Downers Grove", "ZIP": "60515", "bids_url": url}
    detail_url = "https://www.illinoistollwaybidding.com/projects/6867/details/i-26-2060-plaza-improvements"
    list_html = f"""
    <html><body>
      <a href="{detail_url}">Bids due in 8 days 12/18/26 10:30am CST I-26-2060 - Plaza Improvements</a>
      <a href="https://www.illinoistollwaybidding.com/projects/6846/details/rr-26-2069">Bidding Closed 12/10/26 10:30am CST RR-26-2069</a>
      <a href="https://www.illinoistollwaybidding.com/projects/4076/details/rocip-insurance-manual">ROCIP Insurance Manual</a>
    </body></html>
    """
    fetcher = FakeFetcher(
        html_map={url: list_html, detail_url: f"<html><body><h1>I-26-2060 - Plaza Improvements</h1><p>{LONG_BODY}</p></body></html>"},
    )
    notices = L.fetch_source(row, fetcher, TODAY)
    assert len(notices) == 1
    assert notices[0]["reject"] is None
    assert notices[0]["payload"]["due_date"] == "18/12/2026"


def test_fetch_pheb_paginates_and_filters_sole_source():
    row = {"Code": "STATE-PHEB", "UnitName": "Illinois Public Higher Education Procurement Bulletin",
           "Description": "State Agency", "County": "Champaign", "City": "Urbana", "ZIP": "61801",
           "bids_url": "https://www.procure.stateuniv.state.il.us/npo.cfm"}
    form_html = '<form><input type="hidden" name="pubTok" value="TOK123"></form>'
    page1_html = """
    <html><body>
      <a href="viewNotice.cfm?mName=findNotice&i=UIC&p=EWM199">Request for Proposal: IT Service Desk</a>
      <a href="viewNotice.cfm?mName=findNotice&i=EIU&p=SS01">Announcement of a Sole Source Purchase</a>
      <a href="search.cfm?mName=processAdvancedSearch&openFacetList=&start=10#Results">Next</a>
    </body></html>
    """
    page2_url = "https://www.procure.stateuniv.state.il.us/search.cfm?mName=processAdvancedSearch&openFacetList=&start=10"
    page2_html = """
    <html><body>
      <a href="viewNotice.cfm?mName=findNotice&i=UI&p=9JWS2701">Invitation to Bid: Emergency Generator Replacement</a>
    </body></html>
    """
    u1 = "https://www.procure.stateuniv.state.il.us/viewNotice.cfm?mName=findNotice&i=UIC&p=EWM199"
    u2 = "https://www.procure.stateuniv.state.il.us/viewNotice.cfm?mName=findNotice&i=UI&p=9JWS2701"
    fetcher = FakeFetcher(
        html_map={
            D.PHEB_ADV_SEARCH_URL: form_html,
            page2_url: page2_html,
            u1: f"<html><body><main>{LONG_BODY}</main></body></html>",
            u2: f"<html><body><main>{LONG_BODY}</main></body></html>",
        },
        post_map={D.PHEB_SEARCH_POST_URL: _Resp(text=page1_html)},
    )
    notices = L.fetch_source(row, fetcher, TODAY)
    assert len(notices) == 2
    assert all(n["reject"] is None for n in notices)
    assert {n["payload"]["title"] for n in notices} == {
        "Request for Proposal: IT Service Desk",
        "Invitation to Bid: Emergency Generator Replacement",
    }


def test_dedicated_point_keys_are_stable_across_pagination_and_slug_changes():
    idot_url = "https://webapps1.dot.illinois.gov/WCTB/ConstructionSupportProcurementRequest/BulletinItems"
    idot_row = {"Code": "STATE-IDOT", "UnitName": "Illinois Department of Transportation", "Description": "State Agency",
                "County": "Sangamon", "City": "Springfield", "ZIP": "62764", "bids_url": idot_url}
    d1 = "https://webapps1.dot.illinois.gov/WCTB/ConstructionSupportProcurementRequest/BulletinItem/11111111-aaaa-bbbb-cccc-222222222222?page=1"
    d2 = "https://webapps1.dot.illinois.gov/WCTB/ConstructionSupportProcurementRequest/BulletinItem/11111111-aaaa-bbbb-cccc-222222222222?page=2"
    mk_idot = lambda href: f"<html><body><table><tr><th>T</th><th>Y</th><th>D</th><th>P</th><th>Due</th></tr><tr><td><a href='{href}'>Concrete</a></td><td>IFB</td><td>S</td><td>12/01/2026</td><td>01/15/2027</td></tr></table></body></html>"
    f1 = FakeFetcher(html_map={idot_url: mk_idot(d1), d1: f"<html><body>{LONG_BODY}</body></html>"})
    f2 = FakeFetcher(html_map={idot_url: mk_idot(d2), d2: f"<html><body>{LONG_BODY}</body></html>"})
    n1 = L.fetch_source(idot_row, f1, TODAY)[0]["payload"]
    n2 = L.fetch_source(idot_row, f2, TODAY)[0]["payload"]
    assert n1["point_key"] == n2["point_key"]
    assert L.drop_unchanged([n2], {n1["point_key"]: n1["due_date"]}) == []

    tw_url = "https://www.illinoistollwaybidding.com/projects/public"
    tw_row = {"Code": "STATE-TOLLWAY", "UnitName": "Illinois Tollway", "Description": "State Authority",
              "County": "DuPage", "City": "Downers Grove", "ZIP": "60515", "bids_url": tw_url}
    t1 = "https://www.illinoistollwaybidding.com/projects/6867/details/i-26-2060-old-slug"
    t2 = "https://www.illinoistollwaybidding.com/projects/6867/details/i-26-2060-renamed-slug"
    mk_tw = lambda href: f"<html><body><a href='{href}'>Bids due in 8 days 12/18/26 10:30am CST I-26-2060</a></body></html>"
    tf1 = FakeFetcher(html_map={tw_url: mk_tw(t1), t1: f"<html><body><h1>I-26-2060</h1><p>{LONG_BODY}</p></body></html>"})
    tf2 = FakeFetcher(html_map={tw_url: mk_tw(t2), t2: f"<html><body><h1>I-26-2060</h1><p>{LONG_BODY}</p></body></html>"})
    tn1 = L.fetch_source(tw_row, tf1, TODAY)[0]["payload"]
    tn2 = L.fetch_source(tw_row, tf2, TODAY)[0]["payload"]
    assert tn1["point_key"] == tn2["point_key"]
    assert L.drop_unchanged([tn2], {tn1["point_key"]: tn1["due_date"]}) == []
