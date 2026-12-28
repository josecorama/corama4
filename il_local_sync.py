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
import select
import socket
import socketserver
import threading
import time
import uuid
from xml.parsers import expat
import zipfile
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from chicago_vcsearch import fetch_chicago, is_vcsearch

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
OCR_MAX_PAGES = int(os.getenv("IL_LOCAL_OCR_MAX_PAGES", "6"))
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
    r"tabulat|tally|bids? results?|award|sign[\s_-]?in|agenda|minutes|prevailing|drawings?|plan[\s_-]?holders?|"
    r"addend|\bad\d\b|\bmap\b|survey|report|budget|audit|ordinance|permit|application|\bw-?9\b|policy|diversity|"
    r"tax[\s_-]?exempt|registering|newsletter|calendar|brochure|handbook|menu|project[\s_-]?manual|bid[\s_-]?form|"
    r"tabu|pre[\s_-]?(?:bid|proposal|quote|submittal)[\s_-]?(?:conference|meeting)?[\s_-]?(?:presentation|slides|minutes|sign)|"
    r"presentation|slides|q\s?&\s?a\b|questions?[\s_-]?(?:and|&)[\s_-]?answers?|"
    r"opening[\s_-]?sheets?|bid[\s_-]?approval|approval[\s_-]?(?:for|of)|board[\s_-]?approval|incomplete[\s_-]?bid",
    re.I,
)
DETAIL_PATH_RX = re.compile(
    r"/(?:bids?|rfps?|rfqs?|solicitations?|opportunities?|procurement|purchasing|notices?|legal-notices?|bid-notices?)/[^/?#]+|"
    r"/[^/?#]*(?:bid|rfp|rfq|itb|ifb|invitation|solicitation|request-for|procurement-detail)[^/?#]*/?$",
    re.I,
)
_SOLICITATION_LABEL_RX = re.compile(
    r"\b(?:rfp|rfq|ifb|itb|solicitation|request[\s_-]+for[\s_-]+(?:proposals?|qualifications?|bids?))\b",
    re.I,
)


def _is_excluded_doc(anchor: str, url: str, *, context: str = "") -> bool:
    parsed = urlparse(url)
    path_label = f"{anchor} {unquote(parsed.path)} {unquote(parsed.query)}"
    matches = list(EXCLUDE_DOC_RX.finditer(path_label))
    if not matches:
        return False
    filename = unquote(parsed.path.rstrip("/").split("/")[-1])
    leaf_label = f"{anchor} {filename} {context}"
    if _SOLICITATION_LABEL_RX.search(leaf_label) and all(
        m.group(0).lower().startswith("audit") for m in matches
    ):
        return False
    return True
STRONG_DUE_RX = re.compile(
    r"\b((?:bids?|proposals?|quotes?|quotations?|responses?|submittals?|submissions?|statements? of qualifications?|"
    r"qualifications|soqs?)\s+(?:are\s+|will be\s+|shall be\s+|must be\s+)?(?:due|received|accepted|opened)|"
    r"due date|closing date|close date|bid opening|opening date|submission deadline|"
    r"(?:bid|proposal|quote|response|submittal|submission) (?:due date|deadline)|deadline (?:for|to) (?:submission|submittals?|bids?|proposals?|responses?|quotes?|submit)|"
    r"(?:received|accepted) (?:until|by|no later than|on or before))\b",
    re.I,
)
NOT_DUE_RX = re.compile(
    r"question|inquir|clarification|pre-?bid|pre-?proposal|pre-?quote|walk-?through|site visit|complet|conclud|"
    r"commenc|\bstart|\bbegin|substantial|valid|expir|contract (?:term|period)|\bterm\b|award|available|"
    r"issu(?:e|ance)|published|posted|dated",
    re.I,
)
EXTENDED_RX = re.compile(r"extend|postpon|revised|new (?:due|bid|opening|closing)|rescheduled", re.I)
POSTED_RX = re.compile(
    r"\b(?:date of issu(?:e|ance)|issue date|issued(?: on)?|date issued|release date|released(?: on)?|"
    r"posted(?: on)?|publication date|published(?: in [^\n]{0,80}?)?(?: on)?|advertised(?: on)?)\s*[:\-]?\s*",
    re.I,
)
GENERIC_TITLE_RX = re.compile(
    r"^(?:(?:request for|invitation (?:to|for)|notice (?:to|of)|advertisement for|ad for|call for) (?:sealed )?"
    r"(?:proposals?|bids?|quotes?|quotations?|qualifications?|bidders|bid letting)(?: (?:document|packet|notice)s?)?|"
    r"bids?(?: ?(?:/|and|&) ?(?:requests? for proposals?|rfps?|rfqs?))?|bid (?:documents?|packet|package|notice|specs?)|"
    r"rfps?|rfqs?|itbs?|ifbs?|legal notice|view notice|notice|public notice|documents?|specifications?|"
    r"(?:bid|solicitation|opportunity|project|rfp|rfq) (?:details?|information))$",
    re.I,
)
NON_PROCUREMENT_RX = re.compile(
    r"(?:purchase|sale of|sell|offers? to sell)\s+(?:certain\s+)?(?:surplus\s+)?(?:city|village|county|district|town)?[- ]?"
    r"(?:owned\s+)?(?:vacant\s+)?(?:land|property|real estate|parcels?)",
    re.I,
)
SOLICITATION_HEADING_RX = re.compile(
    r"^(?:request for (?:sealed )?(?:proposals?|bids?|quotes?|quotations?|qualifications?)|invitation (?:to|for) (?:bids?|bidders)|"
    r"notice to (?:bidders|contractors)|advertisement for bids?|(?:legal )?notice (?:of|for) (?:request for )?(?:bids?|proposals?)|"
    r"(?:advertisement|notice)\s*/\s*notice to bidders|proposal request|request for bids|rf[pqi]|itb|ifb)\b",
    re.I,
)

