"""
Fetches active Metro Vancouver MLS listings from Zealty's public MCP server
(https://www.zealty.ca/api/mcp), matches each listing against BC Assessment
to obtain assessed value + OID, computes price vs. assessment delta, and
writes:
  - data/listings.csv
  - data/listings-data.js  (window.LISTINGS_DATA for file:// & GitHub Pages)
  - data/assessment_cache.json  (caches address -> {oid, assessed_value, ...})
"""

import argparse
import csv
import json
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import requests

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
LISTINGS_CSV = DATA_DIR / "listings.csv"
LISTINGS_JS = DATA_DIR / "listings-data.js"
CACHE_JSON = DATA_DIR / "assessment_cache.json"

ZEALTY_MCP_URL = "https://www.zealty.ca/api/mcp"
ZEALTY_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "User-Agent": "vancouver-housing-map-bot/1.0",
}

BCA_SEARCH_URL = "https://www.bcassessment.ca/Property/Search/GetByAddress"
BCA_INFO_URL = "https://www.bcassessment.ca/Property/PropertyInformation"
BCA_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bcassessment.ca/",
}

REGIONS = [
    ("vancouver-downtown", "Downtown"),
    ("vancouver-westside", "Vancouver Westside"),
    ("vancouver-eastside", "Vancouver Eastside"),
    ("mapby", "Burnaby"),
    ("mapri", "Richmond"),
    ("mapnw", "New Westminster"),
    ("mappm", "Port Moody"),
    ("coquitlam", "Coquitlam"),
    ("port-coquitlam", "Port Coquitlam"),
    ("pitt-meadows", "Pitt Meadows"),
    ("maple-ridge", "Maple Ridge"),
    ("mapnv", "North Vancouver"),
    ("mapwv", "West Vancouver"),
    ("ladner", "Ladner"),
    ("tsawwassen", "Tsawwassen"),
    ("delta", "North Delta"),
    ("north-surrey", "North Surrey"),
    ("central-surrey", "Central Surrey"),
    ("cloverdale", "Cloverdale"),
    ("south-surrey", "South Surrey"),
    ("white-rock", "White Rock"),
    ("langley", "Langley"),
]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def normalize_for_bca(street_address: str, city: str) -> str:
    s = (street_address or "").replace("#", "").strip()
    # Turn "1202 1318 Homer Street" or "1202-1318 Homer Street" into clean uppercase
    s = re.sub(r"[-–]+", " ", s)
    s = re.sub(r"\s+", " ", s).upper()
    reps = [
        (r"\bAVENUE\b", "AVE"),
        (r"\bSTREET\b", "ST"),
        (r"\bROAD\b", "RD"),
        (r"\bDRIVE\b", "DR"),
        (r"\bBOULEVARD\b", "BLVD"),
        (r"\bCRESCENT\b", "CRES"),
        (r"\bPLACE\b", "PL"),
        (r"\bHIGHWAY\b", "HWY"),
        (r"\bPARKWAY\b", "PKWY"),
        (r"\bWEST\b", "W"),
        (r"\bEAST\b", "E"),
        (r"\bNORTH\b", "N"),
        (r"\bSOUTH\b", "S"),
    ]
    for pat, rep in reps:
        s = re.sub(pat, rep, s)
    if city:
        c = city.upper().strip()
        if c not in s:
            s = f"{s} {c}"
    return s.strip()


FOCUS_REGIONS = {"vancouver-downtown", "vancouver-westside", "vancouver-eastside", "mapby"}


def fetch_zealty_listings(session: requests.Session, region_code: str, limit: int, page: int = 1) -> List[Dict]:
    safe_limit = max(1, min(int(limit), 50))  # Zealty MCP max limit is 50 per call
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "search_listings",
            "arguments": {"cityOrRegion": region_code, "limit": safe_limit, "page": max(1, int(page))},
        },
    }
    try:
        resp = session.post(ZEALTY_MCP_URL, headers=ZEALTY_HEADERS, json=payload, timeout=25)
        if resp.status_code != 200:
            print(f"  [WARN] Zealty HTTP {resp.status_code} for {region_code}")
            return []
        data = resp.json()
        return data.get("result", {}).get("structuredContent", {}).get("result", {}).get("properties", []) or []
    except Exception as exc:
        print(f"  [WARN] Zealty error for {region_code}: {exc}")
        return []


