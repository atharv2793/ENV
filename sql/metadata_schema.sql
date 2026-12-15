-- Station labels read from the DAS: industry, station type, and process.
-- One row per station, updated in place when the logger's labels change.
CREATE TABLE IF NOT EXISTS station_metadata (
    station_id    VARCHAR(40)  PRIMARY KEY,
    industry_name VARCHAR(120) NOT NULL,
    station_type  VARCHAR(10)  NOT NULL,
    process_name  VARCHAR(120) NOT NULL,
    read_at       TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- Minute values with their labels, so queries can filter by industry or process
CREATE OR REPLACE VIEW v_minute_labeled AS
SELECT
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
LEFT JOIN station_metadata s ON s.station_id = m.station_id;

GRANT ALL ON station_metadata TO ocems;
GRANT SELECT ON v_minute_labeled TO ocems;