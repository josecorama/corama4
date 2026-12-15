"""Illinois ingest worker: BidBuy, Illinois local sites (incl. City of Chicago) and Public Notice Illinois leads.

Runs as its own Render Docker worker (Dockerfile.ingest installs Tesseract for scanned PDFs and Chromium for
Chicago and Public Notice Illinois), once a day at INGEST_WORKER_HOUR_UTC. Contracts only go through propose
mode (approval email, nothing written to Qdrant until approved). Public Notice Illinois leads are never
proposed: they are uploaded as a CSV to Firebase Storage and summarised by email for review.
SAM.gov stays on proposal_worker.py.
"""

import asyncio
import logging
import os
import shutil
import signal
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Callable, Dict, List, Optional, Tuple

from daily_ingest import (
    DEFAULT_BASE_URL,
    DEFAULT_DIGEST_EMAIL,
    run_propose,
    run_propose_local,
    run_propose_local_rows,
    send_mail,
)
from ingest_approval import _ensure_firebase

log = logging.getLogger("ingest_worker")

HOUR_UTC = int(os.getenv("INGEST_WORKER_HOUR_UTC", "7"))
STATE_PATH = "system/il_ingest"
CHECK_INTERVAL = 60
LEADS_PREFIX = "ingest_leads/public_notice_illinois"
WORKER_ID = f"ingest-{uuid.uuid4().hex[:8]}"

_stop = False


def _enabled(name: str) -> bool:
    return os.getenv(name, "true").lower() == "true"


def _recipients() -> List[str]:
    return [e.strip() for e in os.getenv("INGEST_DIGEST_EMAIL", DEFAULT_DIGEST_EMAIL).split(",") if e.strip()]


def is_due(state: Dict, now: datetime, hour_utc: int = HOUR_UTC) -> bool:
    return now.hour >= hour_utc and state.get("last_run_date") != now.strftime("%Y-%m-%d")


def upload_leads(csv_path: str, day: str) -> Optional[str]:
    """Upload the leads CSV to Firebase Storage; returns a 7-day signed link, or None."""
    try:
        from firebase_admin import storage
        blob = storage.bucket().blob(f"{LEADS_PREFIX}/{day}.csv")
        blob.upload_from_filename(csv_path, content_type="text/csv")
        return blob.generate_signed_url(expiration=timedelta(days=7))
    except Exception as exc:
        log.warning("[PNI] Could not upload leads CSV: %s", exc)
        return None


def leads_html(notices, csv_url: Optional[str]) -> str:
    with_bids = [n for n in notices if n.official_bids_url]
    rows = "".join(
        f"<tr><td>{escape(n.title)}</td><td>{escape(n.issuing_entity)}</td>"
        f"<td>{n.publication_date or ''}</td><td><a href=\"{escape(n.official_bids_url)}\">official bids page</a></td></tr>"
        for n in with_bids
    )
    link = f"<p><a href=\"{escape(csv_url)}\">Download all {len(notices)} leads (CSV, link valid 7 days)</a></p>" if csv_url else ""
    return (
        "<html><body><h2>Public Notice Illinois leads (not ingested)</h2>"
        f"<p>{len(notices)} notices from the last days; full text is behind reCAPTCHA, so these are leads only. "
        f"{len(with_bids)} have the issuing unit's official bids page.</p>{link}"
        "<table border=\"1\" cellpadding=\"4\" cellspacing=\"0\"><tr><th>Title</th><th>Unit</th><th>Published</th>"
        f"<th>Link</th></tr>{rows}</table></body></html>"
    )


def pni_radar_rows(notices, registry_path: Optional[str] = None) -> List[Dict[str, str]]:
    """Resolve PNI leads that carry an official bids page into deduplicated il_local_sync rows."""
    from urllib.parse import urlparse
    from il_local_sync import load_registry

    by_code: Dict[str, Dict[str, str]] = {}
    by_url: Dict[str, Dict[str, str]] = {}
    if registry_path and os.path.exists(registry_path):
        for row in load_registry(registry_path):
            code = (row.get("Code") or "").strip()
            url = (row.get("bids_url") or "").strip().rstrip("/").lower()
            if code:
                by_code[code] = row
            if url:
                by_url[url] = row

    seen_urls: set = set()
    rows: List[Dict[str, str]] = []
    for n in notices:
        raw_url = (getattr(n, "official_bids_url", None) or "").strip()
        if not raw_url:
            continue
        norm_url = raw_url.rstrip("/").lower()
        if norm_url in seen_urls:
            continue
        seen_urls.add(norm_url)
        code = (getattr(n, "registry_code", None) or "").strip()
        matched = by_code.get(code) or by_url.get(norm_url)
        if matched:
            rows.append(matched)
        else:
            host = urlparse(raw_url).netloc or "unknown"
            rows.append({
                "Code": code or f"PNI-{host}",
                "UnitName": (getattr(n, "issuing_entity", None) or host).strip(),
                "Description": "",
                "bids_url": raw_url,
            })
    return rows


