from datetime import date
from pathlib import Path

import chicago_vcsearch as C
import il_local_sync as L

FIX = Path(__file__).parent / "fixtures"
ROW = {"Code": "016/620/30", "UnitName": "Chicago", "Description": "City", "County": "Cook", "City": "Chicago",
       "ZIP": "60602", "bids_url": C.LIST_URL}


def test_parse_list_keeps_city_rows_once_per_spec():
    rows = C.parse_list((FIX / "chicago_vcsearch_list.html").read_text())
    specs = [r["spec"] for r in rows]
    assert len(specs) == len(set(specs))
    assert all("/city/" in r["detail_url"] for r in rows)
    cng = next(r for r in rows if r["spec"] == "1330457")
    assert "/-" in cng["detail_url"]


def test_parse_detail_fields_and_solicitation_number():
    f = C.parse_detail((FIX / "chicago_vcsearch_detail.html").read_text())
    assert f["Contract Name"] == "166666: GRANTS MANAGEMENT AND STRATEGY SERVICES"
    assert C._dt(f["Response Due Date"]) == date(2027, 2, 1)
    assert C._dt(f["Advertisement Date"]) == date(2026, 9, 24)
    assert f["solicit_number"] == "77371"


class FakeFetcher:
    def html(self, url):
        name = "chicago_vcsearch_list.html" if url == C.LIST_URL else "chicago_vcsearch_detail.html"
        return (FIX / name).read_text(), url


class FakePdfs:
    calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def get(self, number):
        self.calls.append(number)
        return b"pdf"


def test_fetch_chicago_uses_solicitation_pdf_text():
    text = "Request for Proposal. Proposals are due 01-FEB-2027. Scope of services: grants management. " * 10
    notices = C.fetch_chicago(ROW, FakeFetcher(), date(2026, 12, 2), set(), L.build_notice,
                              lambda data: text, pdfs_factory=FakePdfs, limit=1)
    assert len(notices) == 1
    n = notices[0]
    assert n["reject"] is None
    p = n["payload"]
    assert p["title"].endswith("GRANTS MANAGEMENT AND STRATEGY SERVICES")
    assert p["due_date"] == L.fmt_date(date(2027, 2, 1))
    assert p["primary_document_url"] == C.abstract_url("77371")
    assert "grants management" in p["description"]


def test_fetch_chicago_without_pdf_is_rejected_not_invented():
    class NoPdf(FakePdfs):
        def get(self, number):
            return None
    notices = C.fetch_chicago(ROW, FakeFetcher(), date(2026, 12, 2), set(), L.build_notice,
                              lambda data: "", pdfs_factory=NoPdf, limit=1)
    assert notices[0]["reject"] == "no_description"


def test_fetch_chicago_skips_when_browser_missing():
    def broken():
        raise RuntimeError("no chromium")
    notices = C.fetch_chicago(ROW, FakeFetcher(), date(2026, 12, 2), set(), L.build_notice,
                              lambda d: "", pdfs_factory=broken, limit=2)
    assert notices and all(n["reject"] == "no_description" for n in notices)


def test_fetch_chicago_uses_first_pages_of_cut_off_pdf():
    class CutPdfs(FakePdfs):
        def get(self, n):
            return b"%PDF-1.6 cut off"

    def broken(data):
        raise RuntimeError("no xref")

    partial = "Solicitation scope " * 30
    [n] = C.fetch_chicago(ROW, FakeFetcher(), date(2026, 12, 2), set(), L.build_notice, broken, pdfs_factory=CutPdfs,
                          limit=1, partial_pdf_to_text=lambda data: partial)
    assert n["reject"] is None
    assert n["payload"]["description_source"] == "pdf_partial"
    assert "Solicitation scope" in n["payload"]["description"]
