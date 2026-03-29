"""
CMScout — SNF Staffing Intelligence Platform
MVP v1.0

Setup:
    pip install streamlit supabase pandas

Environment variables (create a .env file or set in Streamlit Cloud secrets):
    SUPABASE_URL=https://your-project-id.supabase.co
    SUPABASE_ANON_KEY=your-anon-key-here

Run:
    streamlit run app.py
"""

import os
import streamlit as st
import pandas as pd
from supabase import create_client, Client
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------

SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://myzfptsxrnzrzwzkzisj.supabase.co")
SUPABASE_ANON_KEY = os.environ.get(
    "SUPABASE_ANON_KEY",
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6Im15emZwdHN4cm56cnp3emt6aXNqIiwicm9sZSI6ImFub24iLCJpYXQiOjE3NzQ3OTI3MzUsImV4cCI6MjA5MDM2ODczNX0.9XFbWNolQtQmif-ePUC8IXn7BCpPunWAxunUwp54Foc"
)

PAGE_SIZE = 500  # max rows to pull per query

# Column display config: (internal_name, display_label, format_hint)
DISPLAY_COLUMNS = [
    ("provname",            "Facility",          "text"),
    ("city",                "City",              "text"),
    ("state",               "State",             "text"),
    ("bed_count",           "Beds",              "int"),
    ("overall_star_rating", "⭐ Overall",         "star"),
    ("staffing_star_rating","⭐ Staffing",        "star"),
    ("hppd_total",          "HPPD Total",        "float2"),
    ("hppd_rn",             "HPPD RN",           "float2"),
    ("hppd_cna",            "HPPD CNA",          "float2"),
    ("agency_pct_total",    "Agency %",          "pct"),
    ("agency_pct_rn",       "Agency RN %",       "pct"),
    ("agency_pct_cna",      "Agency CNA %",      "pct"),
    ("agency_tier",         "Agency Tier",       "text"),
    ("pct_days_below_min_hppd", "% Days <3.5 HPPD", "pct"),
    ("zero_rn_day",         "Zero-RN Days",      "int"),
    ("provnum",             "CCN",               "text"),
]

AGENCY_TIERS = ["Low (<5%)", "Moderate (5-20%)", "High (20-40%)", "Very High (>40%)"]

ALL_STATES = [
    "AL","AK","AZ","AR","CA","CO","CT","DC","DE","FL","GA","HI","ID","IL","IN",
    "IA","KS","KY","LA","ME","MD","MA","MI","MN","MS","MO","MT","NE","NV","NH",
    "NJ","NM","NY","NC","ND","OH","OK","OR","PA","RI","SC","SD","TN","TX","UT",
    "VT","VA","WA","WV","WI","WY"
]


# ---------------------------------------------------------------------------
# SUPABASE CLIENT
# ---------------------------------------------------------------------------

@st.cache_resource
def get_client() -> Client:
    return create_client(SUPABASE_URL, SUPABASE_ANON_KEY)


# ---------------------------------------------------------------------------
# DATA FETCHING
# ---------------------------------------------------------------------------

@st.cache_data(ttl=3600, show_spinner=False)
def fetch_metrics(
    grain: str,
    period: str,
    states: list,
    agency_tiers: list,
    min_beds: int,
    max_agency_pct: float,
    min_hppd: float,
) -> pd.DataFrame:
    """
    Query facility_metrics joined with facilities.
    Filters applied server-side where possible.
    """
    client = get_client()

    # Build query — join facilities into metrics via provnum
    query = (
        client.table("facility_metrics")
        .select(
            "provnum, grain, period, days_in_period, "
            "hppd_total, hppd_rn, hppd_lpn, hppd_cna, "
            "agency_pct_total, agency_pct_rn, agency_pct_cna, "
            "agency_tier, "
            "pct_days_below_min_hppd, pct_days_below_min_rn, "
            "zero_rn_day, meets_min_hppd, meets_min_rn, "
            "total_nursing_hrs, total_agency_hrs, "
            "facilities(provname, city, state, county_name, "
            "bed_count, ownership_type, chain_name, "
            "overall_star_rating, staffing_star_rating)"
        )
        .eq("grain", grain)
        .eq("period", period)
        .order("agency_pct_total", desc=True)
        .limit(PAGE_SIZE)
    )

    # Agency tier filter
    if agency_tiers and len(agency_tiers) < len(AGENCY_TIERS):
        query = query.in_("agency_tier", agency_tiers)

    response = query.execute()
    rows = response.data

    if not rows:
        return pd.DataFrame()

    # Flatten nested facilities join
    flat = []
    for row in rows:
        fac = row.pop("facilities", {}) or {}
        row.update(fac)
        flat.append(row)

    df = pd.DataFrame(flat)

    # Client-side filters (for fields on facilities table)
    if states:
        df = df[df["state"].isin(states)]
    if min_beds > 0 and "bed_count" in df.columns:
        df = df[df["bed_count"].fillna(0) >= min_beds]
    if max_agency_pct < 100:
        df = df[df["agency_pct_total"].fillna(0) <= max_agency_pct / 100]
    if min_hppd > 0:
        df = df[df["hppd_total"].fillna(0) >= min_hppd]

    return df.reset_index(drop=True)


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_available_periods(grain: str) -> list:
    """Get distinct periods available for a given grain."""
    client = get_client()
    response = (
        client.table("facility_metrics")
        .select("period")
        .eq("grain", grain)
        .order("period", desc=True)
        .execute()
    )
    seen = set()
    periods = []
    for row in response.data:
        p = row["period"]
        if p not in seen:
            seen.add(p)
            periods.append(p)
    return periods