def run_pni_leads(
    recipients: List[str],
    send_email: bool,
    day: str,
    base_url: Optional[str] = None,
) -> int:
    from public_notice_illinois.parser import Registry
    from public_notice_illinois.scraper import scrape, write_outputs

    path = os.getenv("IL_LOCAL_SOURCES_CSV")
    registry = Registry.from_csv(path) if path and os.path.exists(path) else None
    notices = asyncio.run(scrape(days=int(os.getenv("PNI_DAYS", "7")), registry=registry))
    log.info("[PNI] %d leads (%d matched to registry)", len(notices), sum(bool(n.registry_code) for n in notices))
    if not notices:
        return 0
    with tempfile.TemporaryDirectory() as out:
        write_outputs(notices, out)
        csv_url = upload_leads(os.path.join(out, "public_notices.csv"), day)
    if send_email:
        send_mail(recipients, f"Corama: {len(notices)} Public Notice Illinois leads ({day})", leads_html(notices, csv_url))
    if _enabled("PNI_RADAR_INGEST_ENABLED") and _enabled("IL_LOCAL_INGEST_ENABLED"):
        radar_rows = pni_radar_rows(notices, path)
        if radar_rows:
            log.info("[PNI] Radar triggered il_local_sync for %d official bids pages", len(radar_rows))
            return run_propose_local_rows(
                radar_rows,
                recipients,
                base_url or os.getenv("APP_BASE_URL", DEFAULT_BASE_URL),
                send_email,
                label="PNI radar",
                playwright_fallback=_enabled("PNI_RADAR_PLAYWRIGHT"),
            )
    return 0


def steps(day: str) -> List[Tuple[str, Callable[[], int]]]:
    recipients, base_url = _recipients(), os.getenv("APP_BASE_URL", DEFAULT_BASE_URL)
    send_email = _enabled("INGEST_SEND_EMAIL")
    out: List[Tuple[str, Callable[[], int]]] = []
    if _enabled("BIDBUY_INGEST_ENABLED"):
        limit = int(os.getenv("INGEST_LIMIT", "800"))
        out.append(("bidbuy", lambda: run_propose(limit, [], recipients, base_url, send_email, sources=("bidbuy",))))
    if _enabled("IL_LOCAL_INGEST_ENABLED"):
        out.append(("il_local", lambda: run_propose_local(recipients, base_url, send_email)))
    if _enabled("PNI_LEADS_ENABLED"):
        out.append(("pni_leads", lambda: run_pni_leads(recipients, send_email, day)))
    return out


def _record(ref, data: Dict) -> None:
    """Progress is informational; a failed write must not stop the remaining sources."""
    try:
        ref.update(data)
    except Exception as exc:
        log.warning("[IL_INGEST] Could not record progress: %s", exc)


def run_once(db, now: Optional[datetime] = None) -> bool:
    """Run today's Illinois ingest if it is due; each source runs even if an earlier one fails."""
    now = now or datetime.now(timezone.utc)
    ref = db.reference(STATE_PATH)
    if not is_due(ref.get() or {}, now):
        return False
    day = now.strftime("%Y-%m-%d")
    # Claim the day first so a second instance doesn't run it again
    ref.update({"last_run_date": day, "started_at": now.isoformat(), "worker_id": WORKER_ID, "steps": {}})
    results: Dict[str, str] = {}
    for name, fn in steps(day):
        log.info("[IL_INGEST] %s: starting", name)
        try:
            rc = fn()
            results[name] = "ok" if rc == 0 else f"exit_{rc}"
        except Exception as exc:
            log.error("[IL_INGEST] %s failed: %s", name, exc, exc_info=True)
            results[name] = f"error: {exc}"
        _record(ref, {"steps": results})
    _record(ref, {"finished_at": datetime.now(timezone.utc).isoformat()})
    log.info("[IL_INGEST] Finished %s: %s", day, results)
    return True


def _handle_signal(signum, frame):
    global _stop
    log.info("Received signal %s, stopping after the current step", signum)
    _stop = True


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    log.info("Starting %s (daily at %02d:00 UTC); tesseract=%s, registry=%s", WORKER_ID, HOUR_UTC,
             shutil.which("tesseract") or "missing", os.getenv("IL_LOCAL_SOURCES_CSV") or "default")
    if not _ensure_firebase():
        raise SystemExit("Firebase is not configured")
    from firebase_admin import db

    while not _stop:
        try:
            run_once(db)
        except Exception as exc:
            log.warning("[IL_INGEST] Scheduler check failed (non-fatal): %s", exc)
        for _ in range(CHECK_INTERVAL):
            if _stop:
                break
            time.sleep(1)


if __name__ == "__main__":
    main()
