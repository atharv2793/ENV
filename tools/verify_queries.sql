-- 1. Latest stored minute records
SELECT minute_ts, station_id, parameter_code, value, unit, status_code
FROM minute_readings
ORDER BY ingested_at DESC
LIMIT 50;

-- 2. Calibration window for STACK_BOILER_02 should show C / M rows with blank values
SELECT minute_ts, parameter_code, value, status_code
FROM minute_readings
WHERE station_id = 'STACK_BOILER_02' AND status_code <> 'U'
ORDER BY minute_ts;

-- 3. Blank-not-zero check: this must return 0
SELECT COUNT(*) AS invalid_with_value
FROM minute_readings
WHERE status_code <> 'U' AND value IS NOT NULL;

-- 4. Out-of-range readings
SELECT minute_ts, station_id, parameter_code, value, unit
FROM minute_readings
WHERE out_of_range
ORDER BY minute_ts DESC;

-- 5. 15-minute block averages
SELECT station_id, parameter_code, block_start, block_end, value, valid_minutes, total_minutes, status_code
FROM block_15min_readings
ORDER BY block_start DESC, station_id
LIMIT 50;

-- 6. Daily availability per parameter
SELECT * FROM v_daily_availability ORDER BY report_day DESC, station_id;

-- 7. Ingestion log
SELECT * FROM ingest_batches ORDER BY id DESC LIMIT 20;