# ---------------------------------------------------------------------------
# FORMATTING HELPERS
# ---------------------------------------------------------------------------

def format_df_for_display(df: pd.DataFrame) -> pd.DataFrame:
    """Select and format columns for the results table."""
    available = [c for c in DISPLAY_COLUMNS if c[0] in df.columns]
    cols = [c[0] for c in available]
    labels = {c[0]: c[1] for c in available}
    fmt = {c[0]: c[2] for c in available}

    out = df[cols].copy()
    out.rename(columns=labels, inplace=True)

    # Format values
    for internal, label, hint in available:
        if label not in out.columns:
            continue
        if hint == "pct":
            out[label] = out[label].apply(
                lambda x: f"{x*100:.1f}%" if pd.notna(x) else "—"
            )
        elif hint == "float2":
            out[label] = out[label].apply(
                lambda x: f"{x:.2f}" if pd.notna(x) else "—"
            )
        elif hint == "float1":
            out[label] = out[label].apply(
                lambda x: f"{x:.1f}" if pd.notna(x) else "—"
            )
        elif hint == "star":
            out[label] = out[label].apply(
                lambda x: "★" * int(x) if pd.notna(x) and x > 0 else "—"
            )
        elif hint == "int":
            out[label] = out[label].apply(
                lambda x: str(int(x)) if pd.notna(x) else "—"
            )

    return out


def tier_color(tier: str) -> str:
    colors = {
        "Low (<5%)":        "#22c55e",
        "Moderate (5-20%)": "#f59e0b",
        "High (20-40%)":    "#ef4444",
        "Very High (>40%)": "#7f1d1d",
    }
    return colors.get(tier, "#6b7280")


# ---------------------------------------------------------------------------
# PAGE LAYOUT
# ---------------------------------------------------------------------------

def render_header():
    st.markdown("""
    <style>
        @import url('https://fonts.googleapis.com/css2?family=DM+Mono:wght@400;500&family=DM+Sans:wght@300;400;500;600&display=swap');

        html, body, [class*="css"] {
            font-family: 'DM Sans', sans-serif;
        }

        .cmscout-header {
            display: flex;
            align-items: baseline;
            gap: 12px;
            margin-bottom: 4px;
        }

        .cmscout-logo {
            font-family: 'DM Mono', monospace;
            font-size: 28px;
            font-weight: 500;
            color: #0f172a;
            letter-spacing: -1px;
        }

        .cmscout-logo span {
            color: #2563eb;
        }

        .cmscout-tagline {
            font-size: 13px;
            color: #64748b;
            font-weight: 400;
            letter-spacing: 0.02em;
        }

        .metric-card {
            background: #f8fafc;
            border: 1px solid #e2e8f0;
            border-radius: 8px;
            padding: 16px 20px;
            text-align: center;
        }

        .metric-value {
            font-family: 'DM Mono', monospace;
            font-size: 24px;
            font-weight: 500;
            color: #0f172a;
        }

        .metric-label {
            font-size: 11px;
            color: #94a3b8;
            text-transform: uppercase;
            letter-spacing: 0.08em;
            margin-top: 4px;
        }

        .tier-badge {
            display: inline-block;
            padding: 2px 10px;
            border-radius: 99px;
            font-size: 11px;
            font-weight: 500;
            font-family: 'DM Mono', monospace;
        }

        .filter-section {
            background: #f8fafc;
            border: 1px solid #e2e8f0;
            border-radius: 8px;
            padding: 16px;
            margin-bottom: 16px;
        }

        div[data-testid="stDataFrame"] {
            border: 1px solid #e2e8f0;
            border-radius: 8px;
            overflow: hidden;
        }

        .stDownloadButton button {
            background: #2563eb;
            color: white;
            border: none;
            font-family: 'DM Mono', monospace;
            font-size: 13px;
        }

        footer {visibility: hidden;}
        #MainMenu {visibility: hidden;}
    </style>

    <div class="cmscout-header">
        <div class="cmscout-logo">CM<span>Scout</span></div>
        <div class="cmscout-tagline">SNF Staffing Intelligence — Powered by CMS PBJ Data</div>
    </div>
    <hr style="border: none; border-top: 1px solid #e2e8f0; margin: 8px 0 24px 0;">
    """, unsafe_allow_html=True)


