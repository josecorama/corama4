"""Dedicated adapters for high-volume Illinois public procurement portals.

Each adapter uses only public HTTP/JSON/HTML/PDF endpoints (no login, CAPTCHA or
Cloudflare bypass), produces official text only, and delegates validation to
``il_local_sync.build_notice`` so every notice goes through the same quality gate
(due date >= today, >=300 chars official text, source pass-rate review).

Supported portals:
- OpenGov Procurement IL (``procurement.opengov.com`` -> public JSON API)
- Will County Current Bids (``willcounty.gov/.../Current-Bids`` -> direct FileId PDFs)
- MWRD (``apps.mwrd.org/ContractAnnouncements/`` -> BidDetails + official ITB PDFs)
- Illinois Capital Development Board (``cdb.illinois.gov`` -> AEM JSON + Solicitation PDFs)
- Illinois DOT WCTB (``webapps1.dot.illinois.gov/WCTB/...`` -> BulletinItems + detail pages)
- Illinois Tollway (``illinoistollwaybidding.com/projects/public`` -> public project details)
- Illinois Public Higher Education Bulletin (``procure.stateuniv.state.il.us`` -> open search + notice details)
"""

import logging
import re
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse

from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

OPENGOV_API_BASE = "https://api.procurement.opengov.com/api/v1"
MWRD_LIST_URL = "https://apps.mwrd.org/ContractAnnouncements/"
CDB_MODEL_URL = (
    "https://cdb.illinois.gov/content/soi/cdb/en/procurement/solicitations/"
    "jcr:content/responsivegrid/container/container_copy/contentfragmentlist_.model.json"
)
PHEB_BASE_URL = "https://www.procure.stateuniv.state.il.us/"
PHEB_ADV_SEARCH_URL = "https://www.procure.stateuniv.state.il.us/search.cfm?mName=findAdvancedSearch"
PHEB_SEARCH_POST_URL = "https://www.procure.stateuniv.state.il.us/search.cfm"
PHEB_OPEN_NOTICE_TYPES = ("Bid", "Construction", "RFP", "PA RFP", "QBS", "RFI")

MAX_DEDICATED_NOTICES = 40

_WILL_SKIP_DOC_RX = re.compile(
    r"\b(?:addend(?:um|a)?|attachment\s+[a-z0-9]|prevailing\s+wage|pricing\s+sheet|"
    r"drawings?|asbestos\s+(?:report|survey|inspection|testing)|tabulat|"
    r"notice\s+of\s+award|award\s+(?:letter|notice|summary|tabulation)|"
    r"sign[\s_-]?in|bid\s+form|plan\s+holders?|q\s*&\s*a|"
    r"pre[\s_-]?bid|minutes|bid\s+results?)\b",
    re.I,
)
_PHEB_NON_COMPETITIVE_RX = re.compile(
    r"\b(?:sole\s+source|emergency\s+(?:purchase|procurement|extension)|"
    r"notice\s+of\s+(?:emergency|award|exemption)|intent\s+to\s+award|"
    r"award\s+notice|contract\s+award|exemption\s+notice|procurement\s+exemption)\b",
    re.I,
)
_WILL_PRIMARY_DOC_RX = re.compile(
    r"\b(?:itb|ifb|rfp|rfq|invitation\s+to\s+bid|request\s+for\s+(?:proposals?|qualifications?|bids?))\b",
    re.I,
)
_TOLLWAY_SKIP_RX = re.compile(
    r"\b(?:as-read|bid\s+tabulations?|rocip|insurance\s+manual|bidding\s+closed)\b",
    re.I,
)


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    if "<" not in raw:
        return raw.strip()
    return BeautifulSoup(raw, "lxml").get_text("\n", strip=True)


