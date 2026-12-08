"""HTML parsing for Public Notice Illinois result lists and detail pages, plus registry matching."""
import csv
import re
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup

GRID_ID = "ctl00_ContentPlaceHolder1_WSExtendedGridNP1_GridView1"
CAPTCHA_RX = re.compile(r"(?i)you must complete the challenge|g-recaptcha|recaptcha/api")
_ONCLICK_URL_RX = re.compile(r"location\.href='([^']+)'")
_TRAILER_RX = re.compile(r"\s*click 'view' to open the full text\.?\s*$", re.I)


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _pub_date(raw: str) -> Optional[date]:
    try:
        return datetime.strptime(_clean(raw), "%A, %B %d, %Y").date()
    except ValueError:
        return None


def total_pages(html: str) -> int:
    m = re.search(r"of\s+(\d+)\s+Pages?", BeautifulSoup(html, "lxml").get_text(" "))
    return int(m.group(1)) if m else 1


def current_page(html: str) -> int:
    el = BeautifulSoup(html, "lxml").find(id=re.compile(r"GridView1_ctl\d+_lblCurrentPage$"))
    return int(el.get_text(strip=True)) if el and el.get_text(strip=True).isdigit() else 1


def parse_results(html: str, base_url: str) -> List[Dict]:
    """One dict per result row: id, title, newspaper, date, city, county, snippet, detail URL."""
    soup = BeautifulSoup(html, "lxml")
    grid = soup.find(id=GRID_ID)
    out: List[Dict] = []
    if not grid:
        return out
    for nested in grid.find_all("table", class_="nested"):
        btn = nested.find("input", id=re.compile(r"btnView2$"))
        pk = nested.find("input", id=re.compile(r"hdnPKValue$"))
        info = nested.find("td", class_="info")
        rows = nested.find_all("tr")
        if not (btn and pk and info and len(rows) >= 2):
            continue
        m = _ONCLICK_URL_RX.search(btn.get("onclick", ""))
        href = urljoin(base_url, m.group(1)) if m else ""
        left, right = info.find("div", class_="left"), info.find("div", class_="right")
        strong = left.find("strong") if left else None
        newspaper = _clean(strong.get_text()) if strong else ""
        left_lines = [l for l in (left.get_text("\n", strip=True).split("\n") if left else []) if l]
        pub = _pub_date(left_lines[-1]) if left_lines else None
        loc = {}
        for line in (right.get_text("\n", strip=True).split("\n") if right else []):
            k, _, v = line.partition(":")
            loc[k.strip().lower()] = v.strip()
        snippet_td = rows[1].find("td")
        raw = snippet_td.get_text("\n", strip=False) if snippet_td else ""
        raw = _TRAILER_RX.sub("", raw.strip())
        lines = [_clean(l) for l in raw.split("\n") if _clean(l)]
        title = " ".join(lines[:2]) if lines and len(lines[0]) < 40 and len(lines) > 1 else (lines[0] if lines else "")
        out.append({
            "notice_id": pk.get("value", "") or (parse_qs(urlparse(href).query).get("ID") or [""])[0],
            "title": _clean(title)[:300],
            "newspaper": newspaper,
            "publication_date": pub,
            "city": loc.get("city", ""),
            "county": loc.get("county", ""),
            "snippet": _clean(" ".join(lines)),
            "detail_url": href,
        })
    return out


def detail_requires_captcha(html: str) -> bool:
    return bool(CAPTCHA_RX.search(html))


def parse_detail_text(html: str) -> str:
    """Full notice text when the detail page is not gated (never the case observed so far)."""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "nav", "header", "footer"]):
        tag.decompose()
    el = soup.find(id=re.compile(r"(?i)lblContent|lblNotice|pnlContent|divContent"))
    return _clean((el or soup.body or soup).get_text(" "))


# --- issuing entity ---------------------------------------------------------------------------