def render_summary_metrics(df: pd.DataFrame):
    if df.empty:
        return

    col1, col2, col3, col4 = st.columns(4)

    def card(col, value, label):
        col.markdown(f"""
        <div class="metric-card">
            <div class="metric-value">{value}</div>
            <div class="metric-label">{label}</div>
        </div>
        """, unsafe_allow_html=True)

    card(col1, f"{len(df):,}", "Facilities")
    card(col2, f"{df['hppd_total'].mean():.2f}" if "hppd_total" in df else "—", "Avg HPPD")
    card(col3,
         f"{df['agency_pct_total'].mean()*100:.1f}%" if "agency_pct_total" in df else "—",
         "Avg Agency %")
    card(col4,
         f"{int(df['zero_rn_day'].sum())}" if "zero_rn_day" in df else "—",
         "Total Zero-RN Days")

    st.markdown("<br>", unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# MAIN APP
# ---------------------------------------------------------------------------

def main():
    st.set_page_config(
        page_title="CMScout — SNF Intelligence",
        page_icon="🏥",
        layout="wide",
        initial_sidebar_state="expanded",
    )

    render_header()

    # -----------------------------------------------------------------------
    # SIDEBAR FILTERS
    # -----------------------------------------------------------------------
    with st.sidebar:
        st.markdown("### 🔍 Filters")

        # Grain selector
        grain = st.selectbox(
            "Time Grain",
            options=["quarterly", "monthly"],
            index=0,
            help="Aggregate staffing metrics by quarter or month"
        )

        # Period selector (dynamic based on grain)
        with st.spinner("Loading periods..."):
            periods = fetch_available_periods(grain)

        if not periods:
            st.error("No data found. Check your Supabase connection.")
            st.stop()

        period = st.selectbox(
            "Period",
            options=periods,
            index=0,
            help="Select the time period to analyze"
        )

        st.markdown("---")

        # Geography
        states = st.multiselect(
            "State(s)",
            options=ALL_STATES,
            default=[],
            help="Leave blank to show all states"
        )

        st.markdown("---")

        # Staffing filters
        st.markdown("**Staffing Filters**")

        min_hppd = st.slider(
            "Min HPPD (Total)",
            min_value=0.0,
            max_value=6.0,
            value=0.0,
            step=0.25,
            help="Filter to facilities at or above this HPPD level"
        )

        st.markdown("---")

        # Agency filters
        st.markdown("**Agency Usage**")

        agency_tiers = st.multiselect(
            "Agency Tier",
            options=AGENCY_TIERS,
            default=[],
            help="Filter by agency dependency tier. Leave blank for all."
        )

        max_agency_pct = st.slider(
            "Max Agency % (Total)",
            min_value=0,
            max_value=100,
            value=100,
            step=5,
            help="Show facilities at or below this agency usage level"
        )

        st.markdown("---")

        # Facility size
        st.markdown("**Facility Size**")

        min_beds = st.number_input(
            "Min Certified Beds",
            min_value=0,
            max_value=500,
            value=0,
            step=10,
            help="Filter to facilities with at least this many beds"
        )

        st.markdown("---")
        st.markdown(
            "<div style='font-size:11px;color:#94a3b8;'>Data: CMS PBJ Public Use File<br>"
            "Refreshed quarterly</div>",
            unsafe_allow_html=True
        )

    # -----------------------------------------------------------------------
    # FETCH DATA
    # -----------------------------------------------------------------------
    with st.spinner("Fetching facilities..."):
        df = fetch_metrics(
            grain=grain,
            period=period,
            states=states,
            agency_tiers=agency_tiers,
            min_beds=min_beds,
            max_agency_pct=max_agency_pct,
            min_hppd=min_hppd,
        )

    # -----------------------------------------------------------------------
    # RESULTS
    # -----------------------------------------------------------------------
    if df.empty:
        st.warning("No facilities match your current filters. Try adjusting the criteria.")
        st.stop()

    render_summary_metrics(df)

    # Results header row
    col_title, col_export = st.columns([3, 1])
    with col_title:
        period_label = f"{period} ({grain})"
        state_label = ", ".join(states) if states else "All States"
        st.markdown(
            f"**{len(df):,} facilities** · {period_label} · {state_label}",
            help=f"Showing up to {PAGE_SIZE} results, sorted by agency usage"
        )

    with col_export:
        export_df = df.copy()
        # Format pct columns for CSV
        for col in ["agency_pct_total", "agency_pct_rn", "agency_pct_cna",
                    "pct_days_below_min_hppd", "pct_days_below_min_rn"]:
            if col in export_df.columns:
                export_df[col] = export_df[col].apply(
                    lambda x: f"{x*100:.2f}%" if pd.notna(x) else ""
                )
        st.download_button(
            label="⬇ Export CSV",
            data=export_df.to_csv(index=False),
            file_name=f"cmscout_{period}_{grain}.csv",
            mime="text/csv",
        )

    # Results table
    display_df = format_df_for_display(df)
    st.dataframe(
        display_df,
        use_container_width=True,
        hide_index=True,
        height=600,
    )

    # -----------------------------------------------------------------------
    # FACILITY DETAIL EXPANDER
    # -----------------------------------------------------------------------
    st.markdown("---")
    st.markdown("### Facility Detail")

    facility_options = df.apply(
        lambda r: f"{r.get('provname','Unknown')} ({r['provnum']}) — {r.get('city','')}, {r.get('state','')}",
        axis=1
    ).tolist()

    selected = st.selectbox("Select a facility to inspect", options=facility_options)

    if selected:
        idx = facility_options.index(selected)
        row = df.iloc[idx]

        c1, c2, c3 = st.columns(3)

        with c1:
            st.markdown("**Facility Info**")
            st.write(f"**Name:** {row.get('provname','—')}")
            st.write(f"**CCN:** {row.get('provnum','—')}")
            st.write(f"**Location:** {row.get('city','—')}, {row.get('state','—')}")
            st.write(f"**County:** {row.get('county_name','—')}")
            st.write(f"**Beds:** {int(row['bed_count']) if pd.notna(row.get('bed_count')) else '—'}")
            st.write(f"**Ownership:** {row.get('ownership_type','—')}")
            st.write(f"**Chain:** {row.get('chain_name','—') or 'Independent'}")

        with c2:
            st.markdown("**Staffing Metrics**")
            st.write(f"**HPPD Total:** {row.get('hppd_total', 0):.2f}")
            st.write(f"**HPPD RN:** {row.get('hppd_rn', 0):.2f}")
            st.write(f"**HPPD LPN:** {row.get('hppd_lpn', 0):.2f}")
            st.write(f"**HPPD CNA:** {row.get('hppd_cna', 0):.2f}")
            st.write(f"**Agency % (Total):** {row.get('agency_pct_total', 0)*100:.1f}%")
            st.write(f"**Agency % (RN):** {row.get('agency_pct_rn', 0)*100:.1f}%")
            st.write(f"**Agency % (CNA):** {row.get('agency_pct_cna', 0)*100:.1f}%")

        with c3:
            st.markdown("**Risk Signals**")
            star_overall = row.get('overall_star_rating')
            star_staffing = row.get('staffing_star_rating')
            st.write(f"**Overall Rating:** {'★' * int(star_overall) if pd.notna(star_overall) else '—'}")
            st.write(f"**Staffing Rating:** {'★' * int(star_staffing) if pd.notna(star_staffing) else '—'}")
            st.write(f"**Zero-RN Days:** {int(row.get('zero_rn_day', 0))}")
            st.write(f"**Days Below Min HPPD:** {int(row.get('pct_days_below_min_hppd', 0) * row.get('days_in_period', 0))}")
            st.write(f"**Meets Min HPPD:** {'✅' if row.get('meets_min_hppd') else '❌'}")
            st.write(f"**Meets Min RN HPPD:** {'✅' if row.get('meets_min_rn') else '❌'}")
            tier = row.get('agency_tier', '—')
            color = tier_color(tier)
            st.markdown(
                f"**Agency Tier:** <span style='color:{color};font-weight:600'>{tier}</span>",
                unsafe_allow_html=True
            )


if __name__ == "__main__":
    main()
