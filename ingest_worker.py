"""Illinois ingest worker: BidBuy, Illinois local sites (incl. City of Chicago) and Public Notice Illinois leads.

Runs as its own Render Docker worker (Dockerfile.ingest installs Tesseract for scanned PDFs and Chromium for
Chicago and Public Notice Illinois), once a day at INGEST_WORKER_HOUR_UTC. Contracts only go through propose
mode (approval email, nothing written to Qdrant until approved). Public Notice Illinois leads are never
proposed: they are uploaded as a CSV to Firebase Storage and summarised by email for review.
SAM.gov stays on proposal_worker.py.
"""

import asyncio
import gc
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

from daily_ingest import DEFAULT_BASE_URL, DEFAULT_DIGEST_EMAIL, run_propose, run_propose_local, send_mail
from ingest_approval import _ensure_firebase

log = logging.getLogger("ingest_worker")

HOUR_UTC = int(os.getenv("INGEST_WORKER_HOUR_UTC", "7"))
DEFAULT_LOCAL_BATCH_HOURS = "7,12,17,22"
RUNNING_STALE_SECONDS = int(float(os.getenv("IL_LOCAL_MAX_SECONDS", "2400"))) + 600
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


def local_batch_hours(raw: Optional[str] = None) -> List[int]:
    """UTC hours for staggered Illinois local-source batches (e.g. '7,12,17,22')."""
    text = os.getenv("IL_LOCAL_BATCH_HOURS_UTC", DEFAULT_LOCAL_BATCH_HOURS) if raw is None else raw
    parsed: List[int] = []
    for part in str(text).split(","):
        part = part.strip()
        if not part:
            continue
        try:
            h = int(part)
        except ValueError:
            continue
        if 0 <= h <= 23 and h not in parsed:
            parsed.append(h)
    return sorted(parsed) or [HOUR_UTC]


def _batch_key(idx: int) -> str:
    # Non-numeric key prevents Firebase RTDB from coercing the map into a JSON array.
    return f"b{idx}"


def _done_map(raw) -> Dict[str, str]:
    """Normalize Firebase RTDB ``done`` state (dict or legacy list) to ``{b<idx>: status}``."""
    if isinstance(raw, dict):
        return {
            (k if str(k).startswith("b") else f"b{k}"): str(v)
            for k, v in raw.items()
            if v is not None
        }
    if isinstance(raw, list):
        return {f"b{i}": str(v) for i, v in enumerate(raw) if v is not None}
    return {}


def _is_batch_done_or_active(status: Optional[str], now: datetime, stale_seconds: int = RUNNING_STALE_SECONDS) -> bool:
    """Return True if a batch finished or is actively running within ``stale_seconds``."""
    if not status:
        return False
    if status == "running":
        return False
    if status.startswith("running:"):
        try:
            started_ts = int(status.split(":", 1)[1])
        except ValueError:
            return False
        return (now.timestamp() - started_ts) < stale_seconds
    return True


def next_due_local_batch(state: Dict, now: datetime, hours: Optional[List[int]] = None) -> Optional[int]:
    """Return the next 0-based IL local batch index due at ``now``, or None."""
    hours = hours if hours is not None else local_batch_hours()
    if len(hours) <= 1:
        return None
    day = now.strftime("%Y-%m-%d")
    batches = state.get("il_local_batches") or {}
    done = _done_map(batches.get("done")) if batches.get("date") == day else {}
    for idx, hour in enumerate(hours):
        if now.hour >= hour and not _is_batch_done_or_active(done.get(_batch_key(idx)), now):
            return idx
    return None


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


def run_pni_leads(recipients: List[str], send_email: bool, day: str) -> int:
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
    return 0


