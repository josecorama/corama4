"""Illinois local-government bids -> pending ingest batch.

Reads the source registry (one row per local unit with its official bids page)
and pulls open notices with three strategies, picked from the page itself:

* ``civicplus``: CivicPlus ``Bids.aspx`` list + ``Bids.aspx?bidID=N`` detail.
* ``pdf``: the notice is a PDF linked from the bids page.
* ``html``: each notice has its own HTML detail page.

Only official text is used: the description is the detail page text or the
text extracted from the official PDF, never generated. A notice is proposed
only when it has at least ``MIN_DESCRIPTION_CHARS`` of official text and a due
date that has not passed. If fewer than ``SOURCE_MIN_PASS_RATE`` of a source's
open notices pass, none of them are proposed and the source is reported for
admin review (it is not disabled).
"""

import csv
import io
import ipaddress
import logging
import os
import re
import socket
import time
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

SOURCE_LABEL = "Illinois Local"
DEFAULT_REGISTRY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sources", "il_local_sources.csv")
DESCRIPTION_MAX_CHARS = 6000
DOCUMENT_TEXT_MAX_CHARS = 60000
MIN_DESCRIPTION_CHARS = 300
SOURCE_MIN_PASS_RATE = 0.8
MAX_NOTICES_PER_SOURCE = 12
MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 30
HTTP_TIMEOUT = 20
MAX_REDIRECTS = 5
USER_AGENT = "Mozilla/5.0 (compatible; CORAMA-bids/1.0; +https://corama.ai)"

_MONTHS = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
DATE_RX = re.compile(
    rf"({_MONTHS}\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}|\d{{1,2}}/\d{{1,2}}/\d{{2,4}}|\d{{4}}-\d{{2}}-\d{{2}})",
    re.I,
)
DUE_CONTEXT_RX = re.compile(
    r"\b(due|clos(?:e|es|ing)|deadline|bid opening|opened|(?:received|accepted) (?:until|by|no later than)|"
    r"no later than|submitted (?:by|before|on or before)|on or before)\b",
    re.I,
)
BID_LANGUAGE_RX = re.compile(
    r"\b(sealed (?:bids?|proposals?|quotes?)|invitation (?:to|for) bids?|request for (?:proposals?|qualifications?|quotes?|bids?)|"
    r"instructions to bidders|notice to (?:bidders|contractors)|bid opening|bids? (?:will be|shall be) received|"
    r"proposals? (?:will be|shall be) received|statements? of qualifications?|proposal request|scope of (?:work|services)|"
    r"(?:bids?|proposals?|quotes?|responses?) (?:are |must be |shall be )?due|"
    r"submit(?:ted)? (?:a |their |your )?(?:sealed )?(?:bids?|proposals?|quotes?|qualifications)|rfp|rfq|itb|ifb)\b",
    re.I,
)
LINK_KEYWORD_RX = re.compile(
    r"\b(bids?|itb|ifb|rfp|rfq|rfi|request for|invitation|solicitation|legal notice|notice to bidders|proposals?|quotes?|tender)\b",
    re.I,
)
EXCLUDE_DOC_RX = re.compile(
    r"tabulat|tally|bid results?|award|sign[\s_-]?in|agenda|minutes|prevailing|drawings?|plan[\s_-]?holders?|"
    r"addend|\bad\d\b|\bmap\b|survey|report|budget|audit|ordinance|permit|application|\bw-?9\b|policy|diversity|"
    r"tax[\s_-]?exempt|registering|newsletter|calendar|brochure|handbook|menu|project[\s_-]?manual|bid[\s_-]?form",
    re.I,
)
DETAIL_PATH_RX = re.compile(
    r"/(?:bids?|rfps?|rfqs?|solicitations?|procurement|purchasing|notices?|legal-notices?|bid-notices?)/[^/?#]+|"
    r"/[^/?#]*(?:bid|rfp|rfq|itb|ifb|invitation|solicitation|request-for)[^/?#]*/?$",
    re.I,
)
CONTRACT_NUMBER_RX = re.compile(
    r"\b(?:ITB|IFB|RFP|RFQ|RFI|Bid|Solicitation|Project)\s*(?:No\.?|Number|#)\s*[:#]?\s*([A-Z0-9][A-Z0-9\-./]{0,24}[A-Z0-9])(?![A-Z0-9])",
    re.I,
)
GENERIC_ANCHOR_RX = re.compile(r"^(pdf|view|download|here|click here|read (?:bid )?notice|more|details?|link|document\(?s?\)?)$", re.I)

