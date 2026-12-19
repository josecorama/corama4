"""Public Notice Illinois bid/RFP collector (async Playwright, public quick search only).

Collects the public result list for a few exact phrases over the last N days. Detail pages are gated by a
reCAPTCHA; the scraper never solves or bypasses it. When a detail page shows the challenge, the notice keeps
the public list metadata and is marked ``captcha_required``.
"""
import argparse
import asyncio
import csv
import json
import logging
import os
import random
import re
from datetime import date, timedelta
from typing import Dict, List, Optional

from playwright.async_api import Page, async_playwright

from .models import PublicNotice
from .parser import (GRID_ID, Registry, _official, current_page, detail_requires_captcha, extract_issuing_entity, parse_detail_text,
                     parse_results, total_pages)

log = logging.getLogger("public_notice_illinois")

HOME_URL = "https://www.publicnoticeillinois.com/"
KEYWORDS = ["Invitation to Bid", "Request for Proposals", "Sealed Bids"]
P = "#ctl00_ContentPlaceHolder1_as1_"
NEXT_BTN = "input[id$='GridView1_ctl01_btnNext']"
UA_SUFFIX = " CORAMA-bids/1.0 (+https://corama.ai)"
NAV_TIMEOUT_MS = 60_000
MAX_PAGES = 30
RETRIES = 3


async def polite_delay(lo: float = 2.0, hi: float = 5.0) -> None:
    await asyncio.sleep(random.uniform(lo, hi))


async def with_retries(fn, what: str):
    for attempt in range(1, RETRIES + 1):
        try:
            return await fn()
        except Exception as exc:  # Playwright timeouts, navigation and network errors
            if attempt == RETRIES:
                raise
            wait = 5 * attempt
            log.warning("%s failed (%s), retry %d/%d in %ds", what, exc, attempt, RETRIES - 1, wait)
            await asyncio.sleep(wait)


async def run_search(page: Page, keyword: str, start: date, end: date) -> str:
    await page.goto(HOME_URL, wait_until="networkidle", timeout=NAV_TIMEOUT_MS)
    await page.fill(P + "txtSearch", keyword)
    await page.click(f"label[for='{P[1:]}rdoType_2']")  # Exact Phrase
    await page.eval_on_selector(P + "rbRange", "e => { e.checked = true }")
    await page.eval_on_selector(P + "txtDateFrom", "(e, v) => { e.value = v }", f"{start.month}/{start.day}/{start.year}")
    await page.eval_on_selector(P + "txtDateTo", "(e, v) => { e.value = v }", f"{end.month}/{end.day}/{end.year}")
    await page.click(P + "btnGo")
    await page.wait_for_load_state("networkidle", timeout=NAV_TIMEOUT_MS)
    # The first search of a fresh session sometimes lands back on the form; raising lets with_retries search again.
    await page.wait_for_function(
        "id => document.getElementById(id) || /no (records|results|notices)/i.test(document.body.innerText)",
        arg=GRID_ID, timeout=20_000)
    return await page.content()


async def next_page(page: Page, current: int) -> str:
    await page.click(NEXT_BTN)
    await page.wait_for_function(
        "n => { const e = document.querySelector(\"[id$='GridView1_ctl01_lblCurrentPage']\");"
        " return e && Number(e.textContent.trim()) > n; }", arg=current, timeout=NAV_TIMEOUT_MS)
    return await page.content()


async def collect_keyword(page: Page, keyword: str, start: date, end: date) -> List[Dict]:
    html = await with_retries(lambda: run_search(page, keyword, start, end), f"search '{keyword}'")
    pages = min(total_pages(html), MAX_PAGES)
    items = parse_results(html, page.url)
    log.info("'%s': %d page(s)", keyword, pages)
    while current_page(html) < pages:
        await polite_delay()
        cur = current_page(html)
        html = await with_retries(lambda: next_page(page, cur), f"'{keyword}' page {cur + 1}")
        items += parse_results(html, page.url)
    return items


async def read_detail(context, url: str) -> Optional[str]:
    """Full text, or None when the detail page is gated by the challenge."""
    page = await context.new_page()
    try:
        await page.goto(url, wait_until="networkidle", timeout=NAV_TIMEOUT_MS)
        html = await page.content()
        return None if detail_requires_captcha(html) else parse_detail_text(html)
    finally:
        await page.close()


