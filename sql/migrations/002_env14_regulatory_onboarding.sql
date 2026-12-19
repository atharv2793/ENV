-- env-14: regulatory master data, factory registry details, compliance assignments/results.
-- Additive only: no DROP, no destructive ALTER. Safe to run on a database that already has
-- sql/schema.sql and 001_env13_platform.sql applied (python -m tools.migrate_db).
--
-- Reused from env-13 (not duplicated):
--   process_units, monitoring_points        factory hierarchy
--   parameter_catalog                       parameter master
--   sources / source_points                 devices (DAS) / device channels
--   point_mappings / monitored_parameters   channel -> monitoring point parameter
--   config_versions                         versioned factory configuration snapshots

-- ---------------------------------------------------------------- companies / sites
CREATE TABLE IF NOT EXISTS companies (
    company_id   VARCHAR(40)  PRIMARY KEY,
    name         VARCHAR(200) NOT NULL,
    identifiers  JSONB        NOT NULL DEFAULT '{}'::jsonb,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ  NOT NULL DEFAULT now()
);

ALTER TABLE sites ADD COLUMN IF NOT EXISTS company_id               VARCHAR(40);
ALTER TABLE sites ADD COLUMN IF NOT EXISTS authority                VARCHAR(200);
ALTER TABLE sites ADD COLUMN IF NOT EXISTS plant_category           VARCHAR(60);
ALTER TABLE sites ADD COLUMN IF NOT EXISTS commissioning_date       DATE;
ALTER TABLE sites ADD COLUMN IF NOT EXISTS production_capacity      DOUBLE PRECISION;
ALTER TABLE sites ADD COLUMN IF NOT EXISTS production_capacity_unit VARCHAR(32);
ALTER TABLE sites ADD COLUMN IF NOT EXISTS identifiers              JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE sites ADD COLUMN IF NOT EXISTS consents                 JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE sites ADD COLUMN IF NOT EXISTS site_attributes          JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE sites ADD COLUMN IF NOT EXISTS onboarding_status        VARCHAR(20);

ALTER TABLE process_units ADD COLUMN IF NOT EXISTS process_category VARCHAR(60);
ALTER TABLE process_units ADD COLUMN IF NOT EXISTS capacity         DOUBLE PRECISION;
ALTER TABLE process_units ADD COLUMN IF NOT EXISTS capacity_unit    VARCHAR(32);
ALTER TABLE process_units ADD COLUMN IF NOT EXISTS attributes       JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE process_units ADD COLUMN IF NOT EXISTS updated_at       TIMESTAMPTZ NOT NULL DEFAULT now();

ALTER TABLE monitoring_points ADD COLUMN IF NOT EXISTS medium      VARCHAR(16);
ALTER TABLE monitoring_points ADD COLUMN IF NOT EXISTS attributes  JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE monitoring_points ADD COLUMN IF NOT EXISTS updated_at  TIMESTAMPTZ NOT NULL DEFAULT now();

ALTER TABLE parameter_catalog ADD COLUMN IF NOT EXISTS kind VARCHAR(16) NOT NULL DEFAULT 'measured';

