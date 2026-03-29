-- PBJ Data Platform — Supabase Schema
-- Run this in the Supabase SQL Editor or via MCP

-- ═══════════════════════════════════════════════════════════════════
-- 1. facilities — one row per nursing facility (slowly changing dim)
-- ═══════════════════════════════════════════════════════════════════
CREATE TABLE IF NOT EXISTS facilities (
    provnum          VARCHAR(6)   PRIMARY KEY,
    provname         TEXT         NOT NULL,
    city             TEXT,
    state            VARCHAR(2)   NOT NULL,
    county_name      TEXT,
    county_fips      VARCHAR(5),
    -- Future enrichment columns (nullable until populated)
    bed_count        SMALLINT,
    ownership_type   TEXT,
    chain_name       TEXT,
    overall_star_rating  SMALLINT,
    staffing_star_rating SMALLINT,
    created_at       TIMESTAMPTZ  DEFAULT now(),
    updated_at       TIMESTAMPTZ  DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_facilities_state ON facilities (state);

-- ═══════════════════════════════════════════════════════════════════
-- 2. facility_metrics — time-series metrics per facility × grain × period
-- ═══════════════════════════════════════════════════════════════════
CREATE TABLE IF NOT EXISTS facility_metrics (
    id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    provnum             VARCHAR(6)  NOT NULL REFERENCES facilities (provnum),
    grain               VARCHAR(10) NOT NULL,   -- daily, weekly, monthly, quarterly
    period              TEXT        NOT NULL,    -- e.g. '2025Q3', '2025-07', '2025-W27'
    period_start        DATE,
    period_end          DATE,
    days_in_period      SMALLINT,
    avg_census          REAL,

    -- Hour totals
    total_rn_hrs        REAL,
    total_lpn_hrs       REAL,
    total_cna_hrs       REAL,
    total_nursing_hrs   REAL,
    total_emp_hrs       REAL,
    total_agency_hrs    REAL,
    agency_rn_hrs       REAL,
    agency_lpn_hrs      REAL,
    agency_cna_hrs      REAL,

    -- HPPD ratios
    hppd_total          REAL,
    hppd_rn             REAL,
    hppd_lpn            REAL,
    hppd_cna            REAL,

    -- Agency percentages
    agency_pct_rn       REAL,
    agency_pct_lpn      REAL,
    agency_pct_cna      REAL,
    agency_pct_total    REAL,

    -- Breach counts & rates
    days_below_min_hppd      SMALLINT,
    days_below_min_rn        SMALLINT,
    days_zero_rn             SMALLINT,
    pct_days_below_min_hppd  REAL,
    pct_days_below_min_rn    REAL,
    pct_days_zero_rn         REAL,

    -- Scoring
    agency_tier         VARCHAR(10),   -- Low, Moderate, High, Very High

    created_at          TIMESTAMPTZ DEFAULT now(),

    CONSTRAINT uq_facility_grain_period UNIQUE (provnum, grain, period)
);

-- Query patterns: filter by state+grain, rank by agency usage
CREATE INDEX IF NOT EXISTS idx_fm_state_grain
    ON facility_metrics (grain, provnum);
CREATE INDEX IF NOT EXISTS idx_fm_agency_pct
    ON facility_metrics (agency_pct_total DESC);
CREATE INDEX IF NOT EXISTS idx_fm_grain_period
    ON facility_metrics (grain, period);

-- Join-friendly: covering index for the state lookup via facilities
-- (Supabase will use the FK join + facilities.state index)

-- ═══════════════════════════════════════════════════════════════════
-- 3. updated_at trigger for facilities
-- ═══════════════════════════════════════════════════════════════════
CREATE OR REPLACE FUNCTION update_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_facilities_updated_at ON facilities;
CREATE TRIGGER trg_facilities_updated_at
    BEFORE UPDATE ON facilities
    FOR EACH ROW
    EXECUTE FUNCTION update_updated_at();

-- ═══════════════════════════════════════════════════════════════════
-- 4. Row-Level Security (public read, service-key write)
-- ═══════════════════════════════════════════════════════════════════
ALTER TABLE facilities ENABLE ROW LEVEL SECURITY;
ALTER TABLE facility_metrics ENABLE ROW LEVEL SECURITY;

-- Allow anonymous/public reads
CREATE POLICY "Public read facilities"
    ON facilities FOR SELECT
    USING (true);

CREATE POLICY "Public read facility_metrics"
    ON facility_metrics FOR SELECT
    USING (true);

-- Allow service-role writes (pipeline uses service key)
CREATE POLICY "Service write facilities"
    ON facilities FOR ALL
    USING (auth.role() = 'service_role')
    WITH CHECK (auth.role() = 'service_role');

CREATE POLICY "Service write facility_metrics"
    ON facility_metrics FOR ALL
    USING (auth.role() = 'service_role')
    WITH CHECK (auth.role() = 'service_role');
