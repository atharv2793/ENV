-- env-20: new collector (any Modbus DAS: instant, 1-min, 15-min, 1-hour; status codes or bits).
-- Additive only: no DROP, no destructive ALTER, no existing column or constraint changed.
-- Applied only by hand: python -m tools.migrate_db
-- The collector works without this file (it checks which columns exist and falls back).

-- ---------------------------------------------------------------- provenance on existing tables
-- das_value   : the number exactly as the DAS sent it, kept for every flag (value stays NULL
--               unless the flag is U, as before) -- "store the raw value, mark it invalid"
-- source      : 'das' (published by the DAS) or 'collector' (averaged by us from DAS data)
-- sequence    : DAS sequence / heartbeat counter at read time, when the DAS has one
-- raw_status  : the status register as read (code or bit word) before it became a flag
-- received_at : when the collector read it from the DAS (may be earlier than computed_at
--               when the value waited in the disk buffer)
ALTER TABLE minute_values ADD COLUMN IF NOT EXISTS das_value   DOUBLE PRECISION;
ALTER TABLE minute_values ADD COLUMN IF NOT EXISTS source      VARCHAR(12) NOT NULL DEFAULT 'das';
ALTER TABLE minute_values ADD COLUMN IF NOT EXISTS sequence    BIGINT;
ALTER TABLE minute_values ADD COLUMN IF NOT EXISTS raw_status  BIGINT;
ALTER TABLE minute_values ADD COLUMN IF NOT EXISTS received_at TIMESTAMPTZ;

ALTER TABLE das_block_values ADD COLUMN IF NOT EXISTS das_value   DOUBLE PRECISION;
ALTER TABLE das_block_values ADD COLUMN IF NOT EXISTS source      VARCHAR(12) NOT NULL DEFAULT 'das';
ALTER TABLE das_block_values ADD COLUMN IF NOT EXISTS sequence    BIGINT;
ALTER TABLE das_block_values ADD COLUMN IF NOT EXISTS raw_status  BIGINT;
ALTER TABLE das_block_values ADD COLUMN IF NOT EXISTS received_at TIMESTAMPTZ;

-- ---------------------------------------------------------------- hourly values
-- From a DAS that publishes 1-hour averages (source 'das'), or made by the collector from
-- 15-minute blocks (source 'collector': valid with at least 3 of 4 valid blocks).
CREATE TABLE IF NOT EXISTS hourly_values (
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
CREATE TABLE IF NOT EXISTS ingestion_gaps (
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
CREATE TABLE IF NOT EXISTS rejected_readings (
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

GRANT ALL ON ALL TABLES IN SCHEMA public TO ocems;
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO ocems;
