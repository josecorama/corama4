"""BidBuy Illinois -> Qdrant sync helpers.

Fetching and mapping are kept separate from ingestion so the daily job can
present one approval batch containing multiple sources.  Actual embedding and
upsert logic is shared with ``sam_gov_sync.ingest_payloads``.
"""

import logging
import os
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from qdrant_client import QdrantClient

from bidbuy_client import fetch_open_bids, get_last_fetch_stats
from sam_gov_sync import COLLECTION_NAME, deterministic_bidbuy_uuid, ingest_payloads

log = logging.getLogger(__name__)


def _get_qdrant_client() -> Optional[QdrantClient]:
    url = os.getenv("QDRANT_URL")
    key = os.getenv("QDRANT_API_KEY")
    if not url or not key:
        log.error("[BidBuy Sync] QDRANT_URL / QDRANT_API_KEY not set")
        return None
    return QdrantClient(url=url, api_key=key)


def _existing_due_dates(client: QdrantClient, doc_ids: List[str]) -> Dict[str, str]:
    """Stored ``due_date`` per already-ingested BidBuy doc id (read-only)."""
    existing: Dict[str, str] = {}
    for start in range(0, len(doc_ids), 100):
        batch = doc_ids[start:start + 100]
        ids = [deterministic_bidbuy_uuid(doc_id) for doc_id in batch]
        try:
            points = client.retrieve(
                collection_name=COLLECTION_NAME,
                ids=ids,
                with_payload=["due_date"],
                with_vectors=False,
            )
            found = {str(point.id): (point.payload or {}).get("due_date") or "" for point in points}
            existing.update({doc_id: found[pid] for doc_id, pid in zip(batch, ids) if pid in found})
        except Exception as exc:
            log.warning("[BidBuy Sync] Batch existence check failed: %s", exc)
    return existing


def _enrich_category(payload: Dict[str, Any]) -> Dict[str, Any]:
    if payload.get("category"):
        return payload
    try:
        from category_mapping import map_payload_to_category
        payload["category"] = map_payload_to_category(payload)
    except ImportError:
        pass
    return payload


def bidbuy_quality_reason(payload: Dict[str, Any], today: Optional[date] = None) -> Optional[str]:
    """Same gates as the Illinois local adapters: official text, future deadline, link, location."""
    from il_local_sync import MIN_DESCRIPTION_CHARS

    today = today or date.today()
    if not payload.get("bidbuy_actionable", True):
        return "not_actionable"
    if not (payload.get("title") or "").strip():
        return "no_title"
    if len((payload.get("description") or "").strip()) < MIN_DESCRIPTION_CHARS:
        return "no_description"
    due = payload.get("due_date") or ""
    try:
        due_date = datetime.strptime(due, "%d/%m/%Y").date()
    except ValueError:
        return "no_due_date"
    if due_date < today:
        return "expired"
    if not payload.get("detail_url"):
        return "no_link"
    if not (payload.get("location") or payload.get("city")):
        return "no_location"
    return None


def fetch_new_payloads(
    limit: int = 1000, skip_existing: bool = True
) -> Tuple[List[Dict[str, Any]], int, int]:
    """Fetch, Qdrant-dedupe, and categorize open BidBuy contracts."""
    payloads = fetch_open_bids(limit=limit)
    fetched = len(payloads)
    fetch_stats = get_last_fetch_stats()
    log.info(
        "[BidBuy Sync] detail_requested=%d detail_fetched=%d filtered=%d "
        "blocked=%d fetch_failed=%d",
        fetch_stats.get("detail_requested", 0),
        fetch_stats.get("detail_fetched", 0),
        fetch_stats.get("filtered", 0),
        fetch_stats.get("blocked", 0),
        fetch_stats.get("fetch_failed", 0),
    )
    if not payloads:
        return [], 0, 0
    payloads = [p for p in payloads if bidbuy_quality_reason(p) is None]
    client = _get_qdrant_client() if skip_existing else None
    if skip_existing and not client:
        log.warning("[BidBuy Sync] Qdrant unavailable; existing-record check skipped")
    doc_ids = [str(p.get("bidbuy_doc_id") or "") for p in payloads]
    existing = _existing_due_dates(client, doc_ids) if client else {}
    # A known doc id is proposed again only when BidBuy changed its deadline.
    new_payloads = [
        _enrich_category(payload)
        for payload in payloads
        if existing.get(payload.get("bidbuy_doc_id")) != (payload.get("due_date") or "")
    ]
    return new_payloads, fetched, fetched - len(new_payloads)


def sync_bidbuy_to_qdrant(limit: int = 1000, skip_existing: bool = True) -> Dict[str, Any]:
    """Fetch and ingest BidBuy contracts, primarily for manual direct runs."""
    payloads, fetched, skipped = fetch_new_payloads(limit=limit, skip_existing=skip_existing)
    stats: Dict[str, Any] = {
        "fetched": fetched,
        "skipped": skipped,
        "new": 0,
        "errors": 0,
        **get_last_fetch_stats(),
    }
    if payloads:
        stats.update(ingest_payloads(payloads))
    return stats
