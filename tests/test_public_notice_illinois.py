import os
from datetime import date

from public_notice_illinois import parser as P
from public_notice_illinois.models import PublicNotice

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
BASE = "https://www.publicnoticeillinois.com/(S(abc))/default.aspx"


def _read(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        return fh.read()


def test_parse_results_list_metadata():
    html = _read("pni_results.html")
    items = P.parse_results(html, BASE)
    assert len(items) == 10
    first = items[0]
    assert first["notice_id"] == "3381517"
    assert first["newspaper"] == "Journal Star"
    assert first["publication_date"] == date(2026, 11, 30)
    assert first["title"].startswith("INVITATION TO BID PROJECT: EPCHS")
    assert "EAST PEORIA COMMUNITY HIGH SCHOOL DISTRICT 309" in first["snippet"]
    assert "click 'view'" not in first["snippet"]
    assert first["detail_url"].endswith("Details.aspx?SID=lm1jpjz2s4baei3l22dxlgak&ID=3381517")
    assert P.total_pages(html) == 4 and P.current_page(html) == 1
    PublicNotice(**first)


def test_captcha_detail_detected():
    assert P.detail_requires_captcha(_read("pni_detail_captcha.html"))
    assert not P.detail_requires_captcha("<html><body><p>INVITATION TO BID full text</p></body></html>")


def test_issuing_entity_parser():
    cases = {
        ("INVITATION TO BID", "EAST PEORIA COMMUNITY HIGH SCHOOL DISTRICT 309 WILL RECEIVE SEALED BIDS"):
            ("EAST PEORIA COMMUNITY HIGH SCHOOL DISTRICT 309", "School District"),
        ("SCHOOL DISTRICT U-46 Elgin, Illinois", "School District U-46 is currently accepting bids"):
            ("SCHOOL DISTRICT U-46", "School District"),
        ("Village of Fox Lake Request for Proposals", ""): ("Village of Fox Lake", "Village"),
        ("NOTICE", "The Wheaton Park District will receive sealed bids"): ("Wheaton Park District", "Park District"),
        ("INVITATION TO BID TREE REMOVAL", "Bids will be received at City Hall Building, 425 East State Street, "
                                           "Rockford, Illinois 61104."): ("City of Rockford", "City"),
        ("INVITATION TO BID", "Sealed bids for snow removal will be received"): ("", ""),
    }
    for (title, snippet), want in cases.items():
        assert P.extract_issuing_entity(title, snippet) == want, (title, snippet)


def test_registry_match():
    reg = P.Registry([
        {"Code": "1", "UnitName": "Fox Lake", "Description": "Village", "City": "Fox Lake",
         "website": "https://foxlake.org", "bids_url": "https://foxlake.org/Bids.aspx"},
        {"Code": "2", "UnitName": "East Peoria CHSD 309", "Description": "School District", "City": "East Peoria",
         "website": "https://www.ep309.org/", "bids_url": "https://www.publicnoticeillinois.com/"},
        {"Code": "3", "UnitName": "School District U-46", "Description": "School District", "City": "Elgin",
         "website": "", "bids_url": ""},
        {"Code": "4", "UnitName": "CCSD #146 - Tinley Park", "Description": "School District", "City": "Tinley Park",
         "website": "", "bids_url": ""},
        {"Code": "5", "UnitName": "Fox Lake", "Description": "Fire Protection District", "City": "Fox Lake",
         "website": "", "bids_url": ""},
    ])
    assert reg.match("Village of Fox Lake", "Village")["Code"] == "1"
    assert reg.match("Fox Lake Fire Protection District", "Fire Protection District")["Code"] == "5"
    assert reg.match("EAST PEORIA COMMUNITY HIGH SCHOOL DISTRICT 309", "School District")["Code"] == "2"
    assert reg.match("SCHOOL DISTRICT U-46", "School District")["Code"] == "3"
    assert reg.match("City of Springfield", "City") is None
    assert P._official("https://www.publicnoticeillinois.com/") == ""


def test_issuing_entity_prefers_specific_and_trims_lead_words():
    cases = {
        ("Seeking General Contractors Macoupin County Housing Authority", ""): ("Macoupin County Housing Authority", "Housing Authority"),
        ("WILLIAMSON COUNTY FIRE PROTECTION DISTRICT PUBLIC NOTICE", ""): ("WILLIAMSON COUNTY FIRE PROTECTION DISTRICT", "Fire Protection District"),
        ("LEGAL NOTICE CITY OF SPRINGFIELD, ILLINOIS Sealed bids", ""): ("City of SPRINGFIELD", "City"),
        ("NOTICE OF SALE ACCEPTANCE OF BIDS", "GIVEN that the Flora Community Unit School District No. 35 will"):
            ("Flora Community Unit School District No. 35", "School District"),
        ("ADVERTISEMENT FOR BIDS The Dixon Public Library will receive", "City of Dixon"): ("Dixon Public Library", "Library"),
        ("LEGAL NOTICE Village of Lake in the Hills Sealed bids", ""): ("Village of Lake in the Hills", "Village"),
        ("NOTICE The Lake in the Hills Park District will receive", ""): ("Lake in the Hills Park District", "Park District"),
        ("Building Improvements in the Fox Lake Fire Protection District", ""):
            ("Fox Lake Fire Protection District", "Fire Protection District"),
        ("SEALED BIDS IN THE VILLAGE OF HAMMOND", ""): ("Village of HAMMOND", "Village"),
        ("Article 1 — Notice to Bidders The Four Rivers Sanitation Authority (FRSA) will", ""): ("Four Rivers Sanitation Authority", "Other"),
    }
    for (title, snippet), want in cases.items():
        assert P.extract_issuing_entity(title, snippet) == want, (title, snippet)


def test_csv_cells_cannot_start_a_formula():
    from public_notice_illinois.scraper import csv_safe
    assert csv_safe("=HYPERLINK(\"http://x\")") == "'=HYPERLINK(\"http://x\")"
    assert csv_safe("@SUM(A1)") == "'@SUM(A1)"
    assert csv_safe("Village of Lake in the Hills") == "Village of Lake in the Hills"
    assert csv_safe(True) is True
