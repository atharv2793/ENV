-- Additive migration: factory / company intro stored in sites.
-- Safe to run on an existing database: it never drops tables or data.
-- Run in the "ocems" database (PGAdmin Query Tool, F5) before starting collectors
-- that use the extended site metadata. `state` remains the state-rules key;
-- `state_name` is the geographic state (e.g. Maharashtra) used for board mapping.

ALTER TABLE sites ADD COLUMN IF NOT EXISTS industry_name VARCHAR(120);
ALTER TABLE sites ADD COLUMN IF NOT EXISTS address       TEXT;
ALTER TABLE sites ADD COLUMN IF NOT EXISTS city          VARCHAR(120);
ALTER TABLE sites ADD COLUMN IF NOT EXISTS district      VARCHAR(120);
ALTER TABLE sites ADD COLUMN IF NOT EXISTS state_name    VARCHAR(120);
ALTER TABLE sites ADD COLUMN IF NOT EXISTS conditions    JSONB NOT NULL DEFAULT '{}'::jsonb;

GRANT ALL ON ALL TABLES IN SCHEMA public TO ocems;
