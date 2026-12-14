# OCEMS Pipeline (Python)

DAS simulator (Modbus TCP) -> Gateway service (ingest, normalise, store) -> PostgreSQL -> PGAdmin

## 1. Setup
    python -m venv .venv
    .venv\Scripts\activate          (Linux/Mac: source .venv/bin/activate)
    pip install -r requirements.txt

## 2. Database (PostgreSQL)
In PGAdmin Query Tool, run:
    CREATE USER ocems WITH PASSWORD 'ocems';
    CREATE DATABASE ocems OWNER ocems;
Connect to database "ocems" and run sql/schema.sql.

## 3. Start the DAS simulator (Terminal 1, project root)
    python -m das_simulator.main --port 5020

## 4. Start the gateway (Terminal 2, project root)
Windows (PowerShell):
    $env:DB_DSN="postgresql://ocems:ocems@localhost:5432/ocems"
Linux/Mac:
    export DB_DSN="postgresql://ocems:ocems@localhost:5432/ocems"
    python -m gateway.main

## 5. Inspect the DAS with Protocol Inspector (Modbus scanner app)
- Connection: TCP, host 127.0.0.1, port 5020, Unit ID 1
- Holding registers:
  - 999: channel count (should be 31)
  - 998: batch counter (increases every minute)
  - 997: heartbeat (increases every 10 s)
  - 1000, count 58: first channel's latest 1-minute record (ASCII)
- Or run:  python -m tools.inspect_registers --port 5020

## 6. Verify in PGAdmin
Run the queries in tools/verify_queries.sql.

## Register map (common/register_map.py)
- 0 + 4*ch: live float hi, float lo, status code, spare
- 1000 + 60*ch: 1-minute record as 116 ASCII bytes (58 registers)
- 997 heartbeat, 998 batch seq, 999 channel count

Status codes: U valid, C calibration, M maintenance, D fault / no data



                 CONFIG
        config/plant_config.yaml  ──────────────┐
        common/config.py, register_map.py,      │ (shared by both services)
        common/record_format.py                 │
                                                ▼
┌──────────────────────── DAS SIMULATOR (das_simulator/) ───────────────────────┐
│                                                                                │
│  simulator.py        DAS engine (das_engine.py)          modbus_server.py      │
│  ┌──────────────┐    ┌───────────────────────────┐       ┌──────────────────┐  │
│  │ Plant model  │───▶│ O2 correction             │──────▶│ Modbus TCP       │  │
│  │ - drift      │10s │ Live block (10 s)         │ regs  │ server           │  │
│  │ - load follow│    │ 1-min average + validity  │       │ port 5020        │  │
│  │ - noise      │    │ Fixed 115-char records    │       │ unit ID 1        │  │
│  │ - calibration│    │ Heartbeat / batch counter │       └────────┬─────────┘  │
│  │ - outages    │    └───────────────────────────┘                │            │
│  └──────────────┘                                                 │            │
└───────────────────────────────────────────────────────────────────┼────────────┘
                                                                    │ Modbus TCP
                         ┌──────────────────────────┐               │ (holding registers)
                         │ Protocol Inspector /     │◀──────────────┤
                         │ tools/inspect_registers  │  check only   │
                         │ (manual check)           │               │
                         └──────────────────────────┘               │
                                                                    ▼
┌──────────────────────────── GATEWAY (gateway/) ───────────────────────────────┐
│                                                                                │
│  modbus_reader.py     decoder.py              rollup.py          database.py   │
│  ┌──────────────┐    ┌────────────────┐     ┌───────────────┐   ┌───────────┐  │
│  │ Poll every   │───▶│ Parse record   │────▶│ 15-min blocks │──▶│ Insert    │  │
│  │ 5 s          │    │ Check status   │     │ aligned to    │   │ minutes,  │  │
│  │ Read batch   │    │ Convert to IST │     │ :00/:15/:30/  │   │ batches,  │  │
│  │ if stable    │    │ Range check    │     │ :45, 75% rule │   │ blocks    │  │
│  └──────────────┘    └────────────────┘     └───────────────┘   └─────┬─────┘  │
│                                                                       │        │
│  main.py: orchestrates the loop, retries on error, rolls back on failure       │
└───────────────────────────────────────────────────────────────────────┼────────┘
                                                                        │ SQL (psycopg)
                                                                        ▼
┌──────────────────────── POSTGRESQL (database: ocems) ─────────────────────────┐
│                                                                                │
│  minute_readings          block_15min_readings       ingest_batches            │
│  - one row per param      - one row per 15-min       - one row per batch       │
│    per minute               block per param                                    │
│  - value blank if         - average or blank                                   │
│    not usable             - valid / total minutes                              │
│                                                                                │
│  v_daily_availability (view): % of usable minutes per parameter per day        │
└───────────────────────────────────────────────────────────────────────┬────────┘
                                                                        │
                                                                        ▼
                                                      ┌──────────────────────┐
                                                      │ PGAdmin              │
                                                      │ verify queries       │
                                                      │ (tools/verify_*.sql) │
                                                      └──────────────────────┘