CONTRACT_NUMBER_RX = re.compile(
    r"\b(?:ITB|IFB|RFP|RFQ|RFI|Bid|Solicitation)\s*(?:No\.?|Number|#)\s*[:#]?\s*([A-Z0-9][A-Z0-9\-./]{0,24}[A-Z0-9])(?![A-Z0-9])",
    re.I,
)
GENERIC_ANCHOR_RX = re.compile(
    r"^(pdf|view|download|here|click here|read (?:bid )?notice|more|details?|link|document\(?s?\)?|"
    r"(?:view|download|open|see) (?:the )?(?:(?:bid|rfp|rfq|solicitation) )?(?:documents?|details?|notice|pdf|packet|file))$",
    re.I,
)
CLOSED_ROW_RX = re.compile(r"\b(?:no award|awarded|closed|cancelled|canceled)\b", re.I)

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


def _connect_public(host: str, port: int, scheme: str, url_check: Callable[[str], bool]) -> Optional[socket.socket]:
    """Validate host/URL and open a TCP socket directly to a verified public IP."""
    check_url = f"{scheme}://{host}:{port}/"
    if not url_check(check_url):
        return None
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return None
    chosen = None
    for family, socktype, proto, _, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return None
        if chosen is None:
            chosen = (family, socktype, proto, sockaddr)
    if chosen is None:
        return None
    family, socktype, proto, sockaddr = chosen
    sock = socket.socket(family, socktype, proto)
    sock.settimeout(HTTP_TIMEOUT)
    try:
        sock.connect(sockaddr)
        return sock
    except OSError:
        sock.close()
        return None


def _relay_sockets(a: socket.socket, b: socket.socket, timeout: float = HTTP_TIMEOUT) -> None:
    try:
        while True:
            readable, _, _ = select.select([a, b], [], [], timeout)
            if not readable:
                break
            for src in readable:
                dst = b if src is a else a
                data = src.recv(65536)
                if not data:
                    return
                dst.sendall(data)
    except OSError:
        pass


class _SsrfProxy:
    """Ephemeral loopback HTTP/CONNECT proxy that enforces url_check on every Chromium connection."""

    def __init__(self, url_check: Callable[[str], bool]):
        self.url_check = url_check
        self._server: Optional[socketserver.ThreadingTCPServer] = None
        self._thread: Optional[threading.Thread] = None

    def __enter__(self) -> str:
        url_check = self.url_check

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(HTTP_TIMEOUT)
                buf = b""
                while b"\r\n\r\n" not in buf and len(buf) < 65536:
                    chunk = self.request.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                head, _, rest = buf.partition(b"\r\n\r\n")
                lines = head.decode("iso-8859-1", errors="replace").split("\r\n")
                parts = lines[0].split(" ", 2) if lines else []
                if len(parts) < 3:
                    self.request.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                    return
                method, target, version = parts
                if method.upper() == "CONNECT":
                    parsed = urlparse(f"//{target}")
                    host, port = parsed.hostname or "", parsed.port or 443
                    upstream = _connect_public(host, port, "https", url_check)
                    if upstream is None:
                        log.warning("[IL Local] Blocked Playwright CONNECT to non-public %s", target)
                        self.request.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                        return
                    try:
                        self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                        if rest:
                            upstream.sendall(rest)
                        _relay_sockets(self.request, upstream)
                    finally:
                        upstream.close()
                    return
                parsed = urlparse(target)
                if parsed.scheme != "http" or not parsed.hostname or not url_check(target):
                    log.warning("[IL Local] Blocked Playwright HTTP to non-public %s", target)
                    self.request.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                    return
                upstream = _connect_public(parsed.hostname, parsed.port or 80, "http", url_check)
                if upstream is None:
                    self.request.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                    return
                try:
                    path = parsed.path or "/"
                    if parsed.params:
                        path = f"{path};{parsed.params}"
                    if parsed.query:
                        path = f"{path}?{parsed.query}"
                    headers = [
                        h for h in lines[1:]
                        if not h.lower().startswith(("proxy-connection:", "connection:"))
                    ]
                    headers.append("Connection: close")
                    raw = f"{method} {path} {version}\r\n" + "\r\n".join(headers) + "\r\n\r\n"
                    upstream.sendall(raw.encode("iso-8859-1") + rest)
                    _relay_sockets(self.request, upstream)
                finally:
                    upstream.close()

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _Server(("127.0.0.1", 0), _Handler)
        port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{port}"

    def __exit__(self, *exc):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)


class Fetcher:
    """Small polite HTTP client: one session, timeouts, size cap, per-host delay."""

    def __init__(
        self,
        delay: float = 1.0,
        url_check: Callable[[str], bool] = is_public_http_url,
        playwright_fallback: bool = False,
    ):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.delay = delay
        self.url_check = url_check
        self.playwright_fallback = playwright_fallback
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
        if resp is None:
            return None
        if resp.content.startswith(b"%PDF"):
            return pdf_bytes_to_text(resp.content)
        if resp.content.startswith(b"PK\x03\x04"):
            return docx_bytes_to_text(resp.content)
        return None

    def rendered_html(self, url: str, timeout_ms: int = 20000) -> Optional[Tuple[str, str]]:
        """Render a public JS-driven bids page with Playwright Chromium (fallback only, never on 403/WAF)."""
        if not self.url_check(url):
            log.warning("[IL Local] Blocked non-public URL for Playwright %s", url)
            return None
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            log.info("[IL Local] Playwright unavailable; skipping JS fallback for %s", url)
            return None
        self._wait(url)
        try:
            with _SsrfProxy(self.url_check) as proxy_url, sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    context = browser.new_context(user_agent=USER_AGENT, proxy={"server": proxy_url})
                    page = context.new_page()
                    page.route(
                        "**/*",
                        lambda route: route.continue_()
                        if route.request.url.startswith(("http://", "https://", "data:", "blob:", "about:"))
                        else route.abort(),
                    )
                    resp = page.goto(url, wait_until="load", timeout=timeout_ms)
                    if resp is None or resp.status >= 400:
                        return None
                    page.wait_for_timeout(1500)
                    final_url = page.url
                    if not self.url_check(final_url):
                        log.warning("[IL Local] Blocked Playwright redirect to non-public URL %s", final_url)
                        return None
                    return page.content(), final_url
                finally:
                    browser.close()
        except Exception as e:
            log.info("[IL Local] Playwright render %s failed: %s", url, type(e).__name__)
            return None


