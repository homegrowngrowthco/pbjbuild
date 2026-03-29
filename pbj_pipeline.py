"""
PBJ Data Pipeline
==================
Ingests CMS Payroll Based Journal daily nurse staffing CSV data,
computes metrics (HPPD, agency %, threshold flags), aggregates to
multiple time grains, and scores facilities by agency dependency and staffing gaps.

Usage:
    python pbj_pipeline.py <input_csv> [--grain daily|weekly|monthly|quarterly|all]
                                       [--trailing-weeks N]
                                       [--output-dir DIR]
                                       [--validate]
"""

import argparse
import math
import os
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd


# ── CMS thresholds ──────────────────────────────────────────────────
MIN_TOTAL_HPPD = 3.48   # CMS minimum total nursing HPPD
MIN_RN_HPPD    = 0.55   # CMS minimum RN HPPD
AGENCY_TIER_BINS   = [0, 0.05, 0.15, 0.30, 1.01]
AGENCY_TIER_LABELS = ["Low", "Moderate", "High", "Very High"]


# ── Column dtype optimization for large files ───────────────────────
DTYPE_MAP = {
    "PROVNUM":    "str",
    "PROVNAME":   "str",
    "CITY":       "str",
    "STATE":      "str",
    "COUNTY_NAME":"str",
    "COUNTY_FIPS":"str",
    "CY_Qtr":    "str",
    "WorkDate":   "str",
    "MDScensus":  "float32",
}
# All Hrs_* columns → float32
_hrs_cols = [
    "Hrs_RNDON","Hrs_RNDON_emp","Hrs_RNDON_ctr",
    "Hrs_RNadmin","Hrs_RNadmin_emp","Hrs_RNadmin_ctr",
    "Hrs_RN","Hrs_RN_emp","Hrs_RN_ctr",
    "Hrs_LPNadmin","Hrs_LPNadmin_emp","Hrs_LPNadmin_ctr",
    "Hrs_LPN","Hrs_LPN_emp","Hrs_LPN_ctr",
    "Hrs_CNA","Hrs_CNA_emp","Hrs_CNA_ctr",
    "Hrs_NAtrn","Hrs_NAtrn_emp","Hrs_NAtrn_ctr",
    "Hrs_MedAide","Hrs_MedAide_emp","Hrs_MedAide_ctr",
]
for c in _hrs_cols:
    DTYPE_MAP[c] = "float32"


def load_data(csv_path: str) -> pd.DataFrame:
    """Load raw PBJ CSV with optimized dtypes."""
    print(f"Loading {csv_path} ...")
    t0 = time.time()
    df = pd.read_csv(csv_path, dtype=DTYPE_MAP, low_memory=False,
                      encoding="latin-1")
    elapsed = time.time() - t0
    print(f"  Loaded {len(df):,} rows in {elapsed:.1f}s  "
          f"({df.memory_usage(deep=True).sum() / 1e6:.0f} MB)")
    return df


def build_date_dimension(df: pd.DataFrame) -> pd.DataFrame:
    """Parse WorkDate and add time-grain keys."""
    df["Date"] = pd.to_datetime(df["WorkDate"], format="%Y%m%d")
    df["Year"]  = df["Date"].dt.year.astype("int16")
    df["Month"] = df["Date"].dt.to_period("M").astype(str)       # '2025-07'
    df["Week"]  = df["Date"].dt.to_period("W-SAT").astype(str)   # ISO week ending Sat
    # Build quarter key from the Date (not from the raw CY_Qtr which may collide)
    df["Quarter"] = (df["Date"].dt.year.astype(str)
                     + "Q"
                     + df["Date"].dt.quarter.astype(str))         # '2025Q3'
    df["DayOfWeek"] = df["Date"].dt.dayofweek  # 0=Mon
    return df