_NAME_WORD = r"(?:(?-i:[A-Z][A-Za-z.'\-]*)|(?-i:in|the)\b)"  # lowercase in/the for "Lake in the Hills"
_SUFFIX_TYPES = [
    (r"Community Unit School District|Community High School District|Community Consolidated School District|"
     r"Consolidated School District|Unit School District|High School District|Elementary School District|"
     r"School District|C\.?U\.?S\.?D\.?|C\.?H\.?S\.?D\.?|C\.?C\.?S\.?D\.?", "School District"),
    (r"Park District", "Park District"),
    (r"Fire Protection District", "Fire Protection District"),
    (r"(?:Public )?Library District", "Public Library District"),
    (r"Public Library", "Library"),
    (r"Sanitary District|Water Reclamation District", "Sanitary District"),
    (r"Housing Authority", "Housing Authority"),
    (r"Community College(?: District)?", "Community College"),
    (r"Forest Preserve District", "Forest Preserve District"),
    (r"(?:Sanitation|Transit|Airport|Water|Port) Authority|Joint Agreement|Special Education Cooperative|"
     r"Mass Transit District|Public Water District|Water Commission", "Other"),
    (r"Township", "Township"),
    (r"County", "County"),
]
_PREFIX_RX = re.compile(r"\b(City|Village|Town|County|Township)\s+of\s+(?:the\s+)?((?:" + _NAME_WORD + r"\s*){1,4})", re.I)
_CITY_HALL_RX = re.compile(r"\bCity Hall\b[^.]{0,80}?,\s*([A-Z][A-Za-z.'\-]*(?:\s+[A-Z][A-Za-z.'\-]*){0,2}),\s*(?:Illinois|IL)\b")
_STOP_WORDS = {"THE", "OF", "AND", "FOR", "BY", "NOTICE", "INVITATION", "TO", "BID", "BIDS", "REQUEST",
               "PROPOSALS", "SEALED", "PUBLIC", "LEGAL", "ADVERTISEMENT", "PROJECT", "BOARD", "EDUCATION",
               "RECEIVE", "QUALIFICATIONS", "INVITES", "SEEKS", "IS", "ARE", "HEREBY", "REQUESTS",
               "ACCEPTING", "PROPOSAL", "QUOTES", "QUOTE", "RFP", "RFQ", "IFB", "SEEKING", "GENERAL", "CONTRACTORS",
               "VENDORS", "ATTENTION", "ALL", "ARTICLE", "GIVEN", "THAT", "SALE", "VEHICLE", "BIDDERS", "ANNOUNCEMENT",
               "CONSTRUCTION", "NOTICES", "DELINQUENT", "PROPERTIES", "RENOVATIONS", "INTERIOR", "AD", "AT", "IN", "ON", "FROM", "OFFICE", "SERVICES", "ILLINOIS", "IL"}


def _join_in_the(words: List[str]) -> List[str]:
    """Keep a trailing "X IN THE Y" as one name word ("Lake in the Hills"); a mid-run "in the" is a location
    phrase ("Improvements in the Fox Lake ...") and stays a stop."""
    out: List[str] = []
    i = 0
    while i < len(words):
        if (out and i + 3 == len(words) and words[i].upper() == "IN" and words[i + 1].upper() == "THE"
                and out[-1].upper().strip(".,:;") not in _STOP_WORDS
                and words[i + 2].upper().strip(".,:;") not in _STOP_WORDS):
            out[-1] = " ".join([out[-1], words[i], words[i + 1], words[i + 2]])
            i += 3
        else:
            out.append(words[i])
            i += 1
    return out


def _after_last_stop(words: List[str]) -> List[str]:
    words = _join_in_the(words)
    for i in range(len(words) - 1, -1, -1):
        if words[i].upper().strip(".,:;") in _STOP_WORDS:
            return words[i + 1:]
    return words


def _until_stop(words: List[str]) -> List[str]:
    words = _join_in_the(words)
    out = []
    for w in words:
        if w.upper().strip(".,:;") in _STOP_WORDS:
            break
        out.append(w)
    return out


