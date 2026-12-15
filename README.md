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











# OCEMS Pipeline

Universal Continuous Emission and Effluent Monitoring pipeline.
Reads any DAS over Modbus, stores raw readings, builds 1-minute values and 15-minute
blocks using the state's rules, and stores everything in PostgreSQL.

    DAS (real or simulator)
      -> Modbus TCP / RTU (read-only)            gateway/modbus_source.py
      -> raw readings                            tag_readings
      -> 1-minute values (state minute rule)     gateway/minute.py  -> minute_values
      -> 15-minute blocks (state block rule)     gateway/rollup.py  -> block_15min_readings
      -> reports / availability                  SQL views and queries

Everything that differs between customers is in configuration:

| Folder | What it holds | Changes when |
|---|---|---|
| config/states/ | State rules: flags, thresholds, block length, O2 limit | A new state board |
| config/devices/ | How to read one DAS model: addresses, types, status codes | A new DAS model |
| config/sites/ | One customer: device, state, connection, channel-to-station mapping | Every new customer |

No Python changes are needed for a standard DAS or state.

## Folder structure

    ocems-pipeline/
    ├── README.md
    ├── requirements.txt
    ├── config/
    │   ├── plant_config.yaml          simulator plant (stations, templates, simulation)
    │   ├── states/
    │   │   └── cpcb_mpcb.yaml         Maharashtra / CPCB OCEMS rules
    │   ├── devices/
    │   │   └── simulator.yaml         generated by tools/make_sim_profile.py
    │   └── sites/
    │       └── simulator_site.yaml    generated by tools/make_sim_profile.py
    ├── common/
    │   ├── config.py                  simulator plant config and status codes
    │   ├── state_rules.py             loads state rules
    │   ├── device_profile.py          loads site + device files
    │   ├── register_map.py            simulator Modbus register map
    │   └── record_format.py           simulator 115-character record
    ├── das_simulator/                 test DAS (Modbus TCP server)
    │   ├── simulator.py
    │   ├── das_engine.py
    │   ├── modbus_server.py
    │   └── main.py
    ├── gateway/                       universal receiver
    │   ├── settings.py
    │   ├── modbus_source.py           reads channels from any DAS
    │   ├── minute.py                  1-minute values
    │   ├── rollup.py                  15-minute blocks
    │   ├── collector.py               the service: read, store, minute, block
    │   └── modbus_reader.py           used by the register checker only
    ├── sql/
    │   └── schema.sql
    └── tools/
        ├── make_sim_profile.py        builds the simulator device and site files
        ├── new_site.py                tests a new site before storing anything
        ├── inspect_registers.py       checks the simulator's registers
        └── verify_queries.sql         checks in PGAdmin

## Setup (once)

    python -m venv .venv
    .venv\Scripts\activate
    pip install -r requirements.txt

## How to run (simulator end to end)

Run every command from the project root folder.

**1. Create the database.** In PGAdmin, open the `postgres` Query Tool and run:

    CREATE USER ocems WITH PASSWORD 'ocems';
    CREATE DATABASE ocems OWNER ocems;

If either already exists, skip that line.

**2. Create the tables.** Open a Query Tool on the `ocems` database, paste `sql/schema.sql`, and press F5.
Expect `Query returned successfully`. This step drops earlier test data.

**3. Generate the simulator's device and site files** (once, or after changing `plant_config.yaml`):

    python -m tools.make_sim_profile

**4. Start the DAS simulator** (Terminal 1):

    python -m das_simulator.main --port 5020

Keep this window open. Turn off QuickEdit (title bar, Properties, Options) so output does not freeze.

**5. Test the connection** (Terminal 2, optional but recommended):

    python -m tools.new_site config/sites/simulator_site.yaml

Expect `31/31 channels usable`.

**6. Start the collector** (Terminal 2):

    $env:DB_DSN="postgresql://ocems:ocems@localhost:5432/ocems"
    python -m gateway.collector config/sites/simulator_site.yaml

Expect `stored 31 channels (0 faulty)` every 10 seconds.

**7. Check the results** in PGAdmin (`ocems` Query Tool), using `tools/verify_queries.sql`.
- Raw readings appear within seconds.
- 1-minute values appear within about a minute.
- 15-minute blocks appear after the block has ended plus the grace period (for example, the 15:30 block appears at about 15:47).

**8. Open the receiver console** (Terminal 3, read-only live view of the DAS + stored data):

    streamlit run tools/receiver_ui.py

It shows the industry name, each station's process, pollutants, 1-min/15-min values with flags and timestamps, Modbus register addresses and raw registers, and the rows stored in PostgreSQL.

