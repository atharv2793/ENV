-- OCEMS schema. Run once in the "ocems" database (Query Tool, F5).
-- WARNING: this drops all existing data in these tables.
--
-- Every measurement table is keyed by site_id as well as station_id, so several
-- factories can share one database without their stations colliding.

-- Views first (they depend on the tables)
DROP VIEW IF EXISTS v_block_compare;
DROP VIEW IF EXISTS v_daily_availability;
DROP VIEW IF EXISTS v_halfhour_capture;
DROP VIEW IF EXISTS v_minute_labeled;

-- Tables
DROP TABLE IF EXISTS period_values;
DROP TABLE IF EXISTS das_period_values;
DROP TABLE IF EXISTS rejected_readings;
DROP TABLE IF EXISTS ingestion_gaps;
DROP TABLE IF EXISTS hourly_values;
DROP TABLE IF EXISTS upload_log;
DROP TABLE IF EXISTS collector_health;
DROP TABLE IF EXISTS station_metadata;
DROP TABLE IF EXISTS block_15min_readings;
DROP TABLE IF EXISTS das_block_values;
DROP TABLE IF EXISTS minute_values;
DROP TABLE IF EXISTS sites;

-- One row per factory / site
CREATE TABLE sites (
    site_id       VARCHAR(40)  PRIMARY KEY,
    name          VARCHAR(120) NOT NULL,
    state         VARCHAR(20)  NOT NULL,
    timezone      VARCHAR(40)  NOT NULL,
    industry_code VARCHAR(20),
    industry_name VARCHAR(120),
    address       TEXT,
    city          VARCHAR(120),
    district      VARCHAR(120),
    state_name    VARCHAR(120),
    conditions    JSONB        NOT NULL DEFAULT '{}'::jsonb,
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- Station labels stored per site: typed in onboarding or read from the DAS.
CREATE TABLE station_metadata (
    site_id       VARCHAR(40)  NOT NULL,
    station_id    VARCHAR(40)  NOT NULL,
    industry_name VARCHAR(120) NOT NULL,
    station_type  VARCHAR(10)  NOT NULL,
    process_name  VARCHAR(120) NOT NULL,
    read_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (site_id, station_id)
);

-- 1-minute values as published by the DAS (one row per site + channel + minute)
CREATE TABLE minute_values (
    id               BIGSERIAL PRIMARY KEY,
    site_id          VARCHAR(40)      NOT NULL,
    station_id       VARCHAR(40)      NOT NULL,
    station_type     VARCHAR(10)      NOT NULL,
    parameter_code   VARCHAR(15)      NOT NULL,
    unit             VARCHAR(16)      NOT NULL,
    minute_ts        TIMESTAMPTZ      NOT NULL,
    value            DOUBLE PRECISION NULL,
    valid_samples    SMALLINT         NOT NULL,
    expected_samples SMALLINT         NOT NULL,
    status_code      CHAR(1)          NOT NULL CHECK (status_code IN ('U', 'C', 'Z', 'M', 'D', 'F')),
    computed_at      TIMESTAMPTZ      NOT NULL DEFAULT now(),
    -- env-20 (same as sql/migrations/003_env20_collector.sql)
    das_value        DOUBLE PRECISION,
    source           VARCHAR(12)      NOT NULL DEFAULT 'das',
    sequence         BIGINT,
    raw_status       BIGINT,
    received_at      TIMESTAMPTZ,
    CONSTRAINT uq_minute_value UNIQUE (site_id, station_id, parameter_code, minute_ts),
    CONSTRAINT chk_minute_value_only_valid CHECK (status_code = 'U' OR value IS NULL)
);
CREATE INDEX idx_minute_site_ts ON minute_values (site_id, minute_ts);

-- 15-minute values as published by the DAS
CREATE TABLE das_block_values (
    id              BIGSERIAL PRIMARY KEY,
    site_id         VARCHAR(40)      NOT NULL,
    station_id      VARCHAR(40)      NOT NULL,
    station_type    VARCHAR(10)      NOT NULL,
    parameter_code  VARCHAR(15)      NOT NULL,
    unit            VARCHAR(16)      NOT NULL,
    block_start     TIMESTAMPTZ      NOT NULL,
    block_end       TIMESTAMPTZ      NOT NULL,
    value           DOUBLE PRECISION NULL,
    status_code     CHAR(1)          NOT NULL CHECK (status_code IN ('U', 'C', 'Z', 'M', 'D', 'F')),
    computed_at     TIMESTAMPTZ      NOT NULL DEFAULT now(),
    -- env-20 (same as sql/migrations/003_env20_collector.sql)
    das_value       DOUBLE PRECISION,
    source          VARCHAR(12)      NOT NULL DEFAULT 'das',
    sequence        BIGINT,
    raw_status      BIGINT,
    received_at     TIMESTAMPTZ,
    CONSTRAINT uq_das_block UNIQUE (site_id, station_id, parameter_code, block_start),
    CONSTRAINT chk_das_block_value CHECK (status_code = 'U' OR value IS NULL)
);

-- 15-minute blocks computed by the gateway from the DAS's own minute values.
-- This is the audit trail for the DAS's 15-minute register: compare in v_block_compare.
CREATE TABLE block_15min_readings (
    id              BIGSERIAL PRIMARY KEY,
    site_id         VARCHAR(40)      NOT NULL,
    station_id      VARCHAR(40)      NOT NULL,
    monitoring_type VARCHAR(10)      NOT NULL,
    parameter_code  VARCHAR(15)      NOT NULL,
    unit            VARCHAR(16)      NOT NULL,
    block_start     TIMESTAMPTZ      NOT NULL,
    block_end       TIMESTAMPTZ      NOT NULL,
    value           DOUBLE PRECISION NULL,
    valid_minutes   SMALLINT         NOT NULL,
    total_minutes   SMALLINT         NOT NULL,
    status_code     CHAR(1)          NOT NULL CHECK (status_code IN ('U', 'F')),
    computed_at     TIMESTAMPTZ      NOT NULL DEFAULT now(),
    CONSTRAINT uq_block UNIQUE (site_id, station_id, parameter_code, block_start),
    CONSTRAINT chk_block_value_only_valid CHECK (status_code = 'U' OR value IS NULL)
);

-- One row per collector: proves the gateway itself is running and records DAS health.
CREATE TABLE collector_health (
    site_id         VARCHAR(40) NOT NULL,
    device          VARCHAR(60) NOT NULL,
    last_cycle_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_ok_at      TIMESTAMPTZ,
    last_error      TEXT,
    heartbeat       BIGINT,
    minute_seq      BIGINT,
    missed_minutes  INTEGER     NOT NULL DEFAULT 0,
    faulty_channels INTEGER     NOT NULL DEFAULT 0,
    PRIMARY KEY (site_id, device)
);

-- What the uploader has already sent to the CPCB/MPCB portal.
CREATE TABLE upload_log (
    site_id        VARCHAR(40)  NOT NULL,
    station_id     VARCHAR(40)  NOT NULL,
    parameter_code VARCHAR(15)  NOT NULL,
    block_start    TIMESTAMPTZ  NOT NULL,
    status         VARCHAR(10)  NOT NULL CHECK (status IN ('sent', 'failed')),
    attempts       INTEGER      NOT NULL DEFAULT 1,
    last_error     TEXT,
    updated_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (site_id, station_id, parameter_code, block_start)
);

-- Minute values with their labels, so queries can filter by industry or process
CREATE VIEW v_minute_labeled AS
SELECT
    m.site_id,
    m.minute_ts,
    m.station_id,
    s.industry_name,
    s.process_name,
    m.parameter_code,
    m.unit,
    m.value,
    m.valid_samples,
    m.expected_samples,
    m.status_code
FROM minute_values m
LEFT JOIN station_metadata s
       ON s.site_id = m.site_id
      AND s.station_id = m.station_id;

-- Daily availability per parameter.
-- Calibration ('C', 'Z') and maintenance ('M') minutes are removed from the denominator:
-- CPCB says those periods must not count against the data capture rate.
-- 85% is the CPCB requirement on the resulting availability_pct.
CREATE VIEW v_daily_availability AS
SELECT
    m.site_id,
    m.station_id,
    m.parameter_code,
    (m.minute_ts AT TIME ZONE COALESCE(s.timezone, 'Asia/Kolkata'))::date AS report_day,
    COUNT(*)                                              AS minutes_recorded,
    COUNT(*) FILTER (WHERE m.status_code = 'U')           AS valid_minutes,
    COUNT(*) FILTER (WHERE m.status_code = 'C')           AS calibration_minutes,
    COUNT(*) FILTER (WHERE m.status_code = 'Z')           AS zero_calibration_minutes,
    COUNT(*) FILTER (WHERE m.status_code = 'M')           AS maintenance_minutes,
    COUNT(*) FILTER (WHERE m.status_code = 'D')           AS drift_minutes,
    COUNT(*) FILTER (WHERE m.status_code = 'F')           AS fault_minutes,
    ROUND(
        100.0 * COUNT(*) FILTER (WHERE m.status_code = 'U')
        / NULLIF(1440 - COUNT(*) FILTER (WHERE m.status_code IN ('C', 'Z', 'M')), 0), 2
    ) AS availability_pct
FROM minute_values m
LEFT JOIN sites s ON s.site_id = m.site_id
GROUP BY m.site_id, m.station_id, m.parameter_code, report_day;

-- Half-hour capture rule (CPCB): at least 75% valid minutes and no more than
-- one-third missing minutes. Expressed as 22 of 30 valid and at most 10
-- missing. Calibration ('C', 'Z') and maintenance ('M') minutes are excluded
-- from the denominator, so they neither help nor hurt capture.
CREATE VIEW v_halfhour_capture AS
WITH half_hours AS (
    SELECT
        site_id,
        station_id,
        parameter_code,
        date_bin(INTERVAL '30 minutes', minute_ts,
                 TIMESTAMPTZ '2000-01-01 00:00:00+05:30') AS half_hour_start,
        COUNT(*)                                      AS minutes_recorded,
        COUNT(*) FILTER (WHERE status_code = 'U')     AS valid_minutes,
        COUNT(*) FILTER (WHERE status_code = 'C')     AS calibration_minutes,
        COUNT(*) FILTER (WHERE status_code = 'Z')     AS zero_calibration_minutes,
        COUNT(*) FILTER (WHERE status_code = 'M')     AS maintenance_minutes
    FROM minute_values
    GROUP BY site_id, station_id, parameter_code, half_hour_start
)
SELECT
    site_id,
    station_id,
    parameter_code,
    half_hour_start,
    minutes_recorded,
    valid_minutes,
    calibration_minutes,
    zero_calibration_minutes,
    maintenance_minutes,
    (30 - calibration_minutes - zero_calibration_minutes - maintenance_minutes)
        AS effective_minutes,
    (30 - minutes_recorded) AS missing_minutes,
    (CEIL((30 - calibration_minutes - zero_calibration_minutes - maintenance_minutes)
          * 22.0 / 30.0))::int AS required_valid_minutes,
    (30 - calibration_minutes - zero_calibration_minutes - maintenance_minutes > 0
     AND valid_minutes >= CEIL((30 - calibration_minutes - zero_calibration_minutes
                               - maintenance_minutes) * 22.0 / 30.0)
     AND (30 - minutes_recorded) <= FLOOR((30 - calibration_minutes - zero_calibration_minutes
                                          - maintenance_minutes) * 10.0 / 30.0))
        AS half_hour_valid
FROM half_hours;

-- DAS block next to the gateway's recomputed block, with the difference
CREATE VIEW v_block_compare AS
SELECT
    d.site_id,
    d.station_id,
    d.parameter_code,
    d.block_start,
    d.value           AS das_value,
    d.status_code     AS das_status,
    b.value           AS computed_value,
    b.status_code     AS computed_status,
    ROUND(ABS(d.value - b.value)::numeric, 4) AS difference
FROM das_block_values d
LEFT JOIN block_15min_readings b
       ON b.site_id        = d.site_id
      AND b.station_id     = d.station_id
      AND b.parameter_code = d.parameter_code
      AND b.block_start    = d.block_start;

-- ---------------------------------------------------------------- hourly values
-- From a DAS that publishes 1-hour averages (source 'das'), or made by the collector from
-- 15-minute blocks (source 'collector': valid with at least 3 of 4 valid blocks).
CREATE TABLE hourly_values (
    id              BIGSERIAL PRIMARY KEY,
    site_id         VARCHAR(40)      NOT NULL,
    station_id      VARCHAR(40)      NOT NULL,
    station_type    VARCHAR(10)      NOT NULL,
    parameter_code  VARCHAR(15)      NOT NULL,
    unit            VARCHAR(16)      NOT NULL,
    hour_start      TIMESTAMPTZ      NOT NULL,
    hour_end        TIMESTAMPTZ      NOT NULL,
    value           DOUBLE PRECISION NULL,
    das_value       DOUBLE PRECISION NULL,
    status_code     CHAR(1)          NOT NULL CHECK (status_code IN ('U', 'C', 'Z', 'M', 'D', 'F')),
    valid_blocks    SMALLINT         NULL,
    total_blocks    SMALLINT         NULL,
    source          VARCHAR(12)      NOT NULL DEFAULT 'das',
    sequence        BIGINT           NULL,
    raw_status      BIGINT           NULL,
    received_at     TIMESTAMPTZ      NULL,
    computed_at     TIMESTAMPTZ      NOT NULL DEFAULT now(),
    CONSTRAINT uq_hourly_value UNIQUE (site_id, station_id, parameter_code, hour_start),
    CONSTRAINT chk_hourly_value_only_valid CHECK (status_code = 'U' OR value IS NULL)
);
CREATE INDEX IF NOT EXISTS idx_hourly_site_ts ON hourly_values (site_id, hour_start);

-- ---------------------------------------------------------------- gaps with a cause
-- One row per run of missing values, so "why is data missing" has an answer.
-- cause: 'collector_down' (the gap spans a collector restart) or 'not_read' (the collector
-- was running but did not get these values from the DAS).
CREATE TABLE ingestion_gaps (
    id              BIGSERIAL PRIMARY KEY,
    site_id         VARCHAR(40)  NOT NULL,
    station_id      VARCHAR(40)  NOT NULL,
    parameter_code  VARCHAR(15)  NOT NULL,
    period          VARCHAR(4)   NOT NULL,
    gap_start       TIMESTAMPTZ  NOT NULL,
    gap_end         TIMESTAMPTZ  NOT NULL,
    missing         INTEGER      NOT NULL,
    cause           VARCHAR(20)  NOT NULL,
    detected_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uq_ingestion_gap UNIQUE (site_id, station_id, parameter_code, period, gap_start)
);
CREATE INDEX IF NOT EXISTS idx_gaps_site_ts ON ingestion_gaps (site_id, gap_start);

-- ---------------------------------------------------------------- rejected readings
-- Readings the collector refused to store (time in the future, start not on the period
-- boundary), kept with the reason instead of silently dropped.
CREATE TABLE rejected_readings (
    id              BIGSERIAL PRIMARY KEY,
    site_id         VARCHAR(40)  NOT NULL,
    station_id      VARCHAR(40),
    parameter_code  VARCHAR(15),
    period          VARCHAR(4),
    reading_start   TIMESTAMPTZ,
    reason          TEXT         NOT NULL,
    payload         JSONB        NOT NULL DEFAULT '{}'::jsonb,
    rejected_at     TIMESTAMPTZ  NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_rejected_site_ts ON rejected_readings (site_id, rejected_at);

-- ---------------------------------------------------------------- DAS N-minute values
-- Exactly as the DAS sent them. 1-min values stay in minute_values, 15-min in
-- das_block_values and 1-hour in hourly_values, as before.
CREATE TABLE das_period_values (
    id              BIGSERIAL PRIMARY KEY,
    site_id         VARCHAR(40)      NOT NULL,
    station_id      VARCHAR(40)      NOT NULL,
    station_type    VARCHAR(10)      NOT NULL,
    parameter_code  VARCHAR(15)      NOT NULL,
    unit            VARCHAR(16)      NOT NULL,
    period_minutes  SMALLINT         NOT NULL CHECK (period_minutes BETWEEN 2 AND 60),
    period_start    TIMESTAMPTZ      NOT NULL,
    period_end      TIMESTAMPTZ      NOT NULL,
    value           DOUBLE PRECISION NULL,
    das_value       DOUBLE PRECISION NULL,
    status_code     CHAR(1)          NOT NULL CHECK (status_code IN ('U', 'C', 'Z', 'M', 'D', 'F')),
    source          VARCHAR(12)      NOT NULL DEFAULT 'das',
    sequence        BIGINT           NULL,
    raw_status      BIGINT           NULL,
    received_at     TIMESTAMPTZ      NULL,
    computed_at     TIMESTAMPTZ      NOT NULL DEFAULT now(),
    CONSTRAINT uq_das_period_value UNIQUE (site_id, station_id, parameter_code, period_minutes, period_start),
    CONSTRAINT chk_das_period_value_only_valid CHECK (status_code = 'U' OR value IS NULL)
);
CREATE INDEX IF NOT EXISTS idx_das_period_site_ts ON das_period_values (site_id, period_start);

-- ---------------------------------------------------------------- periods built by the collector
-- 30m, 8h, 1d (and later others) made from the stored values. valid_count / expected_count
-- say how much of the period had valid data (e.g. 20 of 24 hours).
CREATE TABLE period_values (
    id              BIGSERIAL PRIMARY KEY,
    site_id         VARCHAR(40)      NOT NULL,
    station_id      VARCHAR(40)      NOT NULL,
    station_type    VARCHAR(10)      NOT NULL,
    parameter_code  VARCHAR(15)      NOT NULL,
    unit            VARCHAR(16)      NOT NULL,
    period_code     VARCHAR(4)       NOT NULL,
    period_start    TIMESTAMPTZ      NOT NULL,
    period_end      TIMESTAMPTZ      NOT NULL,
    value           DOUBLE PRECISION NULL,
    status_code     CHAR(1)          NOT NULL CHECK (status_code IN ('U', 'C', 'Z', 'M', 'D', 'F')),
    valid_count     INTEGER          NULL,
    expected_count  INTEGER          NULL,
    built_from      VARCHAR(4)       NULL,
    source          VARCHAR(12)      NOT NULL DEFAULT 'collector',
    computed_at     TIMESTAMPTZ      NOT NULL DEFAULT now(),
    CONSTRAINT uq_period_value UNIQUE (site_id, station_id, parameter_code, period_code, period_start),
    CONSTRAINT chk_period_value_only_valid CHECK (status_code = 'U' OR value IS NULL)
);
CREATE INDEX IF NOT EXISTS idx_period_values_site_ts ON period_values (site_id, period_code, period_start);

-- Let the gateway user (ocems) read and write everything
GRANT ALL ON ALL TABLES IN SCHEMA public TO ocems;
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO ocems;