def compute_daily_metrics(df: pd.DataFrame) -> pd.DataFrame:
    """Compute per-row (daily) staffing metrics."""

    # ── Total hours by staff type ───────────────────────────────────
    df["Total_RN_Hrs"]  = (df["Hrs_RNDON"] + df["Hrs_RNadmin"] + df["Hrs_RN"])
    df["Total_LPN_Hrs"] = (df["Hrs_LPNadmin"] + df["Hrs_LPN"])
    df["Total_CNA_Hrs"] = df["Hrs_CNA"]
    df["Total_Nursing_Hrs"] = (df["Total_RN_Hrs"] + df["Total_LPN_Hrs"]
                               + df["Total_CNA_Hrs"]
                               + df["Hrs_NAtrn"] + df["Hrs_MedAide"])

    # ── Employee vs agency (contract) split ─────────────────────────
    df["Total_Emp_Hrs"] = (
        df["Hrs_RNDON_emp"] + df["Hrs_RNadmin_emp"] + df["Hrs_RN_emp"]
        + df["Hrs_LPNadmin_emp"] + df["Hrs_LPN_emp"]
        + df["Hrs_CNA_emp"]
        + df["Hrs_NAtrn_emp"] + df["Hrs_MedAide_emp"]
    )
    df["Total_Agency_Hrs"] = (
        df["Hrs_RNDON_ctr"] + df["Hrs_RNadmin_ctr"] + df["Hrs_RN_ctr"]
        + df["Hrs_LPNadmin_ctr"] + df["Hrs_LPN_ctr"]
        + df["Hrs_CNA_ctr"]
        + df["Hrs_NAtrn_ctr"] + df["Hrs_MedAide_ctr"]
    )

    # ── HPPD (hours per patient day) ────────────────────────────────
    census = df["MDScensus"].replace(0, np.nan)  # avoid /0
    df["HPPD_Total"] = df["Total_Nursing_Hrs"] / census
    df["HPPD_RN"]    = df["Total_RN_Hrs"]      / census
    df["HPPD_LPN"]   = df["Total_LPN_Hrs"]     / census
    df["HPPD_CNA"]   = df["Total_CNA_Hrs"]     / census

    # ── Agency % by staff type ──────────────────────────────────────
    rn_tot  = df["Total_RN_Hrs"].replace(0, np.nan)
    lpn_tot = df["Total_LPN_Hrs"].replace(0, np.nan)
    cna_tot = df["Total_CNA_Hrs"].replace(0, np.nan)
    nrs_tot = df["Total_Nursing_Hrs"].replace(0, np.nan)

    df["Agency_RN_Hrs"]  = df["Hrs_RNDON_ctr"] + df["Hrs_RNadmin_ctr"] + df["Hrs_RN_ctr"]
    df["Agency_LPN_Hrs"] = df["Hrs_LPNadmin_ctr"] + df["Hrs_LPN_ctr"]
    df["Agency_CNA_Hrs"] = df["Hrs_CNA_ctr"]

    df["Agency_Pct_RN"]    = df["Agency_RN_Hrs"]  / rn_tot
    df["Agency_Pct_LPN"]   = df["Agency_LPN_Hrs"] / lpn_tot
    df["Agency_Pct_CNA"]   = df["Agency_CNA_Hrs"] / cna_tot
    df["Agency_Pct_Total"] = df["Total_Agency_Hrs"] / nrs_tot

    # ── Threshold breach flags (daily) ──────────────────────────────
    df["Below_Min_Total_HPPD"] = (df["HPPD_Total"] < MIN_TOTAL_HPPD).astype("int8")
    df["Below_Min_RN_HPPD"]    = (df["HPPD_RN"]    < MIN_RN_HPPD).astype("int8")
    df["Zero_RN_Day"]          = (df["Total_RN_Hrs"] == 0).astype("int8")

    return df