def _parse_iso_date(raw: Optional[str]) -> Optional[date]:
    if not raw:
        return None
    raw = str(raw).strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", raw)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d").date()
        except ValueError:
            return None
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%B %d, %Y", "%b %d, %Y", "%A, %B %d, %Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _parse_us_datetime_date(raw: Optional[str]) -> Optional[date]:
    if not raw:
        return None
    m = re.search(r"(\d{1,2}/\d{1,2}/\d{2,4})", str(raw))
    if not m:
        return _parse_iso_date(raw)
    part = m.group(1)
    for fmt in ("%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(part, fmt).date()
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------------------
# 1. OpenGov Procurement IL
# ---------------------------------------------------------------------------

def opengov_slug(url: str) -> str:
    p = urlparse(url or "")
    if p.netloc.lower() != "procurement.opengov.com":
        return ""
    parts = [seg for seg in p.path.split("/") if seg]
    if len(parts) >= 3 and parts[0].lower() == "portal" and parts[1].lower() == "embed":
        return parts[2]
    if len(parts) >= 2 and parts[0].lower() == "portal":
        return parts[1]
    return ""


def is_opengov(url: str) -> bool:
    return bool(opengov_slug(url))


def _opengov_text(detail: Dict[str, Any]) -> str:
    parts: List[str] = []
    meta = [
        ("Solicitation Number", detail.get("financialId")),
        ("Department", detail.get("departmentName")),
        ("Type", detail.get("type")),
        ("Contact", detail.get("contactFullName") or detail.get("contactDisplayName")),
        ("Contact Phone", detail.get("contactPhoneComplete")),
    ]
    header = "\n".join(f"{k}: {v}" for k, v in meta if v)
    if header:
        parts.append(header)
    summary = _strip_html(detail.get("summary") or detail.get("rawSummary") or "")
    if summary:
        parts.append(summary)
    for sec in detail.get("sectionDescriptions") or []:
        if isinstance(sec, dict):
            desc = _strip_html(sec.get("description") or "")
            if desc and desc not in parts:
                parts.append(desc)
    return "\n\n".join(parts).strip()


def fetch_opengov(
    row: Dict[str, str], fetcher, today: date, skip_ids: set,
    build_notice: Callable[..., Dict[str, Any]], limit: int = MAX_DEDICATED_NOTICES,
) -> List[Dict[str, Any]]:
    slug = opengov_slug(row.get("bids_url", ""))
    if not slug:
        return []

    page_size = 50
    max_pages = 10
    seen_pids: set = set()
    out: List[Dict[str, Any]] = []
    for page in range(max_pages):
        if len(out) >= limit:
            break
        offset = page * page_size
        resp = fetcher.post(
            f"{OPENGOV_API_BASE}/project/list",
            json={"governmentCode": slug, "publicView": True, "limit": page_size, "offset": offset},
        )
        if not resp:
            break
        try:
            body = resp.json() or {}
        except Exception:
            break
        projects = body.get("projects") or []
        if not projects:
            break

        for proj in projects:
            if len(out) >= limit:
                break
            if (proj.get("status") or "").lower() != "open" or proj.get("isPaused") or proj.get("comingSoon"):
                continue
            pid = str(proj.get("id") or "")
            if not pid or pid in seen_pids or f"il-local:{row.get('Code', '')}:{pid}" in skip_ids:
                continue
            seen_pids.add(pid)
            due = _parse_iso_date(proj.get("proposalDeadline"))
            if due and due < today:
                continue
            detail_data = fetcher.json(f"{OPENGOV_API_BASE}/project/{pid}") or proj
            text = _opengov_text(detail_data)
            portal_url = f"https://procurement.opengov.com/portal/{slug}/projects/{pid}"
            docs: List[Dict[str, str]] = []
            source = "html_detail"
            doc_att = detail_data.get("documentAttachment")
            if isinstance(doc_att, dict) and doc_att.get("url"):
                docs.append({"name": f"{detail_data.get('title') or pid} (Solicitation PDF)", "url": portal_url, "kind": "pdf"})
                if len(text) < 300:
                    pdf_txt = fetcher.pdf_text(doc_att["url"])
                    if pdf_txt:
                        text = f"{text}\n\n{pdf_txt}".strip()
                        source = "pdf_text"
            out.append(build_notice(
                row,
                native_id=pid,
                title=detail_data.get("title") or proj.get("title") or "",
                text=text,
                description_source=source,
                detail_url=portal_url,
                documents=docs,
                today=today,
                due=due or _parse_iso_date(detail_data.get("proposalDeadline")),
                posted=_parse_iso_date(detail_data.get("releaseProjectDate") or detail_data.get("postedAt") or proj.get("releaseProjectDate")),
                status="open",
            ))

        total = body.get("count")
        if len(projects) < page_size or (isinstance(total, int) and offset + len(projects) >= total):
            break
    return out


# ---------------------------------------------------------------------------
# 2. Will County Current Bids (direct FileId PDFs)
# ---------------------------------------------------------------------------

def is_will_county(url: str) -> bool:
    p = urlparse(url or "")
    return p.netloc.lower().removeprefix("www.") == "willcounty.gov" and "current-bids" in p.path.lower()


def parse_will_county_links(html: str, base_url: str) -> List[Tuple[str, str]]:
    """Return primary solicitation (url, label) pairs from Will County Current-Bids."""
    soup = BeautifulSoup(html, "lxml")
    by_bid_num: Dict[str, Tuple[str, str]] = {}
    ungrouped: List[Tuple[str, str]] = []
    seen_urls: set = set()
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"]).split("#")[0]
        if "/fileid/" not in href.lower() or href in seen_urls:
            continue
        label = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if not label or _WILL_SKIP_DOC_RX.search(label):
            continue
        if label.lower().endswith((".xlsx", ".xls", ".docx", ".doc", ".zip")):
            continue
        seen_urls.add(href)
        clean_label = re.sub(r"\.pdf$", "", label, flags=re.I).strip()
        m = re.match(r"^(20\d{2}-\d+[A-Z]?)\b", clean_label, re.I)
        if m:
            key = m.group(1).upper()
            # Prefer links explicitly named ITB/RFP/RFQ/Bid over generic attachments
            prev = by_bid_num.get(key)
            if not prev or (
                not _WILL_PRIMARY_DOC_RX.search(prev[1])
                and _WILL_PRIMARY_DOC_RX.search(clean_label)
            ):
                by_bid_num[key] = (href, clean_label)
        else:
            ungrouped.append((href, clean_label))
    return list(by_bid_num.values()) + ungrouped


def fetch_will_county(
    row: Dict[str, str], fetcher, today: date, skip_ids: set,
    build_notice: Callable[..., Dict[str, Any]], limit: int = MAX_DEDICATED_NOTICES,
) -> List[Dict[str, Any]]:
    got = fetcher.html(row["bids_url"])
    if not got:
        return []
    links = parse_will_county_links(got[0], got[1])
    out: List[Dict[str, Any]] = []
    for url, label in links[:limit]:
        if f"il-local:{row.get('Code', '')}:{url}" in skip_ids:
            continue
        pdf_txt = fetcher.pdf_text(url)
        if pdf_txt is None:
            continue
        out.append(build_notice(
            row,
            native_id=url,
            title=label,
            text=pdf_txt,
            description_source="pdf_ocr" if type(pdf_txt).__name__ == "OcrText" else "pdf_text",
            detail_url=url,
            documents=[{"name": label, "url": url, "kind": "pdf"}],
            today=today,
        ))
    return out


# ---------------------------------------------------------------------------
# 3. MWRD (Metropolitan Water Reclamation District of Greater Chicago)
# ---------------------------------------------------------------------------

def is_mwrd(url: str) -> bool:
    host = urlparse(url or "").netloc.lower().removeprefix("www.")
    if host == "apps.mwrd.org" and "contractannouncements" in (url or "").lower():
        return True
    if host == "mwrd.org" and "procurement-and-materials-management" in (url or "").lower():
        return True
    return False


def parse_mwrd_list(html: str, base_url: str = MWRD_LIST_URL) -> List[Dict[str, str]]:
    soup = BeautifulSoup(html, "lxml")
    items: List[Dict[str, str]] = []
    for tr in soup.select("table tr"):
        tds = tr.find_all("td")
        if len(tds) < 5:
            continue
        contract_no = tds[0].get_text(" ", strip=True)
        title = tds[1].get_text(" ", strip=True)
        posted = tds[2].get_text(" ", strip=True)
        due = tds[3].get_text(" ", strip=True)
        if not contract_no or not title:
            continue
        detail_url, pdf_url = "", ""
        for a in tds[4].find_all("a", href=True):
            href = a["href"]
            if href.lower().startswith("javascript:"):
                continue
            full = urljoin(base_url, href)
            if "biddetails.aspx" in href.lower():
                detail_url = full
            elif ".pdf" in href.lower() and not pdf_url:
                pdf_url = full
        items.append({
            "contract_no": contract_no,
            "title": title,
            "posted": posted,
            "due": due,
            "detail_url": detail_url or pdf_url or base_url,
            "pdf_url": pdf_url,
        })
    return items


def fetch_mwrd(
    row: Dict[str, str], fetcher, today: date, skip_ids: set,
    build_notice: Callable[..., Dict[str, Any]], limit: int = MAX_DEDICATED_NOTICES,
) -> List[Dict[str, Any]]:
    got = fetcher.html(MWRD_LIST_URL)
    if not got:
        return []
    out: List[Dict[str, Any]] = []
    for item in parse_mwrd_list(got[0], got[1])[:limit]:
        cid = item["contract_no"]
        if f"il-local:{row.get('Code', '')}:{cid}" in skip_ids:
            continue
        due = _parse_us_datetime_date(item["due"])
        if due and due < today:
            continue
        detail_text = ""
        if item["detail_url"] and "biddetails.aspx" in item["detail_url"].lower():
            dpage = fetcher.html(item["detail_url"])
            if dpage:
                detail_text = BeautifulSoup(dpage[0], "lxml").get_text("\n", strip=True)
        pdf_text = fetcher.pdf_text(item["pdf_url"]) if item["pdf_url"] else ""
        if pdf_text:
            text = f"Contract Number: {cid}\n\n{detail_text}\n\n{pdf_text}".strip() if detail_text else pdf_text
            source = "pdf_ocr" if type(pdf_text).__name__ == "OcrText" else "pdf_text"
        else:
            text = detail_text
            source = "html_detail"
        docs = [{"name": f"{cid} Invitation to Bid", "url": item["pdf_url"], "kind": "pdf"}] if item["pdf_url"] else []
        out.append(build_notice(
            row,
            native_id=cid,
            title=f"{cid} - {item['title']}",
            text=text,
            description_source=source,
            detail_url=item["detail_url"],
            documents=docs,
            today=today,
            due=due,
            posted=_parse_us_datetime_date(item["posted"]),
            status="open",
        ))
    return out


# ---------------------------------------------------------------------------
# 4. Illinois Capital Development Board (CDB)
# ---------------------------------------------------------------------------

def is_cdb(url: str) -> bool:
    p = urlparse(url or "")
    return p.netloc.lower().removeprefix("www.") == "cdb.illinois.gov" and "/procurement/" in p.path.lower()


def fetch_cdb(
    row: Dict[str, str], fetcher, today: date, skip_ids: set,
    build_notice: Callable[..., Dict[str, Any]], limit: int = MAX_DEDICATED_NOTICES,
) -> List[Dict[str, Any]]:
    data = fetcher.json(CDB_MODEL_URL)
    if not isinstance(data, dict):
        return []
    items = data.get("items") or data.get("listItems") or []
    out: List[Dict[str, Any]] = []
    for item in items:
        if len(out) >= limit:
            break
        if not isinstance(item, dict):
            continue
        proj = (item.get("project") or "").strip()
        trade = (item.get("trade") or "").strip()
        native_id = f"{proj}:{trade}" if trade else proj
        if not native_id or f"il-local:{row.get('Code', '')}:{native_id}" in skip_ids:
            continue
        due = _parse_iso_date(item.get("bidDateOnlyDate")) or _parse_us_datetime_date(item.get("bidDate"))
        if due and due < today:
            continue
        meta_link = (item.get("meta") or {}).get("detailsLink") or ""
        pdf_url = urljoin("https://cdb.illinois.gov", meta_link) if meta_link else ""
        header = "\n".join(
            f"{k}: {v}" for k, v in (
                ("CDB Project", proj),
                ("Trade", trade),
                ("City", item.get("city")),
                ("County", item.get("county")),
                ("Estimate", item.get("estimate")),
                ("Bid Type", item.get("bidType")),
                ("Bid Date", item.get("bidDate")),
                ("Summary", item.get("desc")),
            ) if v
        )
        pdf_text = fetcher.pdf_text(pdf_url) if pdf_url else ""
        text = f"{header}\n\n{pdf_text}".strip() if pdf_text else header
        source = ("pdf_ocr" if type(pdf_text).__name__ == "OcrText" else "pdf_text") if pdf_text else "html_detail"
        title = f"{proj} - {item.get('desc') or trade}" if proj else (item.get("desc") or "")
        if trade and trade.lower() not in title.lower():
            title = f"{title} ({trade})"
        docs = [{"name": f"CDB {proj} Solicitation ({trade or 'PDF'})", "url": pdf_url, "kind": "pdf"}] if pdf_url else []
        base_detail = pdf_url or row["bids_url"]
        detail_url = f"{base_detail}{'&' if '?' in base_detail else '?'}trade={quote_plus(trade)}" if trade else base_detail
        out.append(build_notice(
            row,
            native_id=native_id,
            title=title,
            text=text,
            description_source=source,
            detail_url=detail_url,
            documents=docs,
            today=today,
            due=due,
            status="open",
        ))
    return out


# ---------------------------------------------------------------------------
# 5. Illinois DOT WCTB (Construction Support Procurement Requests)
# ---------------------------------------------------------------------------

def is_idot_wctb(url: str) -> bool:
    p = urlparse(url or "")
    return p.netloc.lower() == "webapps1.dot.illinois.gov" and "/wctb/" in p.path.lower()


def parse_idot_table(html: str, base_url: str) -> List[Dict[str, str]]:
    soup = BeautifulSoup(html, "lxml")
    rows: List[Dict[str, str]] = []
    for tr in soup.select("table tr")[1:]:
        tds = tr.find_all("td")
        if len(tds) < 5:
            continue
        link = tr.find("a", href=True)
        if not link:
            continue
        title = tds[0].get_text(" ", strip=True)
        award_date = tds[7].get_text(" ", strip=True) if len(tds) > 7 else ""
        rows.append({
            "title": title,
            "type": tds[1].get_text(" ", strip=True),
            "summary": tds[2].get_text(" ", strip=True),
            "posted": tds[3].get_text(" ", strip=True),
            "due": tds[4].get_text(" ", strip=True),
            "award_date": award_date,
            "detail_url": urljoin(base_url, link["href"]),
        })
    return rows


def fetch_idot_wctb(
    row: Dict[str, str], fetcher, today: date, skip_ids: set,
    build_notice: Callable[..., Dict[str, Any]], limit: int = MAX_DEDICATED_NOTICES,
) -> List[Dict[str, Any]]:
    got = fetcher.html(row["bids_url"])
    if not got:
        return []
    out: List[Dict[str, Any]] = []
    for item in parse_idot_table(got[0], got[1]):
        if len(out) >= limit:
            break
        if "canceled" in item["title"].lower() or "cancelled" in item["title"].lower() or item["award_date"]:
            continue
        due = _parse_us_datetime_date(item["due"])
        if not due or due < today:
            continue
        detail_url = item["detail_url"]
        m_idot = re.search(r"/bulletinitem/([0-9a-f-]+)", detail_url, re.I)
        idot_id = m_idot.group(1).lower() if m_idot else detail_url.split("?")[0]
        if f"il-local:{row.get('Code', '')}:{idot_id}" in skip_ids:
            continue
        dpage = fetcher.html(detail_url)
        text = item["summary"]
        docs: List[Dict[str, str]] = []
        source = "html_detail"
        if dpage:
            dsoup = BeautifulSoup(dpage[0], "lxml")
            for tag in dsoup(["script", "style", "nav", "header", "footer"]):
                tag.decompose()
            dtext = dsoup.get_text("\n", strip=True)
            if len(dtext) > len(text):
                text = dtext
            for a in dsoup.find_all("a", href=True):
                href = urljoin(dpage[1], a["href"])
                if ".pdf" in href.lower() or "download" in href.lower():
                    docs.append({"name": a.get_text(" ", strip=True) or "Solicitation PDF", "url": href, "kind": "pdf"})
            if len(text) < 300 and docs:
                pdf_txt = fetcher.pdf_text(docs[0]["url"])
                if pdf_txt:
                    text = f"{text}\n\n{pdf_txt}".strip()
                    source = "pdf_ocr" if type(pdf_txt).__name__ == "OcrText" else "pdf_text"
        out.append(build_notice(
            row,
            native_id=idot_id,
            title=item["title"],
            text=text,
            description_source=source,
            detail_url=detail_url.split("?")[0],
            documents=docs,
            today=today,
            due=due,
            posted=_parse_us_datetime_date(item["posted"]),
            status="open",
        ))
    return out


# ---------------------------------------------------------------------------
# 6. Illinois Tollway Bidding
# ---------------------------------------------------------------------------

def is_tollway(url: str) -> bool:
    p = urlparse(url or "")
    return p.netloc.lower().removeprefix("www.") == "illinoistollwaybidding.com"


def parse_tollway_list(html: str, base_url: str) -> List[Dict[str, str]]:
    soup = BeautifulSoup(html, "lxml")
    seen: set = set()
    items: List[Dict[str, str]] = []
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"]).split("#")[0]
        if not re.search(r"/projects/\d+/details/", href, re.I) or href in seen:
            continue
        label = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if not label or _TOLLWAY_SKIP_RX.search(label):
            continue
        seen.add(href)
        due = _parse_us_datetime_date(label)
        # Strip leading "Bids due in N days MM/DD/YY HH:MMam CST " prefix from title
        title = re.sub(r"^Bids due in \d+ days?\s+\d{1,2}/\d{1,2}/\d{2,4}\s+\d{1,2}:\d{2}\s*[ap]m\s*[A-Z]{2,4}\s*", "", label, flags=re.I).strip()
        items.append({"url": href, "title": title or label, "due": due})
    return items


def fetch_tollway(
    row: Dict[str, str], fetcher, today: date, skip_ids: set,
    build_notice: Callable[..., Dict[str, Any]], limit: int = MAX_DEDICATED_NOTICES,
) -> List[Dict[str, Any]]:
    got = fetcher.html(row["bids_url"])
    if not got:
        return []
    out: List[Dict[str, Any]] = []
    for item in parse_tollway_list(got[0], got[1]):
        if len(out) >= limit:
            break
        if item["due"] and item["due"] < today:
            continue
        url = item["url"]
        m_tw = re.search(r"/projects/(\d+)/", url, re.I)
        tw_id = m_tw.group(1) if m_tw else url
        if f"il-local:{row.get('Code', '')}:{tw_id}" in skip_ids:
            continue
        dpage = fetcher.html(url)
        if not dpage:
            continue
        dsoup = BeautifulSoup(dpage[0], "lxml")
        for tag in dsoup(["script", "style", "nav", "header", "footer"]):
            tag.decompose()
        h1 = dsoup.find("h1")
        title = (h1.get_text(" ", strip=True) if h1 else "") or item["title"]
        text = dsoup.get_text("\n", strip=True)
        out.append(build_notice(
            row,
            native_id=tw_id,
            title=title,
            text=text,
            description_source="html_detail",
            detail_url=url,
            documents=[],
            today=today,
            due=item["due"],
            status="open",
        ))
    return out


# ---------------------------------------------------------------------------
# 7. Illinois Public Higher Education Procurement Bulletin (PHEB)
# ---------------------------------------------------------------------------

def is_pheb(url: str) -> bool:
    p = urlparse(url or "")
    return p.netloc.lower().removeprefix("www.") == "procure.stateuniv.state.il.us"


def parse_pheb_results(html: str, base_url: str = PHEB_BASE_URL) -> List[Dict[str, str]]:
    soup = BeautifulSoup(html, "lxml")
    seen: set = set()
    items: List[Dict[str, str]] = []
    for a in soup.find_all("a", href=True):
        if "viewnotice.cfm" not in a["href"].lower():
            continue
        full = urljoin(base_url, a["href"]).split("#")[0]
        q = parse_qs(urlparse(full).query)
        inst = (q.get("i") or [""])[0]
        proc = (q.get("p") or [""])[0]
        nid = f"{inst}:{proc}" if inst and proc else full
        if nid in seen:
            continue
        seen.add(nid)
        title = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if not title or _PHEB_NON_COMPETITIVE_RX.search(title):
            continue
        items.append({"id": nid, "title": title, "url": full})
    return items


def _pheb_next_url(html: str, base_url: str = PHEB_BASE_URL) -> Optional[str]:
    soup = BeautifulSoup(html, "lxml")
    for a in soup.find_all("a", href=True):
        if a.get_text(" ", strip=True).lower() == "next" and "start=" in a["href"].lower():
            return urljoin(base_url, a["href"]).split("#")[0]
    return None


def fetch_pheb(
    row: Dict[str, str], fetcher, today: date, skip_ids: set,
    build_notice: Callable[..., Dict[str, Any]], limit: int = MAX_DEDICATED_NOTICES,
) -> List[Dict[str, Any]]:
    form_page = fetcher.html(PHEB_ADV_SEARCH_URL)
    if not form_page:
        return []
    tok_el = BeautifulSoup(form_page[0], "lxml").find("input", {"name": "pubTok"})
    tok = tok_el.get("value", "") if tok_el else ""
    payload = [
        ("mName", "processAdvancedSearch"),
        ("pubTok", tok),
        ("searchTerm", ""),
        ("noticeSearchStatus", "Published"),
        ("dueDateFrom", today.strftime("%Y-%m-%d")),
        ("submit", "Search"),
    ] + [("noticeType", nt) for nt in PHEB_OPEN_NOTICE_TYPES]
    resp = fetcher.post(PHEB_SEARCH_POST_URL, data=payload)
    if not resp:
        return []
    items: List[Dict[str, str]] = []
    seen_ids: set = set()
    page_html: Optional[str] = resp.text
    for _ in range(5):
        if not page_html:
            break
        for it in parse_pheb_results(page_html, PHEB_BASE_URL):
            if it["id"] not in seen_ids:
                seen_ids.add(it["id"])
                items.append(it)
        if len(items) >= limit:
            break
        nxt = _pheb_next_url(page_html, PHEB_BASE_URL)
        if not nxt:
            break
        nxt_page = fetcher.html(nxt)
        page_html = nxt_page[0] if nxt_page else None

    out: List[Dict[str, Any]] = []
    for item in items[:limit]:
        nid = item["id"]
        if f"il-local:{row.get('Code', '')}:{nid}" in skip_ids:
            continue
        dpage = fetcher.html(item["url"])
        if not dpage:
            continue
        dsoup = BeautifulSoup(dpage[0], "lxml")
        for tag in dsoup(["script", "style", "nav", "header", "footer"]):
            tag.decompose()
        node = dsoup.find("main") or dsoup.find(id=re.compile("content|notice", re.I)) or dsoup.body or dsoup
        text = node.get_text("\n", strip=True)
        docs = [
            {"name": re.sub(r"\s+", " ", a.get_text(" ", strip=True)) or "Document", "url": urljoin(dpage[1], a["href"]), "kind": "pdf"}
            for a in node.find_all("a", href=True)
            if ".pdf" in a["href"].lower()
        ]
        out.append(build_notice(
            row,
            native_id=nid,
            title=item["title"],
            text=text,
            description_source="html_detail",
            detail_url=item["url"],
            documents=docs,
            today=today,
            status="open",
        ))
    return out


# ---------------------------------------------------------------------------
# Unified dispatch
# ---------------------------------------------------------------------------

def is_dedicated_source(url: str) -> bool:
    return any(fn(url) for fn in (is_opengov, is_will_county, is_mwrd, is_cdb, is_idot_wctb, is_tollway, is_pheb))


def fetch_dedicated(
    row: Dict[str, str], fetcher, today: date, skip_ids: set,
    build_notice: Callable[..., Dict[str, Any]],
) -> Optional[List[Dict[str, Any]]]:
    url = row.get("bids_url", "")
    if is_opengov(url):
        return fetch_opengov(row, fetcher, today, skip_ids, build_notice)
    if is_will_county(url):
        return fetch_will_county(row, fetcher, today, skip_ids, build_notice)
    if is_mwrd(url):
        return fetch_mwrd(row, fetcher, today, skip_ids, build_notice)
    if is_cdb(url):
        return fetch_cdb(row, fetcher, today, skip_ids, build_notice)
    if is_idot_wctb(url):
        return fetch_idot_wctb(row, fetcher, today, skip_ids, build_notice)
    if is_tollway(url):
        return fetch_tollway(row, fetcher, today, skip_ids, build_notice)
    if is_pheb(url):
        return fetch_pheb(row, fetcher, today, skip_ids, build_notice)
    return None
