-- One row per parameter per 1-minute record (blank value when invalid, never zero)
CREATE TABLE IF NOT EXISTS minute_readings (
    id              BIGSERIAL PRIMARY KEY,
    record_seq      BIGINT       NOT NULL,
    batch_seq       INTEGER      NOT NULL,
    station_id      VARCHAR(20)  NOT NULL,
    monitoring_type VARCHAR(10)  NOT NULL,
    channel         CHAR(2)      NOT NULL,
    parameter_code  VARCHAR(15)  NOT NULL,
    parameter_id    VARCHAR(16)  NOT NULL,
    analyser_id     VARCHAR(15)  NOT NULL,
    minute_ts       TIMESTAMPTZ  NOT NULL,
    value           DOUBLE PRECISION NULL,
    unit            VARCHAR(16)  NOT NULL,
    status_code     CHAR(1)      NOT NULL CHECK (status_code IN ('U', 'C', 'M', 'D')),
    out_of_range    BOOLEAN      NOT NULL DEFAULT FALSE,
    raw_record      VARCHAR(115) NOT NULL,
    ingested_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uq_minute UNIQUE (station_id, parameter_code, minute_ts),
    CONSTRAINT chk_value_only_when_valid CHECK (status_code = 'U' OR value IS NULL)
);

CREATE INDEX IF NOT EXISTS idx_minute_ts ON minute_readings (minute_ts);

-- 15-minute block averages built from valid minutes
CREATE TABLE IF NOT EXISTS block_15min_readings (
    id              BIGSERIAL PRIMARY KEY,
    station_id      VARCHAR(20)  NOT NULL,
    monitoring_type VARCHAR(10)  NOT NULL,
    parameter_code  VARCHAR(15)  NOT NULL,
    unit            VARCHAR(16)  NOT NULL,
    block_start     TIMESTAMPTZ  NOT NULL,
    block_end       TIMESTAMPTZ  NOT NULL,
    value           DOUBLE PRECISION NULL,
    valid_minutes   SMALLINT     NOT NULL,
    total_minutes   SMALLINT     NOT NULL,
    status_code     CHAR(1)      NOT NULL CHECK (status_code IN ('U', 'D')),
    computed_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uq_block UNIQUE (station_id, parameter_code, block_start)
);

-- One row per ingested DAS batch (useful for proving nothing was skipped)
CREATE TABLE IF NOT EXISTS ingest_batches (
    id           BIGSERIAL PRIMARY KEY,
    batch_seq    INTEGER     NOT NULL,
    record_count INTEGER     NOT NULL,
    received_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Daily data availability per parameter (1440 minutes per day)
CREATE OR REPLACE VIEW v_daily_availability AS
SELECT
    station_id,
    parameter_code,
    (minute_ts AT TIME ZONE 'Asia/Kolkata')::date AS report_day,
    COUNT(*)                                                                   AS minutes_recorded,
    COUNT(*) FILTER (WHERE status_code = 'U' AND value IS NOT NULL)            AS valid_minutes,
    ROUND(100.0 * COUNT(*) FILTER (WHERE status_code = 'U' AND value IS NOT NULL) / 1440, 2) AS availability_pct
FROM minute_readings
GROUP BY station_id, parameter_code, report_day;