def aggregate(df: pd.DataFrame, grain: str,
              trailing_weeks: int | None = None) -> pd.DataFrame:
    """
    Aggregate daily rows to the requested grain.
    Returns one row per facility per period.
    """

    # ── Pick the grouping key ───────────────────────────────────────
    if grain == "daily":
        group_key = "Date"
        period_label = df["Date"].dt.strftime("%Y-%m-%d")
    elif grain == "weekly":
        group_key = "Week"
        period_label = df["Week"]
    elif grain == "monthly":
        group_key = "Month"
        period_label = df["Month"]
    elif grain == "quarterly":
        group_key = "Quarter"
        period_label = df["Quarter"]
    else:
        raise ValueError(f"Unknown grain: {grain}")

    df = df.copy()
    df["_period"] = period_label

    # ── Optional trailing-weeks filter ──────────────────────────────
    if trailing_weeks is not None:
        max_date = df["Date"].max()
        cutoff = max_date - pd.Timedelta(weeks=trailing_weeks)
        df = df[df["Date"] > cutoff]
        if df.empty:
            print(f"  WARNING: No data after trailing-weeks filter (cutoff={cutoff})")
            return pd.DataFrame()

    # ── Group and aggregate ─────────────────────────────────────────
    grp = df.groupby(["PROVNUM", "_period"])

    agg = grp.agg(
        PROVNAME       = ("PROVNAME",           "first"),
        CITY           = ("CITY",               "first"),
        STATE          = ("STATE",              "first"),
        COUNTY_NAME    = ("COUNTY_NAME",        "first"),
        COUNTY_FIPS    = ("COUNTY_FIPS",        "first"),
        Days_In_Period = ("Date",               "nunique"),
        Avg_Census     = ("MDScensus",          "mean"),
        Total_RN_Hrs       = ("Total_RN_Hrs",       "sum"),
        Total_LPN_Hrs      = ("Total_LPN_Hrs",      "sum"),
        Total_CNA_Hrs      = ("Total_CNA_Hrs",      "sum"),
        Total_Nursing_Hrs  = ("Total_Nursing_Hrs",   "sum"),
        Total_Emp_Hrs      = ("Total_Emp_Hrs",       "sum"),
        Total_Agency_Hrs   = ("Total_Agency_Hrs",    "sum"),
        Agency_RN_Hrs      = ("Agency_RN_Hrs",       "sum"),
        Agency_LPN_Hrs     = ("Agency_LPN_Hrs",      "sum"),
        Agency_CNA_Hrs     = ("Agency_CNA_Hrs",      "sum"),
        Sum_Census         = ("MDScensus",           "sum"),
        # Breach-day counts (sum of daily flags)
        Days_Below_Min_HPPD = ("Below_Min_Total_HPPD", "sum"),
        Days_Below_Min_RN   = ("Below_Min_RN_HPPD",    "sum"),
        Days_Zero_RN        = ("Zero_RN_Day",           "sum"),
        # Period date range
        Period_Start   = ("Date", "min"),
        Period_End     = ("Date", "max"),
    ).reset_index()

    agg.rename(columns={"_period": "Period"}, inplace=True)
    agg["Grain"] = grain

    # ── Re-derive ratio metrics from aggregated totals ──────────────
    census_sum = agg["Sum_Census"].replace(0, np.nan)
    agg["HPPD_Total"] = agg["Total_Nursing_Hrs"] / census_sum
    agg["HPPD_RN"]    = agg["Total_RN_Hrs"]      / census_sum
    agg["HPPD_LPN"]   = agg["Total_LPN_Hrs"]     / census_sum
    agg["HPPD_CNA"]   = agg["Total_CNA_Hrs"]     / census_sum

    nrs = agg["Total_Nursing_Hrs"].replace(0, np.nan)
    rn  = agg["Total_RN_Hrs"].replace(0, np.nan)
    lpn = agg["Total_LPN_Hrs"].replace(0, np.nan)
    cna = agg["Total_CNA_Hrs"].replace(0, np.nan)

    agg["Agency_Pct_RN"]    = agg["Agency_RN_Hrs"]  / rn
    agg["Agency_Pct_LPN"]   = agg["Agency_LPN_Hrs"] / lpn
    agg["Agency_Pct_CNA"]   = agg["Agency_CNA_Hrs"] / cna
    agg["Agency_Pct_Total"] = agg["Total_Agency_Hrs"] / nrs

    # Fill NaN agency pcts with 0 (no hours = no agency)
    for col in ["Agency_Pct_RN","Agency_Pct_LPN","Agency_Pct_CNA","Agency_Pct_Total"]:
        agg[col] = agg[col].fillna(0)

    # ── Breach rates ────────────────────────────────────────────────
    days = agg["Days_In_Period"].replace(0, np.nan)
    agg["Pct_Days_Below_Min_HPPD"] = agg["Days_Below_Min_HPPD"] / days
    agg["Pct_Days_Below_Min_RN"]   = agg["Days_Below_Min_RN"]   / days
    agg["Pct_Days_Zero_RN"]        = agg["Days_Zero_RN"]        / days

    # ── Agency tier ─────────────────────────────────────────────────
    agg["Agency_Tier"] = pd.cut(
        agg["Agency_Pct_Total"],
        bins=AGENCY_TIER_BINS,
        labels=AGENCY_TIER_LABELS,
        right=False,
    )

    # ── Clean up helper columns ─────────────────────────────────────
    agg.drop(columns=["Sum_Census"], inplace=True)

    return agg



