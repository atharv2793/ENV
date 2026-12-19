-- env-13 platform re-architecture: additive registry, observation, rule-pack and report tables.
-- Does NOT modify or drop the existing DAS compliance tables/views.

ALTER TABLE sites ADD COLUMN IF NOT EXISTS country VARCHAR(80);
ALTER TABLE sites ADD COLUMN IF NOT EXISTS jurisdiction VARCHAR(80);
ALTER TABLE sites ADD COLUMN IF NOT EXISTS rule_pack_version_id BIGINT;
ALTER TABLE sites ADD COLUMN IF NOT EXISTS active_config_version_id BIGINT;

-- ---------------------------------------------------------------- parameter catalog
CREATE TABLE IF NOT EXISTS parameter_catalog (
    code                 VARCHAR(32) PRIMARY KEY,
    name                 VARCHAR(120) NOT NULL,
    unit                 VARCHAR(32) NOT NULL DEFAULT '',
    aliases              JSONB NOT NULL DEFAULT '[]'::jsonb,
    default_aggregation  JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------- registry / hierarchy
CREATE TABLE IF NOT EXISTS process_units (
    id          BIGSERIAL PRIMARY KEY,
    site_id     VARCHAR(40) NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    code        VARCHAR(80) NOT NULL,
    name        VARCHAR(160) NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (site_id, code)
);

CREATE TABLE IF NOT EXISTS monitoring_points (
    id               BIGSERIAL PRIMARY KEY,
    site_id          VARCHAR(40) NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    process_unit_id  BIGINT REFERENCES process_units(id) ON DELETE SET NULL,
    code             VARCHAR(80) NOT NULL,
    name             VARCHAR(160) NOT NULL,
    point_type       VARCHAR(40) NOT NULL,
    metadata         JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (site_id, code)
);

CREATE TABLE IF NOT EXISTS connection_profiles (
    id          BIGSERIAL PRIMARY KEY,
    site_id     VARCHAR(40) NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    name        VARCHAR(120) NOT NULL,
    protocol    VARCHAR(32) NOT NULL,
    config      JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (site_id, name)
);

CREATE TABLE IF NOT EXISTS sources (
    id                     BIGSERIAL PRIMARY KEY,
    site_id                VARCHAR(40) NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    code                   VARCHAR(80) NOT NULL,
    name                   VARCHAR(160) NOT NULL,
    driver                 VARCHAR(40) NOT NULL,
    capability             VARCHAR(20) NOT NULL CHECK (capability IN ('publishing', 'sample')),
    connection_profile_id  BIGINT REFERENCES connection_profiles(id) ON DELETE SET NULL,
    config                 JSONB NOT NULL DEFAULT '{}'::jsonb,
    active                 BOOLEAN NOT NULL DEFAULT TRUE,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (site_id, code)
);

CREATE TABLE IF NOT EXISTS source_points (
    id          BIGSERIAL PRIMARY KEY,
    source_id   BIGINT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    point_key   VARCHAR(80) NOT NULL,
    name        VARCHAR(160) NOT NULL DEFAULT '',
    config      JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (source_id, point_key)
);

CREATE TABLE IF NOT EXISTS monitored_parameters (
    id                   BIGSERIAL PRIMARY KEY,
    site_id              VARCHAR(40) NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    monitoring_point_id  BIGINT NOT NULL REFERENCES monitoring_points(id) ON DELETE CASCADE,
    parameter_code       VARCHAR(32) NOT NULL REFERENCES parameter_catalog(code),
    unit                 VARCHAR(32) NOT NULL DEFAULT '',
    range_min            DOUBLE PRECISION,
    range_max            DOUBLE PRECISION,
    aggregation          JSONB NOT NULL DEFAULT '{}'::jsonb,
    reporting_cadence    JSONB NOT NULL DEFAULT '{}'::jsonb,
    active               BOOLEAN NOT NULL DEFAULT TRUE,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (monitoring_point_id, parameter_code)
);

CREATE TABLE IF NOT EXISTS point_mappings (
    id                     BIGSERIAL PRIMARY KEY,
    source_point_id        BIGINT NOT NULL REFERENCES source_points(id) ON DELETE CASCADE,
    monitored_parameter_id BIGINT NOT NULL REFERENCES monitored_parameters(id) ON DELETE CASCADE,
    transform              JSONB NOT NULL DEFAULT '{}'::jsonb,
    quality_map            JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_primary             BOOLEAN NOT NULL DEFAULT TRUE,
    active                 BOOLEAN NOT NULL DEFAULT TRUE,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (source_point_id, monitored_parameter_id)
);

-- ---------------------------------------------------------------- config versioning
CREATE TABLE IF NOT EXISTS config_versions (
    id           BIGSERIAL PRIMARY KEY,
    site_id      VARCHAR(40) NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    version_no   INTEGER NOT NULL,
    status       VARCHAR(10) NOT NULL CHECK (status IN ('draft', 'active', 'retired')),
    snapshot     JSONB NOT NULL,
    notes        TEXT,
    created_by   VARCHAR(80),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    activated_at TIMESTAMPTZ,
    retired_at   TIMESTAMPTZ,
    UNIQUE (site_id, version_no)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_config_version_active
    ON config_versions (site_id) WHERE status = 'active';

-- ---------------------------------------------------------------- rule packs
CREATE TABLE IF NOT EXISTS rule_packs (
    id          BIGSERIAL PRIMARY KEY,
    code        VARCHAR(80) NOT NULL UNIQUE,
    name        VARCHAR(160) NOT NULL,
    description TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS rule_pack_versions (
    id           BIGSERIAL PRIMARY KEY,
    rule_pack_id BIGINT NOT NULL REFERENCES rule_packs(id) ON DELETE CASCADE,
    version_no   INTEGER NOT NULL,
    status       VARCHAR(10) NOT NULL CHECK (status IN ('draft', 'active', 'retired')),
    definition   JSONB NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    activated_at TIMESTAMPTZ,
    UNIQUE (rule_pack_id, version_no)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_rule_pack_version_active
    ON rule_pack_versions (rule_pack_id) WHERE status = 'active';

-- ---------------------------------------------------------------- report definitions
CREATE TABLE IF NOT EXISTS report_definitions (
    id          BIGSERIAL PRIMARY KEY,
    code        VARCHAR(80) NOT NULL UNIQUE,
    name        VARCHAR(160) NOT NULL,
    description TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS report_definition_versions (
    id                   BIGSERIAL PRIMARY KEY,
    report_definition_id BIGINT NOT NULL REFERENCES report_definitions(id) ON DELETE CASCADE,
    version_no           INTEGER NOT NULL,
    definition           JSONB NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (report_definition_id, version_no)
);

-- ---------------------------------------------------------------- data layers
CREATE TABLE IF NOT EXISTS raw_observations (
    id                 BIGSERIAL PRIMARY KEY,
    site_id            VARCHAR(40) NOT NULL,
    source_id          BIGINT,
    source_point_id    BIGINT,
    source_key         VARCHAR(120) NOT NULL DEFAULT '',
    observed_at        TIMESTAMPTZ NOT NULL,
    received_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    raw_value          DOUBLE PRECISION,
    raw_text           TEXT,
    raw_status         VARCHAR(32),
    raw_unit           VARCHAR(32),
    error              TEXT,
    mapping_version    BIGINT,
    diagnostics        JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_raw_observations_site_time
    ON raw_observations (site_id, observed_at);
CREATE INDEX IF NOT EXISTS idx_raw_observations_source_time
    ON raw_observations (source_id, observed_at);

CREATE TABLE IF NOT EXISTS observations (
    id                     BIGSERIAL PRIMARY KEY,
    site_id                VARCHAR(40) NOT NULL,
    monitored_parameter_id BIGINT NOT NULL REFERENCES monitored_parameters(id) ON DELETE CASCADE,
    observed_at            TIMESTAMPTZ NOT NULL,
    value                  DOUBLE PRECISION,
    unit                   VARCHAR(32) NOT NULL DEFAULT '',
    quality                VARCHAR(24) NOT NULL CHECK (quality IN (
        'valid', 'out_of_range', 'calibration', 'maintenance', 'fault',
        'offline', 'suspect', 'estimated', 'not_applicable')),
    provenance             VARCHAR(24) NOT NULL CHECK (provenance IN (
        'das_published', 'telemetry', 'lab', 'manual', 'gateway_computed')),
    source_kind            VARCHAR(24),
    source_id              BIGINT,
    raw_observation_id     BIGINT,
    config_version_id      BIGINT,
    method                 TEXT,
    lab_reference          TEXT,
    metadata               JSONB NOT NULL DEFAULT '{}'::jsonb,
    received_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    dedupe_key             TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_observations_site_param_time
    ON observations (site_id, monitored_parameter_id, observed_at);

CREATE TABLE IF NOT EXISTS events (
    id                   BIGSERIAL PRIMARY KEY,
    site_id              VARCHAR(40) NOT NULL,
    monitoring_point_id  BIGINT REFERENCES monitoring_points(id) ON DELETE SET NULL,
    source_id            BIGINT,
    event_type           VARCHAR(48) NOT NULL,
    started_at           TIMESTAMPTZ NOT NULL,
    ended_at             TIMESTAMPTZ,
    severity             VARCHAR(16) NOT NULL DEFAULT 'info',
    details              JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_events_site_time ON events (site_id, started_at);

CREATE TABLE IF NOT EXISTS derived_aggregates (
    id                     BIGSERIAL PRIMARY KEY,
    site_id                VARCHAR(40) NOT NULL,
    monitoring_point_id    BIGINT NOT NULL REFERENCES monitoring_points(id) ON DELETE CASCADE,
    parameter_code         VARCHAR(32) NOT NULL,
    unit                   VARCHAR(32) NOT NULL DEFAULT '',
    interval_kind          VARCHAR(24) NOT NULL,
    period_start           TIMESTAMPTZ NOT NULL,
    period_end             TIMESTAMPTZ NOT NULL,
    value                  DOUBLE PRECISION,
    valid_samples          INTEGER NOT NULL DEFAULT 0,
    total_samples          INTEGER NOT NULL DEFAULT 0,
    quality                VARCHAR(24) NOT NULL CHECK (quality IN (
        'valid', 'out_of_range', 'calibration', 'maintenance', 'fault',
        'offline', 'suspect', 'estimated', 'not_applicable')),
    provenance             VARCHAR(24) NOT NULL DEFAULT 'gateway_computed',
    rule_pack_version_id   BIGINT,
    computed_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (site_id, monitoring_point_id, parameter_code, interval_kind, period_start)
);
CREATE INDEX IF NOT EXISTS idx_derived_site_time
    ON derived_aggregates (site_id, period_start);

CREATE TABLE IF NOT EXISTS report_runs (
    id                            BIGSERIAL PRIMARY KEY,
    site_id                       VARCHAR(40) NOT NULL,
    report_definition_version_id  BIGINT,
    config_version_id             BIGINT,
    rule_pack_version_id          BIGINT,
    period_start                  DATE NOT NULL,
    period_end                    DATE NOT NULL,
    generated_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    generated_by                  VARCHAR(80),
    file_name                     VARCHAR(200),
    file_sha256                   VARCHAR(64),
    metadata                      JSONB NOT NULL DEFAULT '{}'::jsonb
);

GRANT ALL ON ALL TABLES IN SCHEMA public TO ocems;
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO ocems;