class OcrText(str):
    """PDF text recovered by OCR from a scanned document (marked for the reviewer)."""


class DocxText(str):
    """Text extracted from an official .docx solicitation document."""


_DOCX_XML_MAX_BYTES = 10 * 1024 * 1024
_DOCX_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def docx_bytes_to_text(data: bytes) -> Optional[str]:
    """Extract paragraph text from a .docx ZIP archive (word/document.xml)."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            try:
                info = zf.getinfo("word/document.xml")
            except KeyError:
                return None
            if info.file_size > _DOCX_XML_MAX_BYTES:
                log.info("[IL Local] .docx word/document.xml exceeds %d bytes — skipped", _DOCX_XML_MAX_BYTES)
                return None
            with zf.open(info) as member:
                xml_bytes = member.read(_DOCX_XML_MAX_BYTES + 1)
            if len(xml_bytes) > _DOCX_XML_MAX_BYTES:
                log.info("[IL Local] .docx word/document.xml stream exceeds %d bytes — skipped", _DOCX_XML_MAX_BYTES)
                return None
        paras: List[str] = []
        cur: List[str] = []
        t_depth = 0
        w_p = f"{_DOCX_W_NS} p"
        w_t = f"{_DOCX_W_NS} t"
        parser = expat.ParserCreate(namespace_separator=" ")

        def _reject_dtd(*_args):
            raise expat.ExpatError("DTD declarations are forbidden in .docx XML")

        def _start(name, _attrs):
            nonlocal t_depth
            if name == w_p and cur:
                line = "".join(cur).strip()
                if line:
                    paras.append(line)
                cur.clear()
            elif name == w_t:
                t_depth += 1

        def _end(name):
            nonlocal t_depth
            if name == w_t:
                t_depth = max(0, t_depth - 1)
            elif name == w_p and cur:
                line = "".join(cur).strip()
                if line:
                    paras.append(line)
                cur.clear()

        def _data(chunk):
            if t_depth > 0:
                cur.append(chunk)

        parser.StartDoctypeDeclHandler = _reject_dtd
        parser.StartElementHandler = _start
        parser.EndElementHandler = _end
        parser.CharacterDataHandler = _data
        parser.Parse(xml_bytes, True)
    except (zipfile.BadZipFile, expat.ExpatError, OSError):
        return None
    return DocxText(clean_text("\n".join(paras)))


def _tessdata() -> Optional[str]:
    for path in (os.getenv("TESSDATA_PREFIX"), "/usr/share/tesseract-ocr/5/tessdata",
                 "/usr/share/tesseract-ocr/4.00/tessdata", "/usr/share/tessdata"):
        if path and os.path.isdir(path):
            return path
    return None


_OCR_LOCK = threading.Lock()  # MuPDF/Tesseract OCR is not safe to run concurrently


def _ocr_pages(doc) -> str:
    with _OCR_LOCK:
        return _ocr_pages_locked(doc)


def _ocr_pages_locked(doc) -> str:
    out = []
    tessdata = _tessdata()
    for i in range(min(doc.page_count, OCR_MAX_PAGES)):
        try:
            page = doc[i]
            tp = page.get_textpage_ocr(dpi=300, full=True, language="eng", tessdata=tessdata)
            out.append(page.get_text(textpage=tp))
        except Exception as exc:  # tesseract missing or page failure: leave for review
            log.warning("[IL Local] OCR unavailable: %s", exc)
            return ""
    text = clean_text("\n".join(out))
    return text if ocr_text_is_readable(text) else ""


def ocr_text_is_readable(text: str) -> bool:
    """OCR of photos, maps or drawings yields mostly fragments; keep only prose-like output."""
    tokens = text.split()
    if len(tokens) < 40:
        return False
    words = [t for t in tokens if re.fullmatch(r"[A-Za-z][a-z]{2,}[.,;:]?", t)]
    return len(words) / len(tokens) >= 0.5


def pdf_bytes_to_text(data: bytes) -> str:
    """Embedded PDF text; scanned PDFs (no text layer) go through Tesseract OCR."""
    import fitz  # PyMuPDF

    with fitz.open(stream=data, filetype="pdf") as doc:
        pages = [doc[i].get_text() for i in range(min(doc.page_count, MAX_PDF_PAGES))]
        text = clean_text("\n".join(pages))
        if len(text) < 50 and os.getenv("IL_LOCAL_OCR", "true").lower() == "true":
            ocr = _ocr_pages(doc)
            if len(ocr) > len(text):
                return OcrText(ocr)
    return text


_RAW_OBJ = re.compile(rb"(?<!\d)(\d+) 0 obj(.*?)endobj", re.S)
_RAW_REF = re.compile(rb"(\d+) 0 R")
_PDF_WORD = re.compile(rb"/?[^\s\x00()<>\[\]{}/%]+|.", re.S)
_PDF_HEX = re.compile(rb"<([0-9A-Fa-f\s]*)>")
_PDF_ESCAPES = {b"n": b"\n", b"r": b"", b"t": b" ", b"b": b"", b"f": b"", b"(": b"(", b")": b")", b"\\": b"\\"}


def _pdf_literal(tok: bytes) -> bytes:
    body, out, i = tok[1:-1], bytearray(), 0
    while i < len(body):
        c = body[i:i + 1]
        if c == b"\\" and i + 1 < len(body):
            octal = re.match(rb"[0-7]{1,3}", body[i + 1:i + 4])
            if octal:
                out.append(int(octal.group(), 8) & 0xFF)
                i += 1 + len(octal.group())
                continue
            out += _PDF_ESCAPES.get(body[i + 1:i + 2], b"")
            i += 2
            continue
        out += c
        i += 1
    return bytes(out)


def _content_text(stream: bytes) -> str:
    lines: List[bytes] = []
    line: List[bytes] = []
    operands: List[bytes] = []
    in_array, i, n = False, 0, len(stream)
    while i < n:
        c = stream[i:i + 1]
        if c.isspace() or c == b"\x00":
            i += 1
        elif c == b"%":  # comment runs to end of line
            j = stream.find(b"\n", i)
            i = n if j < 0 else j + 1
        elif c == b"(":  # literal string; unescaped parentheses nest
            depth, j = 1, i + 1
            while j < n and depth:
                ch = stream[j:j + 1]
                if ch == b"\\":
                    j += 2
                    continue
                depth += 1 if ch == b"(" else -1 if ch == b")" else 0
                j += 1
            operands.append(_pdf_literal(stream[i:j]))
            i = j
        elif c == b"<" and stream[i + 1:i + 2] != b"<":
            m = _PDF_HEX.match(stream, i)
            if m:
                try:
                    operands.append(bytes.fromhex(re.sub(rb"\s", b"", m.group(1)).decode()))
                except ValueError:
                    pass
            i = m.end() if m else i + 1
        elif c in (b"[", b"]"):
            in_array = c == b"["
            i += 1
        else:
            tok = _PDF_WORD.match(stream, i).group()
            i += len(tok)
            if tok == b"ID":  # inline image data runs to EI
                j = stream.find(b"EI", i)
                i = n if j < 0 else j + 2
                operands = []
                continue
            if re.fullmatch(rb"[-+]?(\d+\.?\d*|\.\d+)", tok):
                if in_array and float(tok) < -200:  # TJ kerning this wide is a word space
                    operands.append(b" ")
            elif tok in (b"Tj", b"TJ", b"'", b'"'):
                if tok in (b"'", b'"') and line:
                    lines.append(b"".join(line))
                    line = []
                line.extend(operands)
                operands = []
            elif tok in (b"Td", b"TD", b"T*", b"Tm", b"ET"):
                if line:
                    lines.append(b"".join(line))
                    line = []
                operands = []
            elif not in_array:
                operands = []
    if line:
        lines.append(b"".join(line))
    return "\n".join(l.decode("cp1252", "replace") for l in lines)


def partial_pdf_text(data: bytes, max_pages: int = 10) -> str:
    """Text of the first pages of a PDF whose download was cut off (no trailer/xref to open it normally).

    Walks the page tree through the objects that did arrive and decodes their content streams; returns ""
    unless the recovered text reads as prose.
    """
    import zlib

    try:
        objs = {int(m.group(1)): m.group(2) for m in _RAW_OBJ.finditer(data)}
        root = next((o for o in objs.values() if re.search(rb"/Type\s*/Catalog", o)), None)
        pages_ref = re.search(rb"/Pages\s+(\d+) 0 R", root or b"")
        stack, texts = [int(pages_ref.group(1))] if pages_ref else [], []
        while stack and len(texts) < max_pages:
            node = objs.get(stack.pop())
            if node is None:
                break
            if re.search(rb"/Type\s*/Pages", node):
                kids = re.search(rb"/Kids\s*\[(.*?)\]", node, re.S)
                stack.extend(reversed([int(n) for n in _RAW_REF.findall(kids.group(1) if kids else b"")]))
                continue
            contents = re.search(rb"/Contents\s*(\[.*?\]|\d+ 0 R)", node, re.S)
            page = []
            for ref in _RAW_REF.findall(contents.group(1) if contents else b""):
                obj = objs.get(int(ref)) or b""
                raw = re.search(rb"stream\r?\n(.*)endstream", obj, re.S)
                if not raw:
                    continue
                body = raw.group(1)
                if b"/FlateDecode" in obj.split(b"stream", 1)[0]:
                    body = zlib.decompressobj().decompress(body)
                page.append(_content_text(body))
            texts.append("\n".join(page))
        text = clean_text("\n".join(texts))
    except Exception as exc:
        log.warning("[IL Local] Partial PDF unreadable: %s", exc)
        return ""
    return text if ocr_text_is_readable(text) else ""


def _pdf_source(text: str) -> str:
    if isinstance(text, DocxText):
        return "docx_text"
    return "pdf_ocr" if isinstance(text, OcrText) else "pdf_text"


def clean_text(text: str) -> str:
    text = text.replace("\xa0", " ").replace("\u200b", "").replace("\ufeff", "")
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


def _dates_after(rx, text: str, today: date, window: int) -> List[Tuple[int, date, str]]:
    out = []
    for m in rx.finditer(text):
        d = DATE_RX.search(text[m.end():m.end() + window])
        if not d:
            continue
        parsed = parse_date(d.group(1))
        if parsed and date(2000, 1, 1) <= parsed <= today + timedelta(days=400):
            line_start = max(text.rfind("\n", 0, m.start()), text.rfind(". ", 0, m.start()))
            before = text[max(line_start, m.start() - 80):m.start()]
            between = text[m.end():m.end() + d.start()]
            # "from <old> to <new>": only a date introduced by to/until right after the first one.
            rest = text[m.end() + d.end():m.end() + d.end() + 60]
            to = re.match(r"[^;\n]{0,30}?\s*\b(?:to|until|through)\s+(?:[A-Za-z]+day,?\s+)?" + DATE_RX.pattern, rest, re.I)
            later = [parsed] + ([parse_date(to.group(1))] if to else [])
            out.append((m.start(), parsed, before, f"{m.group(0)} {between}", [x for x in later if x]))
    return out


def find_due_date(text: str, today: date, *, allow_yearless: bool = True) -> Optional[date]:
    """Submission deadline: the first explicit due/closing statement (an extension wins).

    Completion, question, pre-bid and contract-term dates are ignored.
    """
    strong = [(d, f"{before} {after}", later) for _, d, before, after, later in _dates_after(STRONG_DUE_RX, text, today, 120)
              if not NOT_DUE_RX.search(before[-60:])]
    # "extended from March 1 to March 8": the last date in the statement is the new deadline.
    extended = [max(later) for _, ctx, later in strong if EXTENDED_RX.search(ctx)]
    if extended:
        return max(extended)
    if strong:
        return strong[0][0]
    weak = [d for _, d, before, after, _ in _dates_after(DUE_CONTEXT_RX, text, today, 120)
            if not NOT_DUE_RX.search(f"{before} {after}")]
    if weak:
        return weak[0]
    return _weekday_yearless_due(text, today) if allow_yearless else None


_WEEKDAYS = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}
_WEEKDAY_MONTH_DAY_RX = re.compile(
    rf"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday),?\s+({_MONTHS})\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?!,?\s*\d{{4}})",
    re.I,
)


def _weekday_yearless_due(text: str, today: date) -> Optional[date]:
    """Fallback for notices like 'received until 11:00 A.M. Friday, January 8th' (weekday-verified)."""
    first_due: Optional[date] = None
    extended_dates: List[date] = []
    for m in STRONG_DUE_RX.finditer(text):
        line_start = max(text.rfind("\n", 0, m.start()), text.rfind(". ", 0, m.start()))
        before = text[max(line_start, m.start() - 60):m.start()]
        if NOT_DUE_RX.search(before):
            continue
        # Stay within the same sentence/line (skip leading whitespace/newlines after the label, A.M./P.M., and month abbrevs like 'Jan. 8th').
        window = re.split(r"[\n;]|(?<=[a-z]{2})\.\s+(?=[A-Z])", text[m.end():m.end() + 120].lstrip(" :\t\r\n"))[0]
        cands: List[date] = []
        for wm in _WEEKDAY_MONTH_DAY_RX.finditer(window):
            if NOT_DUE_RX.search(window[:wm.start()]):
                break
            wd = _WEEKDAYS[wm.group(1).lower()]
            for year in (today.year, today.year + 1):
                cand = parse_date(f"{wm.group(2)} {wm.group(3)}, {year}")
                if cand and cand.weekday() == wd and today <= cand <= today + timedelta(days=180):
                    cands.append(cand)
                    break
        if not cands:
            continue
        if EXTENDED_RX.search(f"{before} {window}"):
            extended_dates.append(cands[-1])
        elif first_due is None:
            first_due = cands[0]
    if extended_dates:
        return extended_dates[-1]
    return first_due


def find_posted_date(text: str, today: date) -> Optional[date]:
    for _, d, before, _, _ in _dates_after(POSTED_RX, text[:6000], today, 40):
        if d <= today and not re.search(r"(?i)original|previous|prior", before[-40:]):
            return d
    return None


def clean_title(title: str) -> str:
    title = re.sub(r"\s+", " ", title or "").strip()
    title = re.sub(r"\s*\((?:pdf|docx|opens in (?:a )?new (?:tab|window))[^)]*\)", "", title, flags=re.I)
    title = re.sub(r"\s*[–—-]\s*(?:bidnet|demandstar|bonfire)\s*$", "", title, flags=re.I)
    title = re.sub(r"\s*[–—-]\s*due\s+[A-Za-z]+\.? \d{1,2},? \d{4}.*$", "", title, flags=re.I)
    title = re.sub(r"^(?:\.?pdf\s+)?\d{4}-\d{2}-\d{2}\s+", "", title, flags=re.I)
    title = re.sub(r"^(?:click here (?:for|to view)|view(?:\s+notice)?\s*,?|download|see)\s+(?:the\s+)?", "", title, flags=re.I)
    return title.strip(" -–—|:,")


def title_from_text(text: str) -> str:
    """'<heading> – <subject>' from the first solicitation heading in an official document."""
    lines = [ln.strip(" \u200b\t") for ln in text[:4000].splitlines()]
    lines = [ln for ln in lines if ln]
    for i, ln in enumerate(lines[:60]):
        if not SOLICITATION_HEADING_RX.match(ln):
            continue
        head = re.sub(r"\s+", " ", ln)[:120]
        subject = []
        for nxt in lines[i + 1:i + 6]:
            if re.fullmatch(r"(?i)for|to|of|the", nxt) or (nxt.endswith(":") and re.search(r"(?i)following|accepting|project", nxt)):
                continue
            nxt = re.sub(r"(?i)^project(?: name| title)?:\s*", "", nxt)
            if len(nxt) > 90 or re.match(r"(?i)(?:(?:the|this)\b.*\b(?:is|are|will|shall|hereby|invites?)\b|notice is|sealed|public notice)", nxt) or re.match(
                r"(?i)\d+\s.*\b(?:road|rd|street|st|avenue|ave|drive|dr|blvd|lane|ln|parkway|pkwy|highway|hwy)\.?$", nxt
            ):
                break
            if DATE_RX.search(nxt) or re.search(r"(?i)\b(no\.|number|#|due|issued?|date|page \d|\d{3}[-.)]\d{3}|pre-?bid|pre-?proposal|walk-?through|mandatory)", nxt) or len(subject) >= 2:
                break
            subject.append(nxt)
        if len(head) > 40 and not subject:
            return head
        if subject:
            return f"{head} – {' '.join(subject)}"[:200]
    m = re.search(r"(?i)(?:accepting|receive|invites?|soliciting|requesting) (?:sealed )?(?:bids|proposals|quotes|qualifications)"
                  r"(?: from [^.]{0,60}?)? for (?:the )?([^.;\n]{8,120}?)(?:[.;,\n]| at | until | located)", text[:3000])
    if not m:
        return ""
    subject = m.group(1).strip()
    return subject[0].upper() + subject[1:]


def fmt_date(d: Optional[date]) -> str:
    return d.strftime("%d/%m/%Y") if d else ""


def page_soup(html: str) -> BeautifulSoup:
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "nav", "header", "footer", "aside", "svg"]):
        if tag.name == "header" and tag.find("main"):
            continue
        tag.decompose()
    for form in soup("form"):
        # ASP.NET/DNN pages wrap the whole body in one <form>; drop only small (search/login) forms.
        if len(form.find_all("a", href=True)) >= 5:
            form.unwrap()
        else:
            form.decompose()
    return soup


def main_text(soup: BeautifulSoup) -> str:
    node = soup.find("main") or soup.find("article") or soup.find(id=re.compile("content", re.I)) or soup.body or soup
    return clean_text(node.get_text("\n", strip=True))


def title_from_url(url: str) -> str:
    name = unquote(urlparse(url).path.rstrip("/").split("/")[-1])
    name = re.sub(r"\.(?:pdf|docx)$", "", name, flags=re.I)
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
    posted = posted or find_posted_date(text, today)
    title = clean_title(title)
    if not title or GENERIC_TITLE_RX.match(title) or re.fullmatch(r"[\W\d_]+", title):
        title = title_from_text(text) or title
    reject = None
    if status and status.lower() not in ("open", "active"):
        reject = "closed"
    elif due and due < today:
        reject = "expired"
    elif NON_PROCUREMENT_RX.search(f"{title}\n{text[:1500]}") or re.search(
            r"(?i)tabu\w*|bid results|award(?:ed)? (?:notice|recommendation)|^minutes\b|(?:pre-?bid|pre-?proposal|pre-?submittal|board) (?:meeting )?minutes\b|meeting minutes\s*(?:$|[-–—:(])|"
            r"pre-?(?:bid|proposal) (?:presentation|slides)|\b(?:press|news) release\b|\b(?:announces?|releases?)\s+(?:(?:an?|the|new|its|their)\s+){0,2}(?:rfps?|rfqs?|ifbs?|bids?|requests?)\b", title):
        reject = "not_procurement"
    elif len(text) < MIN_DESCRIPTION_CHARS:
        reject = "needs_ocr" if description_source.startswith("pdf_") and len(text) < 50 else "no_description"
    elif not due:
        reject = "no_due_date"
    title = title[:300]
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
                    source = _pdf_source(pdf)
                    text = f"{text}\n\n{pdf}".strip() if text and text.lower() != "see attached" else pdf
                    break
        out.append(build_notice(
            row, native_id=native, title=f.get("Bid Title", ""), text=text, description_source=source,
            detail_url=detail_url, documents=info["documents"], today=today,
            due=_civicplus_date(f.get("Closing Date/Time", "")),
            posted=_civicplus_date(f.get("Publication Date/Time", "")), status=f.get("Status", ""),
        ))
    return out


def _pdf_row_context(a) -> Tuple[str, Optional[date], bool]:
    """Extract (title, fallback_due_date, is_closed) from a PDF link's immediate row/block."""
    parent = a.find_parent(["p", "li", "tr"])
    if not parent:
        return "", None, False
    row_text = re.sub(r"\s+", " ", parent.get_text(" ", strip=True))
    if len(row_text) > 400:
        return "", None, False
    if CLOSED_ROW_RX.search(row_text):
        return "", None, True
    row_title = ""
    for tag in parent.find_all(["strong", "b", "h3", "h4"]):
        cand = re.sub(r"\s+", " ", tag.get_text(" ", strip=True))
        if 6 <= len(cand) <= 120 and not GENERIC_ANCHOR_RX.match(cand) and not DATE_RX.search(cand):
            row_title = cand
            break
    row_due = None
    labeled_due = None
    prev_end = 0
    for dm in DATE_RX.finditer(row_text):
        before = row_text[max(prev_end, dm.start() - 35):dm.start()]
        prev_end = dm.end()
        if re.search(
            r"(?i)\b(?:issued|posted|dated|published|awarded|pre[\s-]?bid|site[\s-]?visit|walk[\s-]?through|"
            r"questions?|inquir(?:y|ies)|addend|start(?:s|ing)?|effective|commenc(?:e|es|ing))\b",
            before,
        ):
            continue
        parsed = parse_date(dm.group(1))
        if not parsed:
            continue
        if re.search(r"(?i)\b(?:due|clos(?:e|es|ing)|deadline|open(?:ing)?|until|submi(?:t|ssion)|received)\b", before):
            if labeled_due is None:
                labeled_due = parsed
        elif row_due is None:
            row_due = parsed
    row_due = labeled_due or row_due
    return row_title, row_due, False