def print_validation_report(df: pd.DataFrame, agg: pd.DataFrame, grain: str):
    """Print summary stats for validation."""
    print("\n" + "=" * 70)
    print(f"  VALIDATION REPORT — grain={grain}")
    print("=" * 70)

    n_facilities = agg["PROVNUM"].nunique()
    n_rows = len(agg)
    n_states = agg["STATE"].nunique()

    print(f"\n  Facilities:  {n_facilities:,}")
    print(f"  Output rows: {n_rows:,}")
    print(f"  States:      {n_states}")
    print(f"  Period range: {agg['Period_Start'].min()} to {agg['Period_End'].max()}")

    print(f"\n  HPPD_Total distribution:")
    print(f"    {agg['HPPD_Total'].describe().to_string()}")

    print(f"\n  HPPD_RN distribution:")
    print(f"    {agg['HPPD_RN'].describe().to_string()}")

    print(f"\n  Agency_Pct_Total distribution:")
    print(f"    {agg['Agency_Pct_Total'].describe().to_string()}")

    # Breach summaries — count distinct facilities with any breach
    fac_below_hppd = agg.loc[agg["Pct_Days_Below_Min_HPPD"] > 0, "PROVNUM"].nunique()
    fac_below_rn   = agg.loc[agg["Pct_Days_Below_Min_RN"] > 0, "PROVNUM"].nunique()
    fac_has_zero   = agg.loc[agg["Pct_Days_Zero_RN"] > 0, "PROVNUM"].nunique()
    print(f"\n  Facilities with any HPPD breach:  {fac_below_hppd:,} ({fac_below_hppd/n_facilities*100:.1f}%)")
    print(f"  Facilities with any RN breach:    {fac_below_rn:,} ({fac_below_rn/n_facilities*100:.1f}%)")
    print(f"  Facilities with any Zero-RN day:  {fac_has_zero:,} ({fac_has_zero/n_facilities*100:.1f}%)")

    # Agency tier counts
    print(f"\n  Agency Tier breakdown:")
    tier_counts = agg["Agency_Tier"].value_counts().sort_index()
    for tier, count in tier_counts.items():
        print(f"    {tier:12s}: {count:>6,}  ({count/n_rows*100:.1f}%)")

    # Top 10 by agency usage
    print(f"\n  Top 10 facilities by Agency %:")
    top = agg.nlargest(10, "Agency_Pct_Total")[
        ["PROVNUM","PROVNAME","STATE","Avg_Census",
         "HPPD_Total","Agency_Pct_Total","Agency_Tier"]
    ]
    print(top.to_string(index=False))
    print("=" * 70)


# ── Supabase integration ──────────────────────────────────────────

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

BATCH_SIZE = 500


def _init_supabase():
    """Initialise the PostgREST client from .env credentials."""
    from dotenv import load_dotenv
    from postgrest import SyncPostgrestClient

    env_path = Path(__file__).parent / ".env"
    load_dotenv(env_path)

    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key or key == "your-service-role-key-here":
        sys.exit("ERROR: Set SUPABASE_URL and SUPABASE_KEY in .env "
                 "(use the service-role key, not the anon key)")

    rest_url = f"{url.rstrip('/')}/rest/v1"
    client = SyncPostgrestClient(rest_url, headers={
        "apikey": key,
        "Authorization": f"Bearer {key}",
    })
    return client


def _clean_row(row: dict) -> dict:
    """Replace NaN/inf with None so JSON serialisation works."""
    return {k: (None if isinstance(v, float) and (math.isnan(v) or math.isinf(v)) else v)
            for k, v in row.items()}


def _batched_upsert(client, table: str, rows: list[dict],
                    on_conflict: str, label: str = ""):
    """Upsert rows in batches with progress reporting."""
    total = len(rows)
    done = 0
    for i in range(0, total, BATCH_SIZE):
        batch = rows[i : i + BATCH_SIZE]
        client.from_(table).upsert(batch, on_conflict=on_conflict).execute()
        done += len(batch)
        print(f"  {label} {done:,}/{total:,} rows", end="\r")
    print()  # newline after progress