GOVERNMENT_LEVELS = {
    "county": "county", "city": "municipal", "village": "municipal", "town": "municipal",
    "township": "township", "school district": "school_district", "community college": "community_college",
    "park district": "park_district", "forest preserve": "park_district", "public library district": "library_district",
    "fire protection district": "fire_district", "housing authority": "housing_authority",
    "transportation authority": "transit", "mass transit district": "transit",
}


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

def load_registry(path: Optional[str] = None) -> List[Dict[str, str]]:
    """Rows with Code, UnitName, Description, County, City, ZIP, bids_url, adapter."""
    path = path or os.getenv("IL_LOCAL_SOURCES_CSV") or DEFAULT_REGISTRY
    if not os.path.exists(path):
        log.warning("[IL Local] Source registry not found at %s — skipping local sources", path)
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        rows = [r for r in csv.DictReader(fh) if (r.get("bids_url") or "").startswith("http")]
    seen, unique = set(), []
    for r in rows:
        if r["bids_url"] in seen:
            continue
        seen.add(r["bids_url"])
        unique.append(r)
    return unique


def rotate(rows: List[Dict[str, str]], per_run: int, today: Optional[date] = None) -> List[Dict[str, str]]:
    """Pick ``per_run`` sources, advancing through the registry day by day."""
    if per_run <= 0 or per_run >= len(rows):
        return list(rows)
    today = today or date.today()
    start = (today.toordinal() * per_run) % len(rows)
    return (rows + rows)[start:start + per_run]


def agency_name(row: Dict[str, str]) -> str:
    name = (row.get("UnitName") or "").strip()
    kind = (row.get("Description") or "").strip()
    if kind and kind.lower() not in name.lower():
        return f"{name} {kind}"
    return name


def government_level(row: Dict[str, str]) -> str:
    kind = (row.get("Description") or "").strip().lower()
    return GOVERNMENT_LEVELS.get(kind, "special_district")


# ---------------------------------------------------------------------------
# HTTP / text helpers
# ---------------------------------------------------------------------------

def is_public_http_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


class Fetcher:
    """Small polite HTTP client: one session, timeouts, size cap, per-host delay."""

    def __init__(self, delay: float = 1.0, url_check: Callable[[str], bool] = is_public_http_url):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.delay = delay
        self.url_check = url_check
        self._last: Dict[str, float] = {}

    def _wait(self, url: str) -> None:
        host = urlparse(url).hostname or ""
        elapsed = time.time() - self._last.get(host, 0)
        if elapsed < self.delay:
            time.sleep(self.delay - elapsed)
        self._last[host] = time.time()

    def get(self, url: str, max_bytes: int = 5 * 1024 * 1024) -> Optional[requests.Response]:
        if not self.url_check(url):
            log.warning("[IL Local] Blocked non-public URL %s", url)
            return None
        try:
            for _ in range(MAX_REDIRECTS + 1):
                self._wait(url)
                resp = self.session.get(url, timeout=HTTP_TIMEOUT, stream=True, allow_redirects=False)
                if resp.is_redirect and resp.headers.get("Location"):
                    url = urljoin(url, resp.headers["Location"])
                    resp.close()
                    if not self.url_check(url):
                        log.warning("[IL Local] Blocked redirect to non-public URL %s", url)
                        return None
                    continue
                break
            else:
                return None
            if resp.status_code != 200:
                return None
            body = io.BytesIO()
            for chunk in resp.iter_content(65536):
                body.write(chunk)
                if body.tell() > max_bytes:
                    log.info("[IL Local] %s exceeds %d bytes — skipped", url, max_bytes)
                    return None
            resp._content = body.getvalue()
            return resp
        except requests.RequestException as e:
            log.info("[IL Local] GET %s failed: %s", url, type(e).__name__)
            return None

    def html(self, url: str) -> Optional[Tuple[str, str]]:
        resp = self.get(url)
        if resp is None or "html" not in (resp.headers.get("Content-Type") or "html"):
            return None
        return resp.text, resp.url

    def pdf_text(self, url: str) -> Optional[str]:
        resp = self.get(url, max_bytes=MAX_PDF_BYTES)
        if resp is None or not resp.content.startswith(b"%PDF"):
            return None
        return pdf_bytes_to_text(resp.content)


