
-- -- 1. Raw readings (as received from the DAS)
-- SELECT read_at, station_id, parameter_code, value, unit, status_code, error
-- FROM tag_readings
-- ORDER BY read_at DESC
-- LIMIT 50;

-- -- 2. 1-minute values, with how many samples arrived out of how many expected
-- SELECT minute_ts, station_id, parameter_code, value, valid_samples, expected_samples, status_code
-- FROM minute_values
-- ORDER BY minute_ts DESC
-- LIMIT 50;

-- -- 3. Blank-not-zero check: must return 0
-- SELECT COUNT(*) AS non_usable_with_value
-- FROM minute_values
-- WHERE status_code <> 'U' AND value IS NOT NULL;

-- -- 4. Calibration and maintenance minutes for one station
-- SELECT minute_ts, parameter_code, value, status_code
-- FROM minute_values
-- WHERE station_id = 'STACK_BOILER_02' AND status_code <> 'U'
-- ORDER BY minute_ts;

-- -- 5. 15-minute blocks
-- SELECT station_id, parameter_code, block_start, block_end, value,
--        valid_minutes, total_minutes, status_code
-- FROM block_15min_readings
-- ORDER BY block_start DESC, station_id
-- LIMIT 50;

-- -- 6. MPCB-style 15-minute report for one stack (all five parameters)
-- SELECT
--     ROW_NUMBER() OVER (ORDER BY block_start)                                  AS "S. No",
--     to_char(block_start AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD HH24:MI')    AS "Time",
--     ROUND(MAX(value) FILTER (WHERE parameter_code = 'PM')::numeric,   2)      AS "PM (mg/Nm3)",
--     ROUND(MAX(value) FILTER (WHERE parameter_code = 'SO2')::numeric,  2)      AS "SO2 (mg/Nm3)",
--     ROUND(MAX(value) FILTER (WHERE parameter_code = 'NOx')::numeric,  2)      AS "NOx (mg/Nm3)",
--     ROUND(MAX(value) FILTER (WHERE parameter_code = 'O2')::numeric,   2)      AS "O2 (%)",
--     ROUND(MAX(value) FILTER (WHERE parameter_code = 'FLOW')::numeric, 0)      AS "FLOW (Nm3/hr)"
-- FROM block_15min_readings
-- WHERE station_id = 'STACK_BOILER_01'
-- GROUP BY block_start
-- ORDER BY block_start;

-- -- 7. Availability per day
-- SELECT * FROM v_daily_availability ORDER BY report_day DESC, station_id;



-- Checking queries for the "ocems" Query Tool. Run one at a time.

-- 1. Latest 1-minute values from the DAS
SELECT minute_ts, station_id, parameter_code,
       ROUND(value::numeric, 2) AS value, unit, status_code
FROM minute_values
ORDER BY minute_ts DESC, station_id, parameter_code
LIMIT 62;

-- 2. Minutes per channel: should grow by 1 each minute, with no duplicates
SELECT COUNT(*) AS rows, COUNT(DISTINCT minute_ts) AS minutes,
       MIN(minute_ts) AS first_minute, MAX(minute_ts) AS last_minute
FROM minute_values;

-- 3. Gaps: a channel whose minute skipped a minute (should return no rows)
SELECT station_id, parameter_code, prev_ts, minute_ts
FROM (
    SELECT station_id, parameter_code, minute_ts,
           LAG(minute_ts) OVER (PARTITION BY station_id, parameter_code ORDER BY minute_ts) AS prev_ts
    FROM minute_values
) t
WHERE prev_ts IS NOT NULL AND minute_ts - prev_ts > INTERVAL '1 minute'
ORDER BY minute_ts DESC;

-- 4. Non-usable minutes (calibration, maintenance, drift, faulty) and their values
SELECT minute_ts, station_id, parameter_code, value, status_code
FROM minute_values
WHERE status_code <> 'U'
ORDER BY minute_ts DESC
LIMIT 100;

-- 5. Blank-not-zero check: must return 0
SELECT COUNT(*) AS non_usable_with_value
FROM minute_values
WHERE status_code <> 'U' AND value IS NOT NULL;

-- 6. 15-minute values published by the DAS
SELECT block_start, block_end, station_id, parameter_code,
       ROUND(value::numeric, 2) AS value, unit, status_code
FROM das_block_values
ORDER BY block_start DESC, station_id, parameter_code
LIMIT 50;

-- 7. 15-minute blocks computed by us (after the grace period)
SELECT block_start, block_end, station_id, parameter_code,
       ROUND(value::numeric, 2) AS value, valid_minutes, total_minutes, status_code
FROM block_15min_readings
ORDER BY block_start DESC, station_id, parameter_code
LIMIT 50;

-- 8. DAS block next to our block, with the difference (should be close to 0)
SELECT block_start, station_id, parameter_code,
       das_value, computed_value, difference, das_status, computed_status
FROM v_block_compare
ORDER BY block_start DESC, station_id, parameter_code
LIMIT 50;

-- 9. MPCB-style 15-minute report for one stack, from the DAS block values
SELECT
    ROW_NUMBER() OVER (ORDER BY block_start)                                AS "S. No",
    to_char(block_start AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD HH24:MI')  AS "Time",
    ROUND(MAX(value) FILTER (WHERE parameter_code = 'PM')::numeric,   2)   AS "PM (mg/Nm3)",
    ROUND(MAX(value) FILTER (WHERE parameter_code = 'SO2')::numeric,  2)   AS "SO2 (mg/Nm3)",
    ROUND(MAX(value) FILTER (WHERE parameter_code = 'NOx')::numeric,  2)   AS "NOx (mg/Nm3)",
    ROUND(MAX(value) FILTER (WHERE parameter_code = 'O2')::numeric,   2)   AS "O2 (%)",
    ROUND(MAX(value) FILTER (WHERE parameter_code = 'FLOW')::numeric, 0)   AS "FLOW (Nm3/hr)"
FROM das_block_values
WHERE station_id = 'STACK_BOILER_01'
GROUP BY block_start
ORDER BY block_start DESC
LIMIT 50;

-- 10. Daily availability per station and parameter
SELECT * FROM v_daily_availability ORDER BY report_day DESC, station_id, parameter_code;

-- 11. Units per channel (one row per station and parameter)
SELECT DISTINCT station_id, station_type, parameter_code, unit
FROM minute_values
ORDER BY station_id, parameter_code;

-- 12. Tables and views present in the database
SELECT table_name FROM information_schema.tables
WHERE table_schema = 'public' ORDER BY table_name;