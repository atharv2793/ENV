-- env-21: a DAS that publishes averages every N minutes (2 3 4 5 6 10 12 20 30), and room
-- for the longer periods the collector will build (30-min, 8-hour, 1-day).
-- Additive only: two new tables. No DROP, no ALTER of any existing table or row.
-- Applied only by hand: python -m tools.migrate_db
-- Without this file a 15-min, 1-hour or 1-min DAS works exactly as before; an N-minute
-- DAS keeps its readings in the disk buffer until it is applied.

-- ---------------------------------------------------------------- DAS N-minute values
-- Exactly as the DAS sent them. 1-min values stay in minute_values, 15-min in
-- das_block_values and 1-hour in hourly_values, as before.
CREATE TABLE IF NOT EXISTS das_period_values (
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
CREATE TABLE IF NOT EXISTS period_values (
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

GRANT ALL ON ALL TABLES IN SCHEMA public TO ocems;
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO ocems;