def notice_links_with_context(
    html: str, page_url: str, today: Optional[date] = None
) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]], Dict[str, str], Dict[str, date]]:
    """(pdf_links, detail_links, pdf_row_titles, pdf_due_dates) extracted from a bids page."""
    soup = page_soup(html)
    host = urlparse(page_url).netloc.lower().replace("www.", "")
    pdfs: Dict[str, str] = {}
    pdf_row_titles: Dict[str, str] = {}
    pdf_due_dates: Dict[str, date] = {}
    details: Dict[str, str] = {}
    for a in soup.find_all("a", href=True):
        url = urljoin(page_url, a["href"]).split("#")[0]
        anchor = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        label = f"{anchor} {unquote(url)}"
        if not url.startswith("http") or _is_excluded_doc(anchor, url):
            continue
        is_pdf = re.search(r"\.(?:pdf|docx)($|\?)|/DocumentCenter/View/\d+", url, re.I)
        if is_pdf:
            row_title, row_due, is_closed = _pdf_row_context(a)
            if is_closed:
                continue
            if row_title and (not anchor or GENERIC_ANCHOR_RX.match(anchor)) and url not in pdf_row_titles:
                pdf_row_titles[url] = row_title
            if row_due and url not in pdf_due_dates:
                pdf_due_dates[url] = row_due
            best = pdfs.get(url, "")
            if not best or (GENERIC_ANCHOR_RX.match(best) and not GENERIC_ANCHOR_RX.match(anchor)) or (
                len(anchor) > len(best) and not GENERIC_ANCHOR_RX.match(anchor)
            ):
                pdfs[url] = anchor
        elif urlparse(url).netloc.lower().replace("www.", "") == host and url.rstrip("/") != page_url.rstrip("/"):
            if DETAIL_PATH_RX.search(urlparse(url).path) and LINK_KEYWORD_RX.search(label):
                details.setdefault(url, anchor)
    def _date_tier(url: str) -> int:
        due = pdf_due_dates.get(url)
        if due is None:
            return 1
        if today is not None and due < today:
            return 2
        return 0

    rank = lambda kv: (_date_tier(kv[0]), 0 if LINK_KEYWORD_RX.search(f"{kv[1]} {pdf_row_titles.get(kv[0], '')} {unquote(kv[0])}") else 1)
    return sorted(pdfs.items(), key=rank), list(details.items()), pdf_row_titles, pdf_due_dates


