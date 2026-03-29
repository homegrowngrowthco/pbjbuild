"""
Download CMS Care Compare Nursing Home Provider Info and upsert
enrichment columns (bed_count, ownership_type, star ratings, etc.)
into the Supabase facilities table.

Usage:
    python load_care_compare.py              # download + upsert
    python load_care_compare.py --dry-run    # download + report only
"""

import argparse
import io
import math
import os
import sys
import time
from pathlib import Path

import pandas as pd
import requests
from dotenv import load_dotenv
from postgrest import SyncPostgrestClient

BATCH_SIZE = 500
API_URL = "https://data.cms.gov/provider-data/api/1/datastore/query/4pq5-n9py/0"
API_LIMIT = 1500  # CMS API max per request
DATA_DIR = Path(__file__).parent / "data"

# Care Compare column → our column mapping
_CC_COL_MAP = {
    "CMS Certification Number (CCN)": "provnum",
    "Provider Name": "cc_provname",
    "Number of Certified Beds": "bed_count",
    "Ownership Type": "ownership_type",
    "Overall Rating": "overall_star_rating",
    "Staffing Rating": "staffing_star_rating",
    "Chain Name": "chain_name",
    "Special Focus Status": "special_focus_status",
}


def download_care_compare() -> pd.DataFrame:
    """Paginate the CMS API and return a combined DataFrame."""
    frames = []
    offset = 0
    while True:
        print(f"  Fetching rows {offset}–{offset + API_LIMIT - 1} …", end="", flush=True)
        resp = requests.get(API_URL, params={
            "limit": API_LIMIT,
            "offset": offset,
            "format": "csv",
        }, timeout=60)
        resp.raise_for_status()
        text = resp.text.strip()
        if not text or text.startswith("{"):
            # Empty or JSON error response means we've exhausted rows
            print(" done (no more rows)")
            break
        df = pd.read_csv(io.StringIO(text), dtype=str)
        print(f" got {len(df)} rows")
        frames.append(df)
        if len(df) < API_LIMIT:
            break
        offset += API_LIMIT

    if not frames:
        sys.exit("ERROR: No data returned from CMS API")

    combined = pd.concat(frames, ignore_index=True)
    print(f"\n  Total downloaded: {len(combined):,} rows")
    return combined


