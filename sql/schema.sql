-- OCEMS schema for a DAS that publishes 1-minute and 15-minute values.
-- Run once in the "ocems" database (Query Tool, F5).
-- WARNING: this drops all existing data in these tables.

-- Views first (they depend on the tables)
DROP VIEW  IF EXISTS v_block_compare;
DROP VIEW  IF EXISTS v_daily_availability;

-- Tables
DROP TABLE IF EXISTS das_block_values;
DROP TABLE IF EXISTS block_15min_readings;
DROP TABLE IF EXISTS minute_values;
DROP TABLE IF EXISTS tag_readings;
DROP TABLE IF EXISTS minute_readings;
DROP TABLE IF EXISTS ingest_batches;

-- 1-minute values as published by the DAS (one row per channel per minute)
CREATE TABLE minute_values (
    id               BIGSERIAL PRIMARY KEY,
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
    CONSTRAINT uq_minute_value UNIQUE (station_id, parameter_code, minute_ts),
    CONSTRAINT chk_minute_value_only_valid CHECK (status_code = 'U' OR value IS NULL)
);
CREATE INDEX idx_minute_ts ON minute_values (minute_ts);

-- 15-minute values as published by the DAS
CREATE TABLE das_block_values (
    id              BIGSERIAL PRIMARY KEY,
    station_id      VARCHAR(40)      NOT NULL,
    station_type    VARCHAR(10)      NOT NULL,
    parameter_code  VARCHAR(15)      NOT NULL,
    unit            VARCHAR(16)      NOT NULL,
    block_start     TIMESTAMPTZ      NOT NULL,
    block_end       TIMESTAMPTZ      NOT NULL,
    value           DOUBLE PRECISION NULL,
    status_code     CHAR(1)          NOT NULL CHECK (status_code IN ('U', 'C', 'Z', 'M', 'D', 'F')),
    computed_at     TIMESTAMPTZ      NOT NULL DEFAULT now(),
    CONSTRAINT uq_das_block UNIQUE (station_id, parameter_code, block_start),
    CONSTRAINT chk_das_block_value CHECK (status_code = 'U' OR value IS NULL)
);

-- 15-minute blocks computed by us from minute_values, using the state's block rule
CREATE TABLE block_15min_readings (
    id              BIGSERIAL PRIMARY KEY,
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
    CONSTRAINT uq_block UNIQUE (station_id, parameter_code, block_start),
    CONSTRAINT chk_block_value_only_valid CHECK (status_code = 'U' OR value IS NULL)
);

-- Daily availability per parameter (1440 minutes per day), from the DAS minute values
CREATE VIEW v_daily_availability AS
SELECT
    station_id,
    parameter_code,
    (minute_ts AT TIME ZONE 'Asia/Kolkata')::date                       AS report_day,
    COUNT(*)                                                            AS minutes_recorded,
    COUNT(*) FILTER (WHERE status_code = 'U')                           AS valid_minutes,
    ROUND(100.0 * COUNT(*) FILTER (WHERE status_code = 'U') / 1440, 2)  AS availability_pct
FROM minute_values
GROUP BY station_id, parameter_code, report_day;

-- DAS block next to our computed block, with the difference
CREATE VIEW v_block_compare AS
SELECT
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
       ON b.station_id     = d.station_id
      AND b.parameter_code = d.parameter_code
      AND b.block_start    = d.block_start;

-- Let the gateway user (ocems) read and write everything
GRANT ALL ON ALL TABLES IN SCHEMA public TO ocems;
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO ocems;