def upsert_to_supabase(agg: pd.DataFrame, grain: str):
    """
    Push an aggregated DataFrame to Supabase.
    1. Dedup and upsert facilities (dimension table).
    2. Upsert facility_metrics (fact table).
    """
    if grain == "daily":
        print("  WARNING: daily grain has ~1.3M rows — REST upsert will be slow.")
        print("  Consider loading daily data via Supabase CSV import instead.")

    client = _init_supabase()

    # ── 1. Facilities (dedup) ─────────────────────────────────────
    fac_cols = [c for c in _COL_MAP_FACILITIES if c in agg.columns]
    fac_df = agg[fac_cols].drop_duplicates(subset=["PROVNUM"])
    fac_rows = [_clean_row(r) for r in
                fac_df.rename(columns=_COL_MAP_FACILITIES).to_dict("records")]

    print(f"  Upserting {len(fac_rows):,} facilities …")
    _batched_upsert(client, "facilities", fac_rows,
                    on_conflict="provnum", label="facilities")

    # ── 2. Facility metrics ───────────────────────────────────────
    met_cols = [c for c in _COL_MAP_METRICS if c in agg.columns]
    met_df = agg[met_cols].copy()
    # Convert dates to ISO strings for JSON
    for dc in ["Period_Start", "Period_End"]:
        if dc in met_df.columns:
            met_df[dc] = met_df[dc].astype(str)
    # Convert Agency_Tier from Categorical to string
    if "Agency_Tier" in met_df.columns:
        met_df["Agency_Tier"] = met_df["Agency_Tier"].astype(str)

    met_rows = [_clean_row(r) for r in
                met_df.rename(columns=_COL_MAP_METRICS).to_dict("records")]

    print(f"  Upserting {len(met_rows):,} facility_metrics ({grain}) …")
    _batched_upsert(client, "facility_metrics", met_rows,
                    on_conflict="provnum,grain,period", label=f"metrics({grain})")

    print(f"  Supabase upload complete for grain={grain}.")


def main():
    parser = argparse.ArgumentParser(description="PBJ Data Pipeline")
    parser.add_argument("input_csv", help="Path to raw PBJ daily CSV")
    parser.add_argument("--grain", default="quarterly",
                        choices=["daily","weekly","monthly","quarterly","all"],
                        help="Aggregation grain (default: quarterly)")
    parser.add_argument("--trailing-weeks", type=int, default=None,
                        help="Only include the last N weeks of data")
    parser.add_argument("--output-dir", default=None,
                        help="Output directory (default: ./output)")
    parser.add_argument("--validate", action="store_true",
                        help="Print validation report")
    parser.add_argument("--no-save", action="store_true",
                        help="Skip saving output CSV (useful for validation-only runs)")
    parser.add_argument("--supabase", action="store_true",
                        help="Upsert results to Supabase (requires .env with credentials)")

    args = parser.parse_args()
    output_dir = Path(args.output_dir) if args.output_dir else Path("output")
    output_dir.mkdir(parents=True, exist_ok=True)

    t_start = time.time()

    # ── Load ────────────────────────────────────────────────────────
    df = load_data(args.input_csv)

    # ── Date dimension ──────────────────────────────────────────────
    print("Building date dimension ...")
    df = build_date_dimension(df)

    # ── Daily metrics ───────────────────────────────────────────────
    print("Computing daily metrics ...")
    df = compute_daily_metrics(df)

    # ── Aggregate ───────────────────────────────────────────────────
    grains = ["daily","weekly","monthly","quarterly"] if args.grain == "all" else [args.grain]

    for grain in grains:
        print(f"\nAggregating to {grain} grain ...")
        t0 = time.time()
        agg = aggregate(df, grain, trailing_weeks=args.trailing_weeks)
        elapsed = time.time() - t0
        print(f"  => {len(agg):,} rows in {elapsed:.1f}s")

        if args.validate:
            print_validation_report(df, agg, grain)

        if not args.no_save:
            suffix = f"_{args.trailing_weeks}tw" if args.trailing_weeks else ""
            out_path = output_dir / f"facility_metrics_{grain}{suffix}.csv"
            agg.to_csv(out_path, index=False)
            print(f"  Saved: {out_path}")

        if args.supabase:
            print(f"\nPushing {grain} data to Supabase …")
            upsert_to_supabase(agg, grain)

    total = time.time() - t_start
    print(f"\nDone. Total elapsed: {total:.1f}s")


if __name__ == "__main__":
    main()