## Onboarding a real factory (replace `config_ui.py`)

    streamlit run tools/onboarding_ui.py

The wizard collects what a real DAS cannot tell us automatically:
factory name, state rules, timezone, industry, attributes, connection (TCP/RTU),
and per-channel register addresses/status maps/scale/range + station, process,
pollutant and unit. Then: **1. Validate** -> **2. Test connection (read-only)** ->
**3. Save files** (`config/devices/<device>.yaml`, `config/sites/<site>.yaml`).

- Station/process/industry labels typed in the wizard are saved in the site file;
  the collector uses them for `station_metadata` when the DAS has no metadata registers.
- The sidebar **Register scanner** reads holding registers (read-only) and shows raw
  words plus float32 big/little interpretations to help find addresses on an unknown DAS.
- `sql/metadata_schema.sql` must be run once if `station_metadata` does not exist yet.

## How to add a new customer (plug and play)

1. **Get the DAS details** from the vendor's Modbus document or a Protocol Inspector session.
2. **Create the device file** if this DAS model is new. Copy `config/devices/simulator.yaml` as a template, and save it as `config/devices/<model>.yaml`. Fill in the connection, polling, and tags (addresses, data type, word order, scale, status map).
3. **Create the site file**: `config/sites/<customer>.yaml`:

       site:
         name: "Customer plant"
         state: CPCB_MPCB
         timezone: Asia/Kolkata
         device: <model>
       connection:                  # overrides the device's connection (host, port, unit_id)
         host: 192.168.1.50
         port: 502
         unit_id: 1
       channels:
         - {tag: stack1_pm,   station: STACK_BOILER_01, type: STACK,    parameter: PM,   unit: "mg/Nm3"}
         - {tag: stack1_so2,  station: STACK_BOILER_01, type: STACK,    parameter: SO2,  unit: "mg/Nm3"}

4. **Test read-only:**

       python -m tools.new_site config/sites/<customer>.yaml

   Compare the values with the DAS's own screen. Do not store anything until they match.
5. **Run the collector:**

       python -m gateway.collector config/sites/<customer>.yaml

## Status codes

| Code | Meaning | Value stored in minute and block tables |
|---|---|---|
| U | Usable | Yes |
| C | Calibration (span) | No |
| Z | Zero calibration | No |
| M | Maintenance | No |
| D | Calibration drift | No |
| F | Faulty or no data | No |

A minute is valid when valid samples / expected samples >= the state's minute threshold (75%).
A 15-minute block is valid when valid minutes >= the state's block threshold (75% of 15, so 12 minutes).
A block with too few valid minutes is stored as F with a blank value.

## Settings

| Variable | Default | Purpose |
|---|---|---|
| DB_DSN | postgresql://ocems:ocems@localhost:5432/ocems | Database connection |
| MINUTE_LOOKBACK_MIN | 30 | Minutes recomputed each cycle (late data is corrected) |
| BLOCK_LOOKBACK_HOURS | 2 | Hours of blocks recomputed each cycle |

## Known limitations

- **Gaps when the collector is stopped.** Modbus gives only the current value. Time when the collector is not running is lost unless the DAS keeps its own history. The gap shows up as missing minutes and blank blocks, which is the correct result.
- **Clock and timezone.** The state file's timezone sets the block alignment. The availability view uses Asia/Kolkata and must be changed for a different timezone.
- **Status codes are fixed.** The six codes (U, C, Z, M, D, F) are built into the database constraints. A state that uses different codes needs a schema change.
- **Stack O2 correction.** The simulator applies O2 correction inside its DAS. A real DAS normally does this itself. If a real DAS only sends raw values, correction must be added to the collector.
- **Not yet built.** Run-as-service, health monitoring and alerts, and automatic recovery of missed minutes.

## Retired files (delete)

`gateway/main.py`, `gateway/decoder.py`, `gateway/database.py`, `config/device_profile.yaml`, `config/device_profile_sim.yaml`, `sql/tag_schema.sql`.


Code	Flag	     Meaning
0	    U	         Usable (normal, valid reading)
1	    C	         Calibration (span)
2	    M	         Maintenance
3	    F	         Faulty
4	    Z	         Zero calibration
5	    D	         Calibration drift


  SIMULATOR (stands in for a factory DAS)
  ┌─────────────────────────────────────────────┐
  │ plant model → 10-s samples (internal)       │
  │ → O2 correction, status flags               │
  │ → 1-min value per channel (each minute)     │
  │ → 15-min value per channel (each block)     │
  │ → Modbus holding registers, port 5020       │
  └──────────────────────┬──────────────────────┘
                         │ Modbus TCP, read-only
                         ▼
  COLLECTOR (gateway/collector.py)
  ┌─────────────────────────────────────────────┐
  │ read every channel (device + site files)    │
  │ → store 1-min values  → minute_values       │
  │ → store DAS 15-min    → das_block_values    │
  │ → compute our 15-min  → block_15min_readings│
  └──────────────────────┬──────────────────────┘
                         ▼
  PostgreSQL database "ocems"  →  PGAdmin queries / reports


