#!/usr/bin/env python3
"""Fetch National Gas operational data for mapped gas assets into a static JSON file.

Run server-side because the National Gas API does not send CORS headers, so the
browser cannot call it directly from GitHub Pages.

Run: python scripts/update_gas_operational.py
Output: data/gas/operational/latest.json

Only publications confirmed in the National Gas data item catalogue are used.
Assets without a confirmed publication are written as null. Values are never estimated.
If the API call fails, the script exits non-zero and leaves the previous file in place.
"""

import json
import logging
import os
import sys
import tempfile
import urllib.request
from datetime import datetime, timedelta, timezone

API_BASE = "https://api.nationalgas.com/operationaldata/v1"
OUTPUT_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "data", "gas", "operational", "latest.json"
)
LOOKBACK_DAYS = 10
TIMEOUT_SECONDS = 60

# asset id (data/gas/transmission_assets.json) -> metric -> National Gas publication
# Moffat: "NTS Physical Flows, Moffat, Interconnector" is the gas offtaken at the NTS exit
# to Ireland/Northern Ireland, not NTS entry flow from Scotland.
ASSET_PUBLICATIONS = {
    "moffat-entry": {
        "flow": {"publicationId": "PUBOB2039", "unit": "mscm", "name": "NTS Physical Flows, Moffat, Interconnector"},
        "calorific_value": {"publicationId": "PUBOBJ825", "unit": "MJ/scm", "name": "Calorific Value, Moffat, Interconnector"},
    },
}

SOURCE_NAME = "National Gas Transmission Operational Data API"

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
log = logging.getLogger("update_gas_operational")


def http_json(url, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json", "User-Agent": "uk-ireland-energy-map"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_latest_gas_day_values(publication_ids, today):
    """Return {publicationId: latest published item} for the lookback window."""
    body = {
        "fromDate": (today - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d"),
        "toDate": today.strftime("%Y-%m-%d"),
        "publicationIds": publication_ids,
        "latestValue": "Y",
    }
    rows = http_json(f"{API_BASE}/publications/gasday", body)
    latest = {}
    for row in rows:
        items = [p for p in row.get("publications", []) if p.get("value") not in (None, "")]
        if not items:
            continue
        items.sort(key=lambda p: p.get("applicableFor", ""))
        latest[row["publicationId"]] = items[-1]
    return latest


def build_asset_record(publications, latest):
    record = {}
    for metric, spec in publications.items():
        item = latest.get(spec["publicationId"])
        if item is None:
            record[metric] = None
            continue
        record[metric] = {
            "value": item["value"],
            "unit": spec["unit"],
            "gas_day": item["applicableFor"],
            "published_at": item.get("applicableAt"),
            "publication_id": spec["publicationId"],
            "publication_name": spec["name"],
        }
    return record


def write_json_atomic(path, payload):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    os.replace(tmp_path, path)


def main():
    today = datetime.now(timezone.utc).date()
    publication_ids = sorted({
        spec["publicationId"]
        for publications in ASSET_PUBLICATIONS.values()
        for spec in publications.values()
    })

    log.info("Requesting %d publications for gas days up to %s", len(publication_ids), today)
    latest = fetch_latest_gas_day_values(publication_ids, today)

    assets = {}
    for asset_id, publications in ASSET_PUBLICATIONS.items():
        assets[asset_id] = build_asset_record(publications, latest)

    payload = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": SOURCE_NAME,
        "source_url": API_BASE,
        "assets": assets,
    }
    write_json_atomic(OUTPUT_PATH, payload)
    log.info("Wrote %s", os.path.normpath(OUTPUT_PATH))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # keep the previous file on any failure
        log.error("Update failed: %s", exc)
        sys.exit(1)