def notice_links(html: str, page_url: str) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
    """(pdf_links, detail_links) as (url, anchor) pairs from a bids page."""
    pdfs, details, _, _ = notice_links_with_context(html, page_url)
    return pdfs, details


def _anchor_title(anchor: str, url: str) -> str:
    if anchor and not GENERIC_ANCHOR_RX.match(anchor) and len(anchor) >= 6:
        return re.sub(r"^\d{1,2}-\d{1,2}-\d{4}\s+", "", anchor)
    return title_from_url(url)


def fetch_pdf_notices(row, pdf_links, page_url, fetcher, today, limit, skip_ids,
                      pdf_row_titles: Optional[Dict[str, str]] = None,
                      pdf_due_dates: Optional[Dict[str, date]] = None) -> List[Dict[str, Any]]:
    out = []
    pdf_row_titles = pdf_row_titles or {}
    pdf_due_dates = pdf_due_dates or {}
    for url, anchor in pdf_links[:limit]:
        if f"il-local:{row.get('Code', '')}:{url}" in skip_ids:
            continue
        text = fetcher.pdf_text(url)
        if text is None:
            continue
        title_hint = pdf_row_titles.get(url) or anchor
        if text and not BID_LANGUAGE_RX.search(text[:8000]) and not LINK_KEYWORD_RX.search(f"{title_hint} {unquote(url)}"):
            continue  # a PDF on the bids page that is not a solicitation
        row_due = pdf_due_dates.get(url)
        pdf_due = find_due_date(text, today, allow_yearless=not (row_due and row_due >= today))
        due = row_due if (row_due and row_due >= today and (not pdf_due or pdf_due < today)) else (pdf_due or row_due)
        title = _anchor_title(title_hint, url)
        doc_kind = "docx" if (isinstance(text, DocxText) or re.search(r"\.docx($|\?)", url, re.I)) else "pdf"
        out.append(build_notice(
            row, native_id=url, title=title, text=text, description_source=_pdf_source(text),
            detail_url=url, documents=[{"name": title, "url": url, "kind": doc_kind}],
            today=today, due=due,
        ))
    return out


