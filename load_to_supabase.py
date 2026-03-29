"""
Bulk-load pre-computed facility_metrics CSVs into Supabase.

Usage:
    python load_to_supabase.py                          # quarterly only (default)
    python load_to_supabase.py --grains quarterly monthly
    python load_to_supabase.py --grains all
    python load_to_supabase.py --dry-run                # preview without uploading
"""

import argparse
import math
import os
import sys
import time
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv
from postgrest import SyncPostgrestClient

BATCH_SIZE = 500
OUTPUT_DIR = Path(__file__).parent / "output"

# Column name mapping: CSV (mixed case) → Postgres (lowercase)
_COL_MAP_FACILITIES = {
    "PROVNUM": "provnum", "PROVNAME": "provname", "CITY": "city",
    "STATE": "state", "COUNTY_NAME": "county_name", "COUNTY_FIPS": "county_fips",
}
_COL_MAP_METRICS = {
    "PROVNUM": "provnum", "Period": "period", "Grain": "grain",
    "Days_In_Period": "days_in_period", "Avg_Census": "avg_census",
    "Total_RN_Hrs": "total_rn_hrs", "Total_LPN_Hrs": "total_lpn_hrs",
    "Total_CNA_Hrs": "total_cna_hrs", "Total_Nursing_Hrs": "total_nursing_hrs",
    "Total_Emp_Hrs": "total_emp_hrs", "Total_Agency_Hrs": "total_agency_hrs",
    "Agency_RN_Hrs": "agency_rn_hrs", "Agency_LPN_Hrs": "agency_lpn_hrs",
    "Agency_CNA_Hrs": "agency_cna_hrs",
    "HPPD_Total": "hppd_total", "HPPD_RN": "hppd_rn",
    "HPPD_LPN": "hppd_lpn", "HPPD_CNA": "hppd_cna",
    "Agency_Pct_RN": "agency_pct_rn", "Agency_Pct_LPN": "agency_pct_lpn",
    "Agency_Pct_CNA": "agency_pct_cna", "Agency_Pct_Total": "agency_pct_total",
    "Days_Below_Min_HPPD": "days_below_min_hppd",
    "Days_Below_Min_RN": "days_below_min_rn",
    "Days_Zero_RN": "days_zero_rn",
    "Pct_Days_Below_Min_HPPD": "pct_days_below_min_hppd",
    "Pct_Days_Below_Min_RN": "pct_days_below_min_rn",
    "Pct_Days_Zero_RN": "pct_days_zero_rn",
    "Agency_Tier": "agency_tier",
    "Period_Start": "period_start", "Period_End": "period_end",
}


def init_client() -> SyncPostgrestClient:
    load_dotenv(Path(__file__).parent / ".env")
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key or key == "your-service-role-key-here":
        sys.exit("ERROR: Set SUPABASE_URL and SUPABASE_KEY in .env "
                 "(use the service-role key, not the anon key)")
    rest_url = f"{url.rstrip('/')}/rest/v1"
    return SyncPostgrestClient(rest_url, headers={
        "apikey": key,
        "Authorization": f"Bearer {key}",
    })


def clean_row(row: dict) -> dict:
    """Replace NaN/inf with None for JSON serialisation."""
    return {k: (None if isinstance(v, float) and (math.isnan(v) or math.isinf(v)) else v)
            for k, v in row.items()}


def batched_upsert(client, table: str, rows: list[dict],
                   on_conflict: str, label: str = ""):
    total = len(rows)
    done = 0
    for i in range(0, total, BATCH_SIZE):
        batch = rows[i : i + BATCH_SIZE]
        client.from_(table).upsert(batch, on_conflict=on_conflict).execute()
        done += len(batch)
        pct = done / total * 100
        print(f"\r  {label} {done:,}/{total:,} ({pct:.0f}%)", end="", flush=True)
    print()


def load_grain(client, grain: str, dry_run: bool = False):
    csv_path = OUTPUT_DIR / f"facility_metrics_{grain}.csv"
    if not csv_path.exists():
        print(f"  SKIP: {csv_path} not found")
        return

    print(f"\nLoading {csv_path.name} …")
    df = pd.read_csv(csv_path, dtype={"PROVNUM": str, "COUNTY_FIPS": str})
    print(f"  {len(df):,} rows, {df['PROVNUM'].nunique():,} facilities")

    if dry_run:
        print("  (dry run — skipping upload)")
        return

    # ── Facilities (dedup across all rows) ────────────────────────
    fac_cols = [c for c in _COL_MAP_FACILITIES if c in df.columns]
    fac_df = df[fac_cols].drop_duplicates(subset=["PROVNUM"])
    fac_rows = [clean_row(r) for r in
                fac_df.rename(columns=_COL_MAP_FACILITIES).to_dict("records")]

    print(f"  Upserting {len(fac_rows):,} facilities …")
    batched_upsert(client, "facilities", fac_rows,
                   on_conflict="provnum", label="facilities")

    # ── Metrics ───────────────────────────────────────────────────
    met_cols = [c for c in _COL_MAP_METRICS if c in df.columns]
    met_df = df[met_cols].copy()
    for dc in ["Period_Start", "Period_End"]:
        if dc in met_df.columns:
            met_df[dc] = met_df[dc].astype(str)
    if "Agency_Tier" in met_df.columns:
        met_df["Agency_Tier"] = met_df["Agency_Tier"].astype(str)

    met_rows = [clean_row(r) for r in
                met_df.rename(columns=_COL_MAP_METRICS).to_dict("records")]

    print(f"  Upserting {len(met_rows):,} facility_metrics ({grain}) …")
    batched_upsert(client, "facility_metrics", met_rows,
                   on_conflict="provnum,grain,period", label=f"metrics({grain})")

    print(f"  Done: {grain}")


def main():
    parser = argparse.ArgumentParser(description="Bulk-load PBJ data to Supabase")
    parser.add_argument("--grains", nargs="+",
                        default=["quarterly"],
                        choices=["daily", "weekly", "monthly", "quarterly", "all"],
                        help="Which grains to load (default: quarterly)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Read CSVs and print stats without uploading")
    args = parser.parse_args()

    if "all" in args.grains:
        grains = ["quarterly", "monthly", "weekly"]  # skip daily by default
        print("NOTE: 'all' loads quarterly + monthly + weekly (not daily).")
        print("      For daily (~1.3M rows), use: --grains daily")
    else:
        grains = args.grains

    client = None if args.dry_run else init_client()

    t0 = time.time()
    for grain in grains:
        load_grain(client, grain, dry_run=args.dry_run)

    elapsed = time.time() - t0
    print(f"\nAll done. Elapsed: {elapsed:.1f}s")


if __name__ == "__main__":
    main()