def steps(day: str) -> List[Tuple[str, Callable[[], int]]]:
    recipients, base_url = _recipients(), os.getenv("APP_BASE_URL", DEFAULT_BASE_URL)
    send_email = _enabled("INGEST_SEND_EMAIL")
    out: List[Tuple[str, Callable[[], int]]] = []
    if _enabled("BIDBUY_INGEST_ENABLED"):
        limit = int(os.getenv("INGEST_LIMIT", "800"))
        out.append(("bidbuy", lambda: run_propose(limit, [], recipients, base_url, send_email, sources=("bidbuy",))))
    if _enabled("IL_LOCAL_INGEST_ENABLED"):
        hours = local_batch_hours()
        if len(hours) > 1:
            total = len(hours)
            out.append(("il_local", lambda t=total: run_propose_local(
                recipients, base_url, send_email, batch_index=0, total_batches=t,
            )))
        else:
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
    prev_state = ref.get() or {}
    if not is_due(prev_state, now):
        return False
    day = now.strftime("%Y-%m-%d")
    prev_batches = prev_state.get("il_local_batches") or {}
    existing_done = _done_map(prev_batches.get("done")) if prev_batches.get("date") == day else {}
    # Claim the day first so a second instance doesn't run it again
    ref.update({"last_run_date": day, "started_at": now.isoformat(), "worker_id": WORKER_ID, "steps": {}})
    results: Dict[str, str] = {}
    hours = local_batch_hours()
    for name, fn in steps(day):
        if name == "il_local" and len(hours) > 1 and _batch_key(0) in existing_done:
            results[name] = existing_done[_batch_key(0)]
            _record(ref, {"steps": results})
            continue
        log.info("[IL_INGEST] %s: starting", name)
        try:
            rc = fn()
            results[name] = "ok" if rc == 0 else f"exit_{rc}"
        except Exception as exc:
            log.error("[IL_INGEST] %s failed: %s", name, exc, exc_info=True)
            results[name] = f"error: {exc}"
        update_data: Dict = {"steps": results}
        if name == "il_local" and len(hours) > 1:
            existing_done[_batch_key(0)] = results[name]
            update_data["il_local_batches"] = {"date": day, "done": dict(existing_done)}
            gc.collect()
        _record(ref, update_data)
    _record(ref, {"finished_at": datetime.now(timezone.utc).isoformat()})
    log.info("[IL_INGEST] Finished %s: %s", day, results)
    return True


def run_local_batch_if_due(db, now: Optional[datetime] = None) -> bool:
    """Run the next due staggered IL local batch (batches 2..N of the day)."""
    if not _enabled("IL_LOCAL_INGEST_ENABLED"):
        return False
    hours = local_batch_hours()
    if len(hours) <= 1:
        return False
    now = now or datetime.now(timezone.utc)
    ref = db.reference(STATE_PATH)
    state = ref.get() or {}
    idx = next_due_local_batch(state, now, hours)
    if idx is None:
        return False
    day = now.strftime("%Y-%m-%d")
    batches = state.get("il_local_batches") or {}
    done = _done_map(batches.get("done")) if batches.get("date") == day else {}
    bkey = _batch_key(idx)
    done[bkey] = f"running:{int(now.timestamp())}"
    _record(ref, {"il_local_batches": {"date": day, "done": dict(done), "worker_id": WORKER_ID}})

    recipients, base_url = _recipients(), os.getenv("APP_BASE_URL", DEFAULT_BASE_URL)
    send_email = _enabled("INGEST_SEND_EMAIL")
    log.info("[IL_INGEST] il_local batch %d/%d: starting", idx + 1, len(hours))
    try:
        rc = run_propose_local(recipients, base_url, send_email, batch_index=idx, total_batches=len(hours))
        done[bkey] = "ok" if rc == 0 else f"exit_{rc}"
    except Exception as exc:
        log.error("[IL_INGEST] il_local batch %d/%d failed: %s", idx + 1, len(hours), exc, exc_info=True)
        done[bkey] = f"error: {exc}"
    finally:
        gc.collect()
    _record(ref, {"il_local_batches": {"date": day, "done": dict(done), "worker_id": WORKER_ID,
                                       "updated_at": datetime.now(timezone.utc).isoformat()}})
    log.info("[IL_INGEST] il_local batch %d/%d finished: %s", idx + 1, len(hours), done[bkey])
    return True


def _handle_signal(signum, frame):
    global _stop
    log.info("Received signal %s, stopping after the current step", signum)
    _stop = True


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    log.info("Starting %s (daily at %02d:00 UTC; il_local batches at %s UTC); tesseract=%s, registry=%s",
             WORKER_ID, HOUR_UTC, ",".join(f"{h:02d}:00" for h in local_batch_hours()),
             shutil.which("tesseract") or "missing", os.getenv("IL_LOCAL_SOURCES_CSV") or "default")
    if not _ensure_firebase():
        raise SystemExit("Firebase is not configured")
    from firebase_admin import db

    while not _stop:
        try:
            run_once(db)
            run_local_batch_if_due(db)
        except Exception as exc:
            log.warning("[IL_INGEST] Scheduler check failed (non-fatal): %s", exc)
        for _ in range(CHECK_INTERVAL):
            if _stop:
                break
            time.sleep(1)


if __name__ == "__main__":
    main()