def notice_from_html(row, html, url, fetcher, today, base_url: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """``url`` is the notice identity; links resolve against ``base_url`` (final URL after redirects)."""
    base_url = base_url or url
    soup = page_soup(html)
    headings = [h.get_text(" ", strip=True) for h in soup.find_all("h1")]
    h1 = headings[0] if headings else ""
    if GENERIC_TITLE_RX.match(h1):
        # e.g. "Bid Details" followed by "Contract No. ... - Request for Quote ..."; never an unrelated section heading.
        h1 = next((h for h in headings[1:] if LINK_KEYWORD_RX.search(h) and not GENERIC_TITLE_RX.match(h)), h1)
    og = soup.find("meta", property="og:title")
    title = h1 or (og.get("content") if og else "") or title_from_url(url)
    text = main_text(soup)
    if not BID_LANGUAGE_RX.search(f"{title}\n{headings[0] if headings else ''}\n{text}"):
        return None
    docs = [
        {
            "name": _anchor_title(a.get_text(" ", strip=True), urljoin(base_url, a["href"])),
            "url": urljoin(base_url, a["href"]),
            "kind": "docx" if re.search(r"\.docx($|\?)", a["href"], re.I) else "pdf",
        }
        for a in soup.find_all("a", href=True)
        if re.search(r"\.(?:pdf|docx)($|\?)|/DocumentCenter/View/\d+", a["href"], re.I)
        and not _is_excluded_doc(a.get_text(" ", strip=True), urljoin(base_url, a["href"]), context=title)
    ]
    source = "html_detail"
    if len(text) < MIN_DESCRIPTION_CHARS and docs:
        pdf = fetcher.pdf_text(docs[0]["url"])
        if pdf:
            text, source = f"{text}\n\n{pdf}".strip(), _pdf_source(pdf)
    return build_notice(row, native_id=url, title=title, text=text, description_source=source,
                        detail_url=url, documents=docs, today=today)


def fetch_source(row: Dict[str, str], fetcher: Fetcher, today: date,
                 skip_ids: Optional[set] = None, limit: int = MAX_NOTICES_PER_SOURCE) -> List[Dict[str, Any]]:
    """All notices (accepted and rejected) found for one registry row."""
    skip_ids = skip_ids or set()
    bids_url = row["bids_url"]
    if is_vcsearch(bids_url):
        return fetch_chicago(row, fetcher, today, skip_ids, build_notice, pdf_bytes_to_text,
                             partial_pdf_to_text=partial_pdf_text)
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
    pdfs, details, pdf_row_titles, pdf_due_dates = notice_links_with_context(html, final_url, today=today)
    notices = fetch_pdf_notices(row, pdfs, final_url, fetcher, today, limit, skip_ids,
                                pdf_row_titles=pdf_row_titles, pdf_due_dates=pdf_due_dates)
    for url, _ in details[:max(0, limit - len(notices))]:
        if f"il-local:{row.get('Code', '')}:{url}" in skip_ids:
            continue
        page = fetcher.html(url)
        notice = notice_from_html(row, page[0], url, fetcher, today, base_url=page[1]) if page else None
        if notice:
            notices.append(notice)
    if not notices and not pdfs and not details and is_single_notice_page(html):
        notice = notice_from_html(row, html, final_url, fetcher, today)
        if notice:
            notices.append(notice)
    if not notices and not pdfs and not details and getattr(fetcher, "playwright_fallback", False):
        rendered = fetcher.rendered_html(final_url)
        if rendered:
            r_html, r_url = rendered
            r_list_url = civicplus_list_url(r_url, r_html)
            if r_list_url:
                return fetch_civicplus(row, r_list_url, fetcher, today, limit, skip_ids)
            r_pdfs, r_details = notice_links(r_html, r_url)
            notices = fetch_pdf_notices(row, r_pdfs, r_url, fetcher, today, limit, skip_ids)
            for url, _ in r_details[:max(0, limit - len(notices))]:
                if f"il-local:{row.get('Code', '')}:{url}" in skip_ids:
                    continue
                page = fetcher.html(url)
                notice = notice_from_html(row, page[0], url, fetcher, today, base_url=page[1]) if page else None
                if notice:
                    notices.append(notice)
            if not notices and not r_pdfs and not r_details and is_single_notice_page(r_html):
                notice = notice_from_html(row, r_html, r_url, fetcher, today)
                if notice:
                    notices.append(notice)
    return notices


LISTING_TITLE_RX = re.compile(
    r"opportunit|bids?\s*(?:&|and|/|,)|^(?:open|current|active|public) (?:bids|solicitations)$|purchasing|procurement|"
    r"bid information|business|vendors?|solicitations$|^bids?$|^rfps?$|notices|^bid list",
    re.I,
)


def is_single_notice_page(html: str) -> bool:
    """A bids URL that is itself one solicitation, not a listing page with nothing linked."""
    soup = page_soup(html)
    h1 = soup.find("h1")
    title = h1.get_text(" ", strip=True) if h1 else ""
    if not title or LISTING_TITLE_RX.search(title):
        return False
    return bool(STRONG_DUE_RX.search(main_text(soup)))


# ---------------------------------------------------------------------------
# Quality gate + orchestration
# ---------------------------------------------------------------------------

def evaluate_source(row: Dict[str, str], notices: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Split a source's notices.

    Closed, expired and undated notices are skipped without counting against the
    source; the pass rate measures official text on the notices that are open.
    """
    current = [n for n in notices if n["reject"] not in ("expired", "closed", "no_due_date", "not_procurement")]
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
    return dedupe_across_sources(accepted), reports


def _canonical_url(url: str) -> str:
    p = urlparse(url or "")
    return f"{p.netloc.lower().removeprefix('www.')}{p.path.rstrip('/').lower()}?{p.query.lower()}"


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (title or "").lower())


def dedupe_across_sources(payloads: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One payload per solicitation when several registry units list the same notice.

    Same document/detail URL, or same title + due date + city, is the same notice;
    the copy whose listing page is on the document's own host wins.
    """
    def own_host(p):
        doc = urlparse(p.get("primary_document_url") or p.get("detail_url") or "").netloc.lower().removeprefix("www.")
        page = urlparse(p.get("bids_page_url") or "").netloc.lower().removeprefix("www.")
        return 0 if doc and doc == page else 1

    kept: List[Dict[str, Any]] = []
    seen: set = set()
    title_units: Dict[str, List[str]] = {}
    for p in sorted(payloads, key=own_host):
        # detail_url is the PDF itself for PDF notices; attachments are not identity
        # (shared insurance or spec PDFs appear on several bids).
        url_key = "u:" + _canonical_url(p.get("detail_url"))
        # Scope by the listing site, not the document host (CDNs serve many towns).
        host = urlparse(p.get("bids_page_url") or p.get("detail_url") or "").netloc.lower().removeprefix("www.")
        title_key = f"t:{_norm_title(p.get('title'))}|{p.get('due_date')}|{host}" if _norm_title(p.get("title")) else ""
        # Title matches only merge copies listed by different units; within one unit
        # two documents with the same title and deadline are kept as distinct bids.
        unit = (p.get("point_key") or "").split(":")[1:2]
        if url_key in seen or (title_key in title_units and title_units[title_key] != unit):
            continue
        seen.add(url_key)
        if title_key:
            title_units.setdefault(title_key, unit)
        kept.append(p)
    order = {id(p): i for i, p in enumerate(payloads)}
    return sorted(kept, key=lambda p: order[id(p)])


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


def fetch_new_local_payloads_for_rows(
    rows: List[Dict[str, str]],
    max_seconds: float,
    playwright_fallback: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], int]:
    """Run IL local extraction for an explicit list of registry rows (e.g. PNI radar leads)."""
    seen: set = set()
    unique_rows: List[Dict[str, str]] = []
    for r in rows:
        url = (r.get("bids_url") or "").strip()
        if not url:
            continue
        key = url.rstrip("/").lower()
        if key in seen:
            continue
        seen.add(key)
        unique_rows.append(r)
    if not unique_rows:
        return [], [], 0
    fetcher = Fetcher(playwright_fallback=playwright_fallback)
    accepted, reports = collect_local_candidates(unique_rows, fetcher=fetcher, max_seconds=max_seconds)
    if accepted:
        from ingest_approval import pending_point_due_dates
        from sam_gov_sync import COLLECTION_NAME, _get_qdrant_client, collapse_solicitation_versions
        accepted = collapse_solicitation_versions(accepted)
        client = _get_qdrant_client()
        if client:
            stored = existing_due_dates(client, [p["point_key"] for p in accepted], COLLECTION_NAME)
            accepted = drop_unchanged(accepted, stored)
        if accepted:
            pending = pending_point_due_dates()
            if pending:
                accepted = [p for p in accepted if p["due_date"] not in pending.get(p["point_key"], ())]
    return accepted, reports, len(reports)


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