def pdf_bytes_to_text(data: bytes) -> str:
    import fitz  # PyMuPDF

    with fitz.open(stream=data, filetype="pdf") as doc:
        pages = [doc[i].get_text() for i in range(min(doc.page_count, MAX_PDF_PAGES))]
    return clean_text("\n".join(pages))


def clean_text(text: str) -> str:
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def parse_date(raw: str) -> Optional[date]:
    raw = re.sub(r"(\d)(st|nd|rd|th)", r"\1", raw.strip().replace(",", ""))
    raw = re.sub(r"\s+", " ", raw).replace(".", "")
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d", "%B %d %Y", "%b %d %Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    if raw[:4].lower() == "sept":
        return parse_date("Sep" + raw[4:])
    return None


def find_due_date(text: str, today: date) -> Optional[date]:
    """Latest plausible date written near due/closing language."""
    found: List[date] = []
    for m in DUE_CONTEXT_RX.finditer(text):
        window = text[m.end():m.end() + 160]
        d = DATE_RX.search(window)
        if d:
            parsed = parse_date(d.group(1))
            if parsed and date(2000, 1, 1) <= parsed <= today + timedelta(days=400):
                found.append(parsed)
    return max(found) if found else None


def fmt_date(d: Optional[date]) -> str:
    return d.strftime("%d/%m/%Y") if d else ""


def page_soup(html: str) -> BeautifulSoup:
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "nav", "header", "footer", "aside", "form", "svg"]):
        tag.decompose()
    return soup


def main_text(soup: BeautifulSoup) -> str:
    node = soup.find("main") or soup.find("article") or soup.find(id=re.compile("content", re.I)) or soup.body or soup
    return clean_text(node.get_text("\n", strip=True))


def title_from_url(url: str) -> str:
    name = unquote(urlparse(url).path.rstrip("/").split("/")[-1])
    name = re.sub(r"\.pdf$", "", name, flags=re.I)
    return re.sub(r"[-_]+", " ", name).strip()


def contract_number(text: str) -> str:
    for m in CONTRACT_NUMBER_RX.finditer(text[:3000]):
        if re.search(r"\d", m.group(1)):
            return m.group(1)
    return ""


# ---------------------------------------------------------------------------
# Notice model
# ---------------------------------------------------------------------------

def build_notice(
    row: Dict[str, str], *, native_id: str, title: str, text: str, description_source: str,
    detail_url: str, documents: List[Dict[str, str]], today: date,
    due: Optional[date] = None, posted: Optional[date] = None, status: str = "",
) -> Dict[str, Any]:
    """Return {"payload": ..., "reject": reason or None}."""
    text = clean_text(text or "")
    due = due or find_due_date(text, today)
    reject = None
    if status and status.lower() not in ("open", "active"):
        reject = "closed"
    elif due and due < today:
        reject = "expired"
    elif len(text) < MIN_DESCRIPTION_CHARS:
        reject = "needs_ocr" if description_source == "pdf_text" and len(text) < 50 else "no_description"
    elif not due:
        reject = "no_due_date"
    title = re.sub(r"\s+", " ", title or "").strip()[:300]
    payload = {
        "source": SOURCE_LABEL,
        "source_unit_code": row.get("Code", ""),
        "source_adapter": description_source.split("_")[0],
        "point_key": f"il-local:{row.get('Code', '')}:{native_id}",
        "source_url": detail_url,
        "detail_url": detail_url,
        "bids_page_url": row.get("bids_url", ""),
        "title": title,
        "description": text[:DESCRIPTION_MAX_CHARS],
        "description_source": description_source,
        "document_text": text[:DOCUMENT_TEXT_MAX_CHARS],
        "document_urls": documents,
        "primary_document_url": documents[0]["url"] if documents else "",
        "agency": agency_name(row),
        "agency_top": agency_name(row),
        "government_level": government_level(row),
        "location": f"{row.get('City', '').strip()}, IL" if row.get("City") else "IL",
        "city": (row.get("City") or "").strip(),
        "county": (row.get("County") or "").strip(),
        "state": "IL",
        "zip_code": (row.get("ZIP") or "").strip()[:5],
        "contract_number": contract_number(f"{title}\n{text}"),
        "posted_date": fmt_date(posted),
        "due_date": fmt_date(due),
        "budget": None,
        "category": None,
        "naics_codes": [],
        "opportunity_type": "solicitation",
        "opportunity_status": "open",
        "confidence_score": 0.9,
        "validation_status": "official_source",
    }
    return {"payload": payload, "reject": reject}