.venv\Scripts\activate
python -m das_simulator.main --port 5020

Terminal 2: check the channels

.venv\Scripts\activate
python -m tools.new_site config/sites/simulator_site.yaml

Terminal 2: collector

$env:DB_DSN="postgresql://ocems:ocems@localhost:5432/ocems"
python -m gateway.collector config/sites/simulator_site.yaml







 

   CONFIG (edit these, not the code)
   ┌────────────────────────────────────────────────────────────────────────┐
   │ scenarios/distillery.yaml        operations, parameters, planned events│
   │ scenarios/sugar.yaml              sugar boiler stack, PM only            │
   │ config/compliance/industries.yaml  limits per industry (PM, pH, COD...) │
   │ config/states/cpcb_mpcb.yaml       flags, 75% rules, 15-min block, grace│
   └───────────────────────────┬────────────────────────────────────────────┘
                               │ tools/build_scenario.py (generates these)
                               ▼
   ┌────────────────────────────────────────────────────────────────────────┐
   │ GENERATED: config/plant_config.yaml                                     │
   │            config/devices/simulator.yaml   (Modbus map)                 │
   │            config/sites/simulator_site.yaml (channels, pollutant, industry)│
   └───────────────────────────┬────────────────────────────────────────────┘
                               │
                               ▼
╔═══════════════ DISTILLERY SIMULATOR (das_simulator/run_scenario.py) ═══════╗
║                                                                           ║
║  simulator.py        plant model: values drift around limit-based targets ║
║         │            (typical 60% of limit, excursions above the limit)     ║
║         ▼                                                                 ║
║  PlannedEvents       applies planned excursions and gaps                  ║
║         ▼                                                                 ║
║  das_engine.py       1-min average (75% rule), 15-min block (12 of 15)    ║
║         ▼                                                                 ║
║  metadata_map.py     industry name, station ID, type, process name        ║
║         ▼                                                                 ║
║  modbus_server.py    Modbus TCP, port 5020, unit 1                        ║
║                      per channel: 1-min value/flag/time, 15-min value/flag/time║
║                      units at 7000+, industry at 8000+, process names 8100+║
╚═══════════════════════════════════╤═══════════════════════════════════════╝
                                    │ Modbus TCP, holding registers, READ ONLY
                                    ▼
   ┌────────────────────────────────────────────────────────────────────────┐
   │ COLLECTOR (gateway/collector.py), every 10 s                            │
   │   modbus_source.py   reads each channel using the device + site files   │
   │                      decodes float32/uint32, status map, range check,   │
   │                      stale check, failed read -> F with reason          │
   │   store new 1-min values once           ──▶ minute_values               │
   │   store logger's 15-min values once     ──▶ das_block_values            │
   │   rollup.py: our 15-min blocks from     ──▶ block_15min_readings        │
   │              minute_values (clock-aligned, 2-min grace)                 │
   └───────────────────────────────────┬────────────────────────────────────┘
                                       ▼
   ┌────────────────────────────────────────────────────────────────────────┐
   │ POSTGRESQL "ocems" (sql/schema.sql)                                     │
   │   minute_values, das_block_values, block_15min_readings                 │
   │   v_daily_availability, v_block_compare (views)                         │
   │   NOT STORED YET: industry name and process labels (Modbus only)         │
   └───────────────────────────────────┬────────────────────────────────────┘
                                       ▼
   ┌────────────────────────────────────────────────────────────────────────┐
   │ COMPLIANCE REPORT (reports/engine.py, tools/report.py)                  │
   │   reads block_15min_readings + industries.yaml                          │
   │   verdict per station, pollutant, day -> reports/out/*.csv              │
   │   tools/check_scenario.py compares verdicts with planned events         │
   └───────────────────────────────────┬────────────────────────────────────┘
                                       ▼
   PGAdmin (tools/verify_queries.sql)      Onboarding UI (tools/onboarding_ui.py)
   checks the database                      tests and saves device/site files

   PLANNED, NOT BUILT: validation gate (tools/validate_site.py) that checks
   industry identity and operation codes before any verdict is issued.