def prepare_upsert_df(cc_df: pd.DataFrame) -> pd.DataFrame:
    """Select, rename, and clean the columns we need."""
    # Keep only columns we care about
    cols_present = {k: v for k, v in _CC_COL_MAP.items() if k in cc_df.columns}
    df = cc_df[list(cols_present.keys())].rename(columns=cols_present).copy()

    # Zero-pad PROVNUM to 6 chars
    df["provnum"] = df["provnum"].str.strip().str.zfill(6)

    # Convert numeric fields to nullable int
    for col in ["bed_count", "overall_star_rating", "staffing_star_rating"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
            df[col] = df[col].astype("Int64")  # pandas nullable int

    # Clean string fields — replace empty strings with None
    for col in ["ownership_type", "chain_name", "special_focus_status"]:
        if col in df.columns:
            df[col] = df[col].replace({"": None, "nan": None})
            df[col] = df[col].where(df[col].notna(), None)

    # Deduplicate on provnum (shouldn't have dupes, but just in case)
    df = df.drop_duplicates(subset=["provnum"], keep="first")
    return df


def init_client() -> SyncPostgrestClient:
    load_dotenv(Path(__file__).parent / ".env")
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        sys.exit("ERROR: Set SUPABASE_URL and SUPABASE_KEY in .env")
    rest_url = f"{url.rstrip('/')}/rest/v1"
    return SyncPostgrestClient(rest_url, headers={
        "apikey": key,
        "Authorization": f"Bearer {key}",
    })


def clean_row(row: dict) -> dict:
    """Replace NaN/inf with None and convert numpy types for JSON."""
    cleaned = {}
    for k, v in row.items():
        if v is pd.NA or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
            cleaned[k] = None
        elif pd.isna(v):
            cleaned[k] = None
        elif hasattr(v, 'item'):
            cleaned[k] = v.item()
        else:
            cleaned[k] = v
    return cleaned


def batched_upsert(client, table: str, rows: list[dict],
                   on_conflict: str, label: str = ""):
    total = len(rows)
    done = 0
    for i in range(0, total, BATCH_SIZE):
        batch = rows[i: i + BATCH_SIZE]
        client.from_(table).upsert(batch, on_conflict=on_conflict).execute()
        done += len(batch)
        pct = done / total * 100
        print(f"\r  {label} {done:,}/{total:,} ({pct:.0f}%)", end="", flush=True)
    print()


def validate(client):
    """Run validation queries against Supabase."""
    print("\n" + "=" * 60)
    print("VALIDATION")
    print("=" * 60)

    # 1. Non-null bed_count
    resp = client.from_("facilities").select("provnum", count="exact").not_.is_("bed_count", "null").execute()
    print(f"\n1. Facilities with bed_count populated: {resp.count:,}")

    # 2. Overall star rating distribution
    print("\n2. Overall Star Rating distribution:")
    for rating in range(1, 6):
        resp = client.from_("facilities").select("provnum", count="exact").eq("overall_star_rating", rating).execute()
        print(f"   {rating} star: {resp.count:,}")

    # 3. Ownership type distribution (top types)
    print("\n3. Ownership Type distribution:")
    resp = client.from_("facilities").select("ownership_type").not_.is_("ownership_type", "null").execute()
    if resp.data:
        from collections import Counter
        counts = Counter(r["ownership_type"] for r in resp.data)
        for otype, cnt in counts.most_common(10):
            print(f"   {otype}: {cnt:,}")

    # 4. Chain name populated
    resp = client.from_("facilities").select("provnum", count="exact").not_.is_("chain_name", "null").execute()
    print(f"\n4. Facilities with chain_name populated: {resp.count:,}")

    # 5. Facilities without a match (bed_count still null)
    resp = client.from_("facilities").select("provnum,provname,state", count="exact").is_("bed_count", "null").execute()
    print(f"\n5. Facilities with NO Care Compare match (bed_count still null): {resp.count:,}")
    if resp.data and len(resp.data) > 0:
        print("   Sample unmatched:")
        for r in resp.data[:10]:
            print(f"   - {r['provnum']} {r['provname']} ({r['state']})")

    # 6. Burns Nursing Home spot-check
    print("\n6. Spot-check: Burns Nursing Home (015009)")
    resp = client.from_("facilities").select("*").eq("provnum", "015009").execute()
    if resp.data:
        b = resp.data[0]
        print(f"   Provider: {b.get('provname')}")
        print(f"   Beds: {b.get('bed_count')}")
        print(f"   Overall Star: {b.get('overall_star_rating')}")
        print(f"   Staffing Star: {b.get('staffing_star_rating')}")
        print(f"   Ownership: {b.get('ownership_type')}")
        print(f"   Chain: {b.get('chain_name', '(none)')}")
    else:
        print("   NOT FOUND")


def main():
    parser = argparse.ArgumentParser(description="Load Care Compare data into Supabase facilities")
    parser.add_argument("--dry-run", action="store_true",
                        help="Download and report but don't upsert")
    args = parser.parse_args()

    t0 = time.time()

    # ── Download ────────────────────────────────────────────────
    print("Step 1: Downloading Care Compare Provider Info from CMS …")
    cache_path = DATA_DIR / "care_compare_provider_info.csv"
    if cache_path.exists() and cache_path.stat().st_size > 1000:
        print(f"  Using cached file: {cache_path}")
        cc_df = pd.read_csv(cache_path, dtype=str)
        print(f"  {len(cc_df):,} rows loaded from cache")
    else:
        cc_df = download_care_compare()
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        cc_df.to_csv(cache_path, index=False)
        print(f"  Saved to {cache_path}")

    # ── Prepare ─────────────────────────────────────────────────
    print("\nStep 2: Preparing upsert data …")
    upsert_df = prepare_upsert_df(cc_df)
    print(f"  {len(upsert_df):,} unique facilities from Care Compare")

    # Show a preview
    print(f"\n  Columns: {list(upsert_df.columns)}")
    print(f"  Sample (first 3):")
    for _, row in upsert_df.head(3).iterrows():
        print(f"    {row['provnum']} | beds={row.get('bed_count')} | "
              f"stars={row.get('overall_star_rating')} | "
              f"type={row.get('ownership_type')}")

    if args.dry_run:
        print("\n  (dry run — skipping upsert)")
        elapsed = time.time() - t0
        print(f"\nDone. Elapsed: {elapsed:.1f}s")
        return

    # ── Upsert ──────────────────────────────────────────────────
    print("\nStep 3: Upserting into Supabase facilities table …")
    client = init_client()

    # Fetch all existing facilities (paginate past PostgREST 1000-row default)
    print("  Fetching existing facility keys from Supabase …")
    existing = {}
    page_size = 1000
    offset = 0
    while True:
        resp = (client.from_("facilities")
                .select("provnum,provname,state")
                .range(offset, offset + page_size - 1)
                .execute())
        for r in resp.data:
            existing[r["provnum"]] = r
        if len(resp.data) < page_size:
            break
        offset += page_size
    print(f"  Fetched {len(existing):,} existing facilities")

    # Build upsert rows: enrichment cols + required NOT NULL cols from existing data
    enrich_cols = ["provnum", "bed_count", "ownership_type",
                   "overall_star_rating", "staffing_star_rating",
                   "chain_name", "special_focus_status"]
    enrich_cols = [c for c in enrich_cols if c in upsert_df.columns]

    rows = []
    matched = 0
    unmatched_cc = 0
    for r in upsert_df[enrich_cols].to_dict("records"):
        r = clean_row(r)
        pnum = r["provnum"]
        if pnum in existing:
            # Include required NOT NULL fields from existing row
            r["provname"] = existing[pnum]["provname"]
            r["state"] = existing[pnum]["state"]
            rows.append(r)
            matched += 1
        else:
            unmatched_cc += 1

    print(f"  Matched: {matched:,} | Care Compare only (no match): {unmatched_cc:,}")
    print(f"  Upserting {len(rows):,} rows (enrichment columns: {enrich_cols[1:]}) …")
    batched_upsert(client, "facilities", rows,
                   on_conflict="provnum", label="facilities")

    # ── Validate ────────────────────────────────────────────────
    print("\nStep 4: Validating …")
    validate(client)

    elapsed = time.time() - t0
    print(f"\nAll done. Elapsed: {elapsed:.1f}s")


if __name__ == "__main__":
    main()