def point_id(payload: Dict[str, Any]) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, payload["point_key"]))


# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

def _origin(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def civicplus_list_url(bids_url: str, html: Optional[str] = None) -> Optional[str]:
    if re.search(r"/bids\.aspx", bids_url, re.I):
        return _origin(bids_url) + "/Bids.aspx"
    if html and re.search(r"href=[\"'](?:https?://[^\"']*)?/bids\.aspx[\"'?]", html, re.I):
        for m in re.finditer(r"href=[\"']([^\"']*/bids\.aspx)[\"'?]", html, re.I):
            url = urljoin(bids_url, m.group(1))
            if urlparse(url).netloc == urlparse(bids_url).netloc:
                return _origin(bids_url) + "/Bids.aspx"
    return None


def parse_civicplus_list(html: str, base_url: str) -> List[str]:
    ids = list(dict.fromkeys(re.findall(r"bids\.aspx\?bidID=(\d+)", html, re.I)))
    return [f"{_origin(base_url)}/Bids.aspx?bidID={i}" for i in ids]


def parse_civicplus_detail(html: str, url: str) -> Dict[str, Any]:
    soup = BeautifulSoup(html, "lxml")
    fields: Dict[str, str] = {}
    for label in soup.select("span.BidDetail strong, span.BidListHeader"):
        key = label.get_text(" ", strip=True).rstrip(":").strip()
        if label.name == "strong":
            cell = label.find_parent("td").find_next_sibling("td")
        else:
            row = label.find_parent("tr")
            cell = row.find_next_sibling("tr") if row else None
        if cell and key and key not in fields:
            fields[key] = clean_text(cell.get_text("\n", strip=True))
    docs = []
    for a in soup.select("div.relatedDocuments a[href]"):
        href = urljoin(url, a["href"])
        bid_id = re.search(r"bidID=(\d+)", url, re.I)
        if bid_id and "bidid" not in href.lower():
            href += ("&" if "?" in href else "?") + f"bidId={bid_id.group(1)}"
        docs.append({"name": a.get_text(" ", strip=True) or title_from_url(href), "url": href, "kind": "pdf"})
    return {"fields": fields, "documents": docs}


def _civicplus_date(raw: str) -> Optional[date]:
    m = re.search(r"\d{1,2}/\d{1,2}/\d{4}", raw or "")
    return parse_date(m.group(0)) if m else None


def fetch_civicplus(row, list_url, fetcher, today, limit, skip_ids) -> List[Dict[str, Any]]:
    got = fetcher.html(list_url)
    if not got:
        return []
    out = []
    for detail_url in parse_civicplus_list(got[0], got[1])[:limit]:
        native = "bid-" + re.search(r"bidID=(\d+)", detail_url, re.I).group(1)
        if f"il-local:{row.get('Code', '')}:{native}" in skip_ids:
            continue
        page = fetcher.html(detail_url)
        if not page:
            continue
        info = parse_civicplus_detail(page[0], page[1])
        f = info["fields"]
        text, source = f.get("Description", ""), "civicplus_detail"
        if len(text) < MIN_DESCRIPTION_CHARS:
            for doc in info["documents"][:2]:
                pdf = fetcher.pdf_text(doc["url"])
                if pdf and len(pdf) >= MIN_DESCRIPTION_CHARS:
                    text = f"{text}\n\n{pdf}".strip() if text and text.lower() != "see attached" else pdf
                    source = "pdf_text"
                    break
        out.append(build_notice(
            row, native_id=native, title=f.get("Bid Title", ""), text=text, description_source=source,
            detail_url=detail_url, documents=info["documents"], today=today,
            due=_civicplus_date(f.get("Closing Date/Time", "")),
            posted=_civicplus_date(f.get("Publication Date/Time", "")), status=f.get("Status", ""),
        ))
    return out


def notice_links(html: str, page_url: str) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
    """(pdf_links, detail_links) as (url, anchor) pairs from a bids page."""
    soup = page_soup(html)
    host = urlparse(page_url).netloc.lower().replace("www.", "")
    pdfs: Dict[str, str] = {}
    details: Dict[str, str] = {}
    for a in soup.find_all("a", href=True):
        url = urljoin(page_url, a["href"]).split("#")[0]
        anchor = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        label = f"{anchor} {unquote(url)}"
        if not url.startswith("http") or EXCLUDE_DOC_RX.search(label):
            continue
        is_pdf = re.search(r"\.pdf($|\?)|/DocumentCenter/View/\d+", url, re.I)
        if is_pdf:
            best = pdfs.get(url, "")
            if not best or (GENERIC_ANCHOR_RX.match(best) and not GENERIC_ANCHOR_RX.match(anchor)) or (
                len(anchor) > len(best) and not GENERIC_ANCHOR_RX.match(anchor)
            ):
                pdfs[url] = anchor
        elif urlparse(url).netloc.lower().replace("www.", "") == host and url.rstrip("/") != page_url.rstrip("/"):
            if DETAIL_PATH_RX.search(urlparse(url).path) and LINK_KEYWORD_RX.search(label):
                details.setdefault(url, anchor)
    rank = lambda kv: 0 if LINK_KEYWORD_RX.search(f"{kv[1]} {unquote(kv[0])}") else 1
    return sorted(pdfs.items(), key=rank), list(details.items())


def _anchor_title(anchor: str, url: str) -> str:
    if anchor and not GENERIC_ANCHOR_RX.match(anchor) and len(anchor) >= 6:
        return re.sub(r"^\d{1,2}-\d{1,2}-\d{4}\s+", "", anchor)
    return title_from_url(url)


def fetch_pdf_notices(row, pdf_links, page_url, fetcher, today, limit, skip_ids) -> List[Dict[str, Any]]:
    out = []
    for url, anchor in pdf_links[:limit]:
        if f"il-local:{row.get('Code', '')}:{url}" in skip_ids:
            continue
        text = fetcher.pdf_text(url)
        if text is None:
            continue
        if text and not BID_LANGUAGE_RX.search(text[:8000]) and not LINK_KEYWORD_RX.search(f"{anchor} {unquote(url)}"):
            continue  # a PDF on the bids page that is not a solicitation
        out.append(build_notice(
            row, native_id=url, title=_anchor_title(anchor, url), text=text, description_source="pdf_text",
            detail_url=url, documents=[{"name": _anchor_title(anchor, url), "url": url, "kind": "pdf"}],
            today=today,
        ))
    return out


def notice_from_html(row, html, url, fetcher, today, base_url: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """``url`` is the notice identity; links resolve against ``base_url`` (final URL after redirects)."""
    base_url = base_url or url
    soup = page_soup(html)
    h1 = soup.find("h1")
    og = soup.find("meta", property="og:title")
    title = (h1.get_text(" ", strip=True) if h1 else "") or (og.get("content") if og else "") or title_from_url(url)
    text = main_text(soup)
    if not BID_LANGUAGE_RX.search(f"{title}\n{text}"):
        return None
    docs = [
        {"name": _anchor_title(a.get_text(" ", strip=True), urljoin(base_url, a["href"])), "url": urljoin(base_url, a["href"]), "kind": "pdf"}
        for a in soup.find_all("a", href=True)
        if re.search(r"\.pdf($|\?)|/DocumentCenter/View/\d+", a["href"], re.I)
        and not EXCLUDE_DOC_RX.search(f"{a.get_text(' ', strip=True)} {a['href']}")
    ]
    source = "html_detail"
    if len(text) < MIN_DESCRIPTION_CHARS and docs:
        pdf = fetcher.pdf_text(docs[0]["url"])
        if pdf:
            text, source = f"{text}\n\n{pdf}".strip(), "pdf_text"
    return build_notice(row, native_id=url, title=title, text=text, description_source=source,
                        detail_url=url, documents=docs, today=today)


def fetch_source(row: Dict[str, str], fetcher: Fetcher, today: date,
                 skip_ids: Optional[set] = None, limit: int = MAX_NOTICES_PER_SOURCE) -> List[Dict[str, Any]]:
    """All notices (accepted and rejected) found for one registry row."""
    skip_ids = skip_ids or set()
    bids_url = row["bids_url"]
    list_url = civicplus_list_url(bids_url)
    if list_url:
        return fetch_civicplus(row, list_url, fetcher, today, limit, skip_ids)
    got = fetcher.html(bids_url)
    if not got:
        return []
    html, final_url = got
    list_url = civicplus_list_url(final_url, html)
    if list_url:
        return fetch_civicplus(row, list_url, fetcher, today, limit, skip_ids)
    pdfs, details = notice_links(html, final_url)
    notices = fetch_pdf_notices(row, pdfs, final_url, fetcher, today, limit, skip_ids)
    for url, _ in details[:max(0, limit - len(notices))]:
        if f"il-local:{row.get('Code', '')}:{url}" in skip_ids:
            continue
        page = fetcher.html(url)
        notice = notice_from_html(row, page[0], url, fetcher, today, base_url=page[1]) if page else None
        if notice:
            notices.append(notice)
    if not notices and not pdfs and not details:
        notice = notice_from_html(row, html, final_url, fetcher, today)
        if notice:
            notices.append(notice)
    return notices


# ---------------------------------------------------------------------------
# Quality gate + orchestration
# ---------------------------------------------------------------------------

def evaluate_source(row: Dict[str, str], notices: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Split a source's notices.

    Closed, expired and undated notices are skipped without counting against the
    source; the pass rate measures official text on the notices that are open.
    """
    current = [n for n in notices if n["reject"] not in ("expired", "closed", "no_due_date")]
    passed = [n["payload"] for n in current if not n["reject"]]
    rate = len(passed) / len(current) if current else 1.0
    review = bool(current) and rate < SOURCE_MIN_PASS_RATE
    reasons: Dict[str, int] = {}
    for n in current:
        if n["reject"]:
            reasons[n["reject"]] = reasons.get(n["reject"], 0) + 1
    return {
        "code": row.get("Code", ""), "agency": agency_name(row), "bids_url": row.get("bids_url", ""),
        "found": len(notices), "current": len(current), "passed": len(passed),
        "pass_rate": round(rate, 2), "review": review, "reasons": reasons,
        "accepted": [] if review else passed,
    }


def collect_local_candidates(
    rows: List[Dict[str, str]], fetcher: Optional[Fetcher] = None, today: Optional[date] = None,
    skip_ids: Optional[set] = None, max_seconds: Optional[float] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return (accepted payloads, per-source reports)."""
    fetcher = fetcher or Fetcher()
    today = today or date.today()
    started = time.time()
    accepted: List[Dict[str, Any]] = []
    reports: List[Dict[str, Any]] = []
    for row in rows:
        if max_seconds and time.time() - started > max_seconds:
            log.info("[IL Local] Time budget reached after %d sources", len(reports))
            break
        try:
            notices = fetch_source(row, fetcher, today, skip_ids)
        except Exception as e:
            log.warning("[IL Local] %s failed: %s", row.get("bids_url"), e)
            notices = []
        report = evaluate_source(row, notices)
        accepted.extend(report.pop("accepted"))
        reports.append(report)
    return accepted, reports


def existing_due_dates(client, keys: List[str], collection: str) -> Dict[str, str]:
    """{point_key: stored due_date} for keys already in Qdrant (read-only)."""
    found: Dict[str, str] = {}
    for i in range(0, len(keys), 100):
        batch = keys[i:i + 100]
        by_id = {str(uuid.uuid5(uuid.NAMESPACE_URL, k)): k for k in batch}
        try:
            points = client.retrieve(collection_name=collection, ids=list(by_id),
                                     with_payload=["due_date"], with_vectors=False)
        except Exception as e:
            log.warning("[IL Local] Existence check failed: %s", e)
            continue
        for p in points:
            found[by_id[str(p.id)]] = (p.payload or {}).get("due_date", "")
    return found


def drop_unchanged(payloads: List[Dict[str, Any]], stored: Dict[str, str]) -> List[Dict[str, Any]]:
    """Keep new notices and stored ones whose due date changed (re-upsert updates them)."""
    return [p for p in payloads if p["point_key"] not in stored or stored[p["point_key"]] != p["due_date"]]


def fetch_new_local_payloads(per_run: int, max_seconds: float) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], int]:
    """Today's rotation of sources -> (new payloads, source reports, sources checked)."""
    rows = rotate(load_registry(), per_run)
    if not rows:
        return [], [], 0
    accepted, reports = collect_local_candidates(rows, max_seconds=max_seconds)
    if accepted:
        from sam_gov_sync import COLLECTION_NAME, _get_qdrant_client, collapse_solicitation_versions
        # Collapse versions before the existence check so a stored latest version
        # is not filtered out, leaving an older one to be proposed again.
        accepted = collapse_solicitation_versions(accepted)
        client = _get_qdrant_client()
        if client:
            stored = existing_due_dates(client, [p["point_key"] for p in accepted], COLLECTION_NAME)
            accepted = drop_unchanged(accepted, stored)
    return accepted, reports, len(reports)