def extract_issuing_entity(title: str, snippet: str) -> Tuple[str, str]:
    """(entity name as written, registry-style type) from the public title/excerpt; ('', '') if unclear.

    Picks the earliest mention; a mention inside a longer one ("Macoupin County" in "Macoupin County Housing
    Authority") loses to the longer one.
    """
    text = _clean(f"{title}. {snippet}").replace("?", " ")
    cands: List[Tuple[int, int, str, str]] = []
    for m in _PREFIX_RX.finditer(text):
        words = _until_stop(m.group(2).split())
        if words:
            kind = {"Town": "Village"}.get(m.group(1).title(), m.group(1).title())
            cands.append((m.start(), m.end(), f"{m.group(1).title()} of {' '.join(words)}", kind))
    for rx, kind in _SUFFIX_TYPES:
        pat = r"((?:" + _NAME_WORD + r"\s+){0,5})(" + rx + r")\b((?:\s+(?:No\.?|Number|#))?\s*[A-Z]?-?\d{1,4}[A-Z]?\b)?"
        for m in re.finditer(pat, text, re.I):
            words = _after_last_stop(re.split(r"[.,;:]\s", " " + m.group(1))[-1].split())
            if not words and not (kind == "School District" and m.group(3)):
                continue
            num = m.group(3) if kind == "School District" else ""
            entity = _clean(f"{' '.join(words)} {m.group(2)}{num or ''}")
            start = m.start(1) + m.group(1).find(words[0]) if words else m.start(2)
            cands.append((start, m.end(), entity, kind))
    cands = [c for c in cands if not any(o is not c and o[0] <= c[0] and o[1] >= c[1] and o[1] - o[0] > c[1] - c[0]
                                         for o in cands)]
    if cands:
        best = min(cands, key=lambda c: (c[0], -c[1]))
        name = re.sub(r"^\S+-\s+", "", best[2])                      # "Bid- Midwest Central CUSD"
        name = re.sub(r"(?:\s+[A-Z])+$|[\s.,;:\-]+$", "", name)      # "Johnston City I I", "LANARK."
        return name, best[3]
    m = _CITY_HALL_RX.search(text)
    return (f"City of {m.group(1)}", "City") if m else ("", "")


def _norm(s: str) -> str:
    s = re.sub(r"\(.*?\)", " ", s.upper())
    s = re.sub(r"\b(SAINT)\b", "ST", s)
    s = re.sub(r"[^A-Z0-9 ]", " ", s.replace("MT.", "MOUNT").replace("MT ", "MOUNT ").replace("ST.", "ST"))
    return re.sub(r"\b([A-Z]) (\d)", r"\1\2", _clean(s))


def _official(url: str) -> str:
    return "" if "publicnoticeillinois.com" in (url or "") else (url or "")


class Registry:
    """Lookup of Illinois units (Comptroller registry CSV) by name and type."""

    def __init__(self, rows: List[Dict[str, str]]):
        self.rows = rows
        self._by_key: Dict[Tuple[str, str], List[Dict[str, str]]] = {}
        for r in rows:
            self._by_key.setdefault((r.get("Description", ""), _norm(r.get("UnitName", ""))), []).append(r)

    @classmethod
    def from_csv(cls, path: str) -> "Registry":
        with open(path, newline="", encoding="utf-8") as fh:
            return cls(list(csv.DictReader(fh)))

    def match(self, entity: str, kind: str) -> Optional[Dict[str, str]]:
        if not entity:
            return None
        if kind == "School District":
            num = re.findall(r"\b([A-Z]?\d{1,4}[A-Z]?)\b", _norm(entity))
            if not num:
                return None
            head = _norm(entity).split()[0]
            hits = [r for r in self.rows if r.get("Description") == "School District"
                    and num[-1] in _norm(r.get("UnitName", "")).split()
                    and head in _norm(r.get("UnitName", "")) + " " + _norm(r.get("City", ""))]
            return hits[0] if len(hits) == 1 else None
        name = re.sub(r"^(?:CITY|VILLAGE|TOWN|COUNTY|TOWNSHIP) OF ", "", _norm(entity))
        name = re.sub(r" (?:PARK DISTRICT|FIRE PROTECTION DISTRICT|PUBLIC LIBRARY DISTRICT|LIBRARY DISTRICT|"
                      r"SANITARY DISTRICT|WATER RECLAMATION DISTRICT|HOUSING AUTHORITY|COMMUNITY COLLEGE(?: DISTRICT)?|"
                      r"FOREST PRESERVE DISTRICT|TOWNSHIP|COUNTY)(?: \d+)?$", "", name)
        kinds = ("City", "Village", "Town") if kind in ("City", "Village") else (kind,)
        words = name.split()
        for n in range(len(words), 0, -1):  # "City of Kankakee Neighborhood ..." -> Kankakee
            hits = [r for k in kinds for r in self._by_key.get((k, " ".join(words[:n])), [])]
            if hits:
                return hits[0] if len(hits) == 1 else None
        return None