-- ---------------------------------------------------------------- regulatory master data
CREATE TABLE IF NOT EXISTS regulatory_sources (
    source_id         VARCHAR(80)  PRIMARY KEY,
    title             TEXT         NOT NULL,
    issuer            TEXT,
    document_type     VARCHAR(40),
    reference_no      TEXT,
    publication_date  DATE,
    url               TEXT,
    document_path     TEXT,
    notes             TEXT,
    updated_at        TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS industry_categories (
    code              VARCHAR(40)  PRIMARY KEY,
    name              VARCHAR(200) NOT NULL,
    plant_categories  JSONB        NOT NULL DEFAULT '[]'::jsonb,
    process_categories JSONB       NOT NULL DEFAULT '[]'::jsonb,
    origin            VARCHAR(60),
    updated_at        TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS process_categories (
    code         VARCHAR(60)  PRIMARY KEY,
    name         VARCHAR(200) NOT NULL,
    media        JSONB        NOT NULL DEFAULT '[]'::jsonb,
    point_types  JSONB        NOT NULL DEFAULT '[]'::jsonb,
    industries   JSONB        NOT NULL DEFAULT '[]'::jsonb,
    updated_at   TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS regulatory_attributes (
    key          VARCHAR(80)  PRIMARY KEY,
    label        VARCHAR(200) NOT NULL,
    scope        VARCHAR(20)  NOT NULL CHECK (scope IN ('site', 'process_unit', 'monitoring_point')),
    data_type    VARCHAR(20)  NOT NULL,
    unit         VARCHAR(32)  NOT NULL DEFAULT '',
    definition   JSONB        NOT NULL DEFAULT '{}'::jsonb,
    updated_at   TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS compliance_rules (
    rule_code        VARCHAR(80)  PRIMARY KEY,
    title            TEXT         NOT NULL,
    rule_type        VARCHAR(40)  NOT NULL,
    authority_level  VARCHAR(40)  NOT NULL CHECK (authority_level IN (
        'central_statutory', 'state_specific', 'consent_condition', 'internal_threshold')),
    jurisdiction     VARCHAR(40),
    scope            JSONB        NOT NULL DEFAULT '{}'::jsonb,
    origin           VARCHAR(120),
    updated_at       TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS compliance_rule_versions (
    id                BIGSERIAL    PRIMARY KEY,
    rule_code         VARCHAR(80)  NOT NULL REFERENCES compliance_rules(rule_code) ON DELETE RESTRICT,
    version_no        INTEGER      NOT NULL,
    status            VARCHAR(20)  NOT NULL CHECK (status IN (
        'verified', 'draft', 'illustrative', 'legacy_unverified', 'retired')),
    source_id         VARCHAR(80)  REFERENCES regulatory_sources(source_id),
    clause_ref        TEXT,
    table_ref         TEXT,
    page_ref          TEXT,
    publication_date  DATE,
    effective_from    DATE,
    effective_to      DATE,
    supersedes_version_no INTEGER,
    conditions        JSONB        NOT NULL DEFAULT '{}'::jsonb,
    definition        JSONB        NOT NULL,
    content_sha256    VARCHAR(64)  NOT NULL,
    reviewed_by       VARCHAR(120),
    reviewed_at       DATE,
    notes             TEXT,
    created_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (rule_code, version_no)
);

-- Flattened condition leaves (for querying / audits; the JSONB tree on the version is authoritative)
CREATE TABLE IF NOT EXISTS compliance_rule_conditions (
    id               BIGSERIAL    PRIMARY KEY,
    rule_version_id  BIGINT       NOT NULL REFERENCES compliance_rule_versions(id) ON DELETE CASCADE,
    path             TEXT         NOT NULL,
    attribute_key    VARCHAR(80)  NOT NULL,
    operator         VARCHAR(16)  NOT NULL,
    comparison       JSONB        NOT NULL DEFAULT '{}'::jsonb,
    unit             VARCHAR(32),
    required         BOOLEAN      NOT NULL DEFAULT TRUE,
    source_ref       TEXT
);

CREATE TABLE IF NOT EXISTS compliance_rule_limits (
    id                    BIGSERIAL    PRIMARY KEY,
    rule_version_id       BIGINT       NOT NULL REFERENCES compliance_rule_versions(id) ON DELETE CASCADE,
    requirement_id        VARCHAR(40)  NOT NULL,
    parameter_code        VARCHAR(32)  NOT NULL,
    requirement_kind      VARCHAR(16)  NOT NULL CHECK (requirement_kind IN ('limit', 'range', 'calculated')),
    operator              VARCHAR(8),
    value                 DOUBLE PRECISION,
    min_value             DOUBLE PRECISION,
    max_value             DOUBLE PRECISION,
    min_inclusive         BOOLEAN      NOT NULL DEFAULT TRUE,
    max_inclusive         BOOLEAN      NOT NULL DEFAULT TRUE,
    unit                  VARCHAR(32)  NOT NULL,
    averaging_period      VARCHAR(60),
    reference_conditions  JSONB        NOT NULL DEFAULT '{}'::jsonb,
    monitoring_method     TEXT,
    notes                 TEXT,
    UNIQUE (rule_version_id, requirement_id)
);

CREATE TABLE IF NOT EXISTS compliance_calculations (
    id                      BIGSERIAL    PRIMARY KEY,
    rule_version_id         BIGINT       NOT NULL REFERENCES compliance_rule_versions(id) ON DELETE CASCADE,
    requirement_id          VARCHAR(40)  NOT NULL,
    implementation_id       VARCHAR(60)  NOT NULL,
    inputs                  JSONB        NOT NULL DEFAULT '[]'::jsonb,
    constants               JSONB        NOT NULL DEFAULT '{}'::jsonb,
    output_unit             VARCHAR(32)  NOT NULL,
    rounding                JSONB        NOT NULL DEFAULT '{}'::jsonb,
    formula_text            TEXT,
    UNIQUE (rule_version_id, requirement_id)
);

-- ---------------------------------------------------------------- assignments / results
CREATE TABLE IF NOT EXISTS compliance_assignments (
    id                     BIGSERIAL    PRIMARY KEY,
    assignment_key         TEXT         NOT NULL,
    site_id                VARCHAR(40)  NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    process_unit_code      VARCHAR(80),
    monitoring_point_code  VARCHAR(80)  NOT NULL,
    parameter_code         VARCHAR(32)  NOT NULL,
    rule_code              VARCHAR(80)  NOT NULL,
    rule_version_id        BIGINT       REFERENCES compliance_rule_versions(id),
    verification_status    VARCHAR(20)  NOT NULL,
    status                 VARCHAR(12)  NOT NULL CHECK (status IN ('active', 'superseded', 'revoked')),
    requirement_snapshot   JSONB        NOT NULL,
    explanation            JSONB        NOT NULL DEFAULT '{}'::jsonb,
    config_version_id      BIGINT,
    confirmed_by           VARCHAR(120) NOT NULL,
    confirmed_at           TIMESTAMPTZ  NOT NULL,
    acknowledged_unverified BOOLEAN     NOT NULL DEFAULT FALSE,
    valid_from             TIMESTAMPTZ  NOT NULL DEFAULT now(),
    valid_to               TIMESTAMPTZ,
    created_at             TIMESTAMPTZ  NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_compliance_assignment_active
    ON compliance_assignments (site_id, assignment_key) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_compliance_assignment_point
    ON compliance_assignments (site_id, monitoring_point_code, parameter_code);

CREATE TABLE IF NOT EXISTS compliance_results (
    id                  BIGSERIAL    PRIMARY KEY,
    site_id             VARCHAR(40)  NOT NULL,
    assignment_id       BIGINT       NOT NULL REFERENCES compliance_assignments(id),
    monitoring_point_code VARCHAR(80) NOT NULL,
    parameter_code      VARCHAR(32)  NOT NULL,
    averaging_period    VARCHAR(60)  NOT NULL,
    period_start        TIMESTAMPTZ  NOT NULL,
    period_end          TIMESTAMPTZ  NOT NULL,
    evaluated_value     DOUBLE PRECISION,
    unit                VARCHAR(32),
    limit_snapshot      JSONB        NOT NULL,
    result              VARCHAR(20)  NOT NULL CHECK (result IN (
        'COMPLIANT', 'EXCEEDED', 'NOT_EVALUABLE', 'INSUFFICIENT_DATA', 'NOT_APPLICABLE')),
    reason              TEXT,
    valid_samples       INTEGER      NOT NULL DEFAULT 0,
    total_samples       INTEGER      NOT NULL DEFAULT 0,
    calculation_method  TEXT,
    evaluated_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (assignment_id, averaging_period, period_start)
);
CREATE INDEX IF NOT EXISTS idx_compliance_results_site_time
    ON compliance_results (site_id, period_start);

CREATE TABLE IF NOT EXISTS onboarding_reviews (
    id                 BIGSERIAL    PRIMARY KEY,
    site_id            VARCHAR(40)  NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    config_version_id  BIGINT,
    reviewer           VARCHAR(120) NOT NULL,
    role               VARCHAR(120),
    decision           VARCHAR(20)  NOT NULL,
    notes              TEXT,
    issues             JSONB        NOT NULL DEFAULT '[]'::jsonb,
    created_at         TIMESTAMPTZ  NOT NULL DEFAULT now()
);

GRANT ALL ON ALL TABLES IN SCHEMA public TO ocems;
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO ocems;
