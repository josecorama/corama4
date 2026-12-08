# Public Notice Illinois collector

Collects bid/RFP newspaper notices from the free public quick search on
<https://www.publicnoticeillinois.com/> (Illinois Press Association) with async Playwright.

- Exact-phrase searches for `Invitation to Bid`, `Request for Proposals`, `Sealed Bids`.
- Date range: from 7 days ago (`--days`) to today, computed when it runs.
- Walks every results page and dedupes notices by site ID across phrases (`keywords` lists every phrase that returned it).
- Detail pages are gated by a reCAPTCHA. The collector never solves or bypasses it. After the first gated detail page it
  stops requesting details. Each notice keeps the public list metadata (title, newspaper, city/county, publication date,
  ~300-character excerpt, direct `Details.aspx?SID=…&ID=…` link) with `captcha_required: true`.
- `issuing_entity` is parsed from the title/excerpt ("City of …", "… Park District", "… School District 309", …) and,
  with `--registry`, matched to the Illinois unit registry to attach the unit's official website and bids page.
- Single fixed User-Agent that identifies CORAMA; random 2–5 s delays; 3 retries with backoff.

The excerpt is not enough to ingest a contract. Records are leads for review: use `official_bids_url` to fetch the
official notice and PDF through the local adapters. Nothing is written to Qdrant.

Terms of use: the site's Terms of Use prohibit automated collection and putting its content in a database. The CORAMA
administrator accepted that risk on 2026-12-02. Keep the volume low (one run per day).

## Run

```bash
pip install -r public_notice_illinois/requirements.txt
python -m playwright install chromium
python -m public_notice_illinois.scraper --days 7 --registry il_source_registry_v3.csv --out pni_output
```

Writes `pni_output/public_notices.jsonl` and `pni_output/public_notices.csv` (fields in `models.py`).

## Cron (daily, 6:15 AM)

```cron
15 6 * * * cd /path/to/corama4 && /usr/bin/python3 -m public_notice_illinois.scraper --registry /path/il_source_registry_v3.csv --out /var/data/pni >> /var/log/pni.log 2>&1
```