async def scrape(days: int = 7, keywords: List[str] = KEYWORDS, registry: Optional[Registry] = None,
                 today: Optional[date] = None) -> List[PublicNotice]:
    end = today or date.today()
    start = end - timedelta(days=days)
    found: Dict[str, PublicNotice] = {}
    by_text: Dict[str, PublicNotice] = {}  # one notice is often reprinted by several newspapers under new IDs
    seen_ids: Dict[str, PublicNotice] = {}
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        probe = await browser.new_page()
        ua = await probe.evaluate("navigator.userAgent")
        await probe.close()
        context = await browser.new_context(user_agent=ua.replace("HeadlessChrome", "Chrome") + UA_SUFFIX)
        page = await context.new_page()
        for kw in keywords:
            try:
                items = await collect_keyword(page, kw, start, end)
            except Exception as exc:
                log.error("search '%s' failed: %s", kw, exc)
                continue
            for it in items:
                if not it["notice_id"]:
                    continue
                text_key = re.sub(r"\W+", " ", it["snippet"].lower()).strip()
                prev = seen_ids.get(it["notice_id"]) or by_text.get(text_key)
                if prev:
                    if kw not in prev.keywords:
                        prev.keywords.append(kw)
                    if it["notice_id"] not in seen_ids:
                        prev.also_published.append({k: it[k] for k in ("notice_id", "newspaper", "detail_url")})
                        seen_ids[it["notice_id"]] = prev
                    continue
                entity, kind = extract_issuing_entity(it["title"], it["snippet"])
                match = registry.match(entity, kind) if registry else None
                found[it["notice_id"]] = PublicNotice(
                    **it, keywords=[kw], issuing_entity=entity, entity_type=kind,
                    registry_code=(match or {}).get("Code", ""),
                    official_website=_official((match or {}).get("website", "")),
                    official_bids_url=_official((match or {}).get("bids_url", "")),
                )
                seen_ids[it["notice_id"]] = by_text[text_key] = found[it["notice_id"]]
            await polite_delay()
        gated = False
        for notice in found.values():
            if gated:
                notice.captcha_required = True
                continue
            await polite_delay()
            try:
                text = await with_retries(lambda: read_detail(context, notice.detail_url), f"detail {notice.notice_id}")
            except Exception as exc:
                log.warning("detail %s failed: %s", notice.notice_id, exc)
                text = None
            if text is None:
                # Same challenge on every detail page: stop requesting them and keep list metadata only.
                gated = notice.captcha_required = True
            else:
                notice.full_text = text
        await browser.close()
    return list(found.values())


def csv_safe(value):
    """Publisher text opened in a spreadsheet must not run as a formula."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def write_outputs(notices: List[PublicNotice], out_dir: str) -> None:
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "public_notices.jsonl"), "w", encoding="utf-8") as fh:
        for n in notices:
            fh.write(n.model_dump_json() + "\n")
    fields = list(PublicNotice.model_fields)
    with open(os.path.join(out_dir, "public_notices.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for n in notices:
            row = json.loads(n.model_dump_json())
            row["keywords"] = "; ".join(row["keywords"])
            row["also_published"] = "; ".join(f"{a['newspaper']} ({a['notice_id']})" for a in row["also_published"])
            w.writerow({k: csv_safe(v) for k, v in row.items()})


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--registry", help="Illinois unit registry CSV (Code, UnitName, Description, website, bids_url)")
    ap.add_argument("--out", default="pni_output")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    registry = Registry.from_csv(args.registry) if args.registry else None
    notices = asyncio.run(scrape(days=args.days, registry=registry))
    if not notices:  # keep the previous files rather than replacing them with an empty run
        log.error("no notices collected; %s left unchanged", args.out)
        raise SystemExit(1)
    write_outputs(notices, args.out)
    log.info("%d unique notices (%d captcha_required, %d matched to registry) -> %s", len(notices),
             sum(n.captcha_required for n in notices), sum(bool(n.registry_code) for n in notices), args.out)


if __name__ == "__main__":
    main()