def lookup_bca(
    session: requests.Session,
    cache: Dict[str, Dict],
    street_address: str,
    city: str,
    delay: float,
) -> Optional[Dict]:
    query = normalize_for_bca(street_address, city)
    if not query:
        return None
    if query in cache:
        return cache[query] or None

    time.sleep(random.uniform(delay * 0.75, delay * 1.25))
    try:
        r1 = session.get(BCA_SEARCH_URL, params={"addr": query}, headers=BCA_HEADERS, timeout=18)
        if r1.status_code != 200:
            return None
        items = r1.json()
        if not isinstance(items, list):
            return None
        oid = None
        for item in items:
            val = item.get("value")
            lbl = str(item.get("label") or "")
            if isinstance(val, str) and val and "(select to see all units" not in lbl.lower():
                oid = val
                break
        if not oid:
            cache[query] = {}
            return None

        time.sleep(random.uniform(delay * 0.75, delay * 1.25))
        r2 = session.post(
            BCA_INFO_URL,
            data={"oid": oid},
            headers={**BCA_HEADERS, "Content-Type": "application/x-www-form-urlencoded", "Origin": "https://www.bcassessment.ca"},
            timeout=20,
        )
        if r2.status_code != 200 or "lblTotalAssessedValue" not in r2.text:
            return None

        m_val = re.search(r'id="lblTotalAssessedValue"[^>]*>\s*\$?([\d,]+)', r2.text)
        assessed = int(m_val.group(1).replace(",", "")) if m_val else None
        if not assessed:
            cache[query] = {}
            return None

        m_prev = re.search(r'id="lblPreviousAssessedValue"[^>]*>\s*\$?([\d,]+)', r2.text)
        prev_val = int(m_prev.group(1).replace(",", "")) if m_prev else None
        yoy = round(((assessed - prev_val) / prev_val) * 100, 2) if prev_val else None

        result = {"oid": oid, "assessed_value": assessed, "yoy_1y_pct": yoy}
        cache[query] = result
        return result
    except Exception:
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch live Zealty listings matched to BC Assessment.")
    parser.add_argument("--limit-per-region", type=int, default=50, help="Max active listings per page (Zealty max: 50).")
    parser.add_argument("--pages", type=int, default=1, help="Pages to fetch for standard regions.")
    parser.add_argument("--focus-pages", type=int, default=4, help="Pages to fetch for Burnaby & Vancouver focus regions.")
    parser.add_argument("--delay", type=float, default=0.5, help="Base delay between BC Assessment calls.")
    parser.add_argument("--below-only", action="store_true", default=True, help="Save only listings priced below assessment.")
    parser.add_argument("--include-all", action="store_true", help="Include listings at/above assessment.")
    args = parser.parse_args()
    if args.include_all:
        args.below_only = False

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    cache: Dict[str, Dict] = {}
    if CACHE_JSON.exists():
        try:
            cache = json.loads(CACHE_JSON.read_text(encoding="utf-8"))
        except Exception:
            cache = {}

    session = requests.Session()
    seen_urls = set()
    rows: List[Dict] = []

    for code, label in REGIONS:
        n_pages = args.focus_pages if code in FOCUS_REGIONS else args.pages
        print(f"[ZEALTY] {label} ({code}) — {n_pages} page(s)...")
        region_fetched = 0
        matched = 0
        for page in range(1, n_pages + 1):
            props = fetch_zealty_listings(session, code, args.limit_per_region, page=page)
            if not props:
                break
            region_fetched += len(props)
            for p in props:
                url = p.get("url") or ""
                if not url or url in seen_urls:
                    continue
                seen_urls.add(url)

                addr = p.get("streetAddress") or ""
                city = p.get("city") or ""
                price = p.get("listingPrice")
                lat = p.get("latitude")
                lon = p.get("longitude")
                if not addr or not price or lat is None or lon is None:
                    continue

                bca = lookup_bca(session, cache, addr, city, args.delay)
                assessed = bca.get("assessed_value") if bca else None
                oid = bca.get("oid") if bca else ""
                diff_amt = (price - assessed) if assessed else None
                diff_pct = round(((price - assessed) / assessed) * 100, 2) if assessed else None
                below = bool(assessed and price < assessed)
                if assessed:
                    matched += 1

                rows.append(
                    {
                        "region": label,
                        "area_name": p.get("areaName") or "",
                        "address": addr,
                        "city": city,
                        "property_type": p.get("type") or "",
                        "listing_price": price,
                        "assessed_value": assessed,
                        "diff_amount": diff_amt,
                        "diff_pct": diff_pct,
                        "below_assessment": below,
                        "beds": p.get("bedroomCount"),
                        "baths": p.get("bathroomCount"),
                        "sqft": p.get("houseSize"),
                        "lat": round(float(lat), 6),
                        "lon": round(float(lon), 6),
                        "zealty_url": url,
                        "bca_oid": oid,
                        "bca_yoy_1y_pct": bca.get("yoy_1y_pct") if bca else None,
                    }
                )
            # Save cache incrementally after each page so progress is never lost
            CACHE_JSON.write_text(json.dumps(cache, indent=2, sort_keys=True), encoding="utf-8")
            if len(props) < min(args.limit_per_region, 50):
                break
        print(f"  -> {region_fetched} listings fetched, {matched} matched to BC Assessment")

    # Save cache
    CACHE_JSON.write_text(json.dumps(cache, indent=2, sort_keys=True), encoding="utf-8")

    # Sort best deals (most below assessment) first
    rows.sort(key=lambda r: (r["diff_pct"] if r["diff_pct"] is not None else 9999))

    matched_count = sum(1 for r in rows if r["assessed_value"] is not None)
    below_rows = [r for r in rows if r["below_assessment"]]
    out_rows = below_rows if args.below_only else rows

    fieldnames = [
        "region", "area_name", "address", "city", "property_type",
        "listing_price", "assessed_value", "diff_amount", "diff_pct", "below_assessment",
        "beds", "baths", "sqft", "lat", "lon", "zealty_url", "bca_oid", "bca_yoy_1y_pct",
    ]
    with LISTINGS_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(out_rows)

    payload = {
        "updated_at": utc_now(),
        "total_scanned": len(rows),
        "matched_count": matched_count,
        "below_count": len(below_rows),
        "total_listings": len(out_rows),
        "below_only": bool(args.below_only),
        "listings": out_rows,
    }
    LISTINGS_JS.write_text("window.LISTINGS_DATA = " + json.dumps(payload, indent=2) + ";\n", encoding="utf-8")

    print(
        f"\nScanned {len(rows)} listings ({matched_count} matched, {len(below_rows)} below assessment). "
        f"Saved {len(out_rows)} rows -> {LISTINGS_CSV} & {LISTINGS_JS}"
    )


if __name__ == "__main__":
    main()
