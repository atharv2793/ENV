# OCEMS Pipeline

Universal Continuous Emission and Effluent Monitoring pipeline (CPCB / MPCB rules).

The analyser feeds a DAS. The **DAS computes 1-minute and 15-minute averages internally
and publishes only the completed values over Modbus**. The OCEMS gateway is a read-only
collector: it reads those completed values, stores them in PostgreSQL, audits the DAS's
15-minute arithmetic, tracks collector health, and (optionally) uploads the DAS's
15-minute values to the state portal.

    Analyser -> DAS (1-min + 15-min averages, Modbus registers)
             -> gateway/collector.py  (read-only, every 10 s)
             -> PostgreSQL (minute_values, das_block_values)
             -> audit block_15min_readings + v_block_compare
             -> tools/receiver_ui.py  /  reports  /  PGAdmin

For a DAS that publishes its own averages (every site today) the gateway never averages;
it stores what the DAS sent. Other kinds of DAS are supported too (see "Kinds of DAS"
below): for a DAS that only shows live values the collector makes the 1-minute averages
with the same rules, and it makes 15-minute and 1-hour values the DAS does not publish.

## Requirements

- Python 3.11+
- PostgreSQL 14+ (uses `date_bin`)
- An `ocems` database with `sql/schema.sql` applied

Everything that differs between factories is configuration:

| Folder | What it holds | Changes when |
|---|---|---|
| `config/data_rules.yaml` | Universal data rules (any country): status flags, 75 % thresholds, 15-min block, grace | Rarely (same for every site) |
| `config/devices/` | How to read one DAS model: addresses, datatypes, word order, status codes | A new DAS model |
| PostgreSQL (`config_versions`) | One customer: every DAS, connection, channel-to-station mapping, labels, limits (the master; written by onboarding) | Every new factory |
| `config/sites/` | Older sites' YAML, read only by the one-time import (`tools.import_sites`) | Not any more (no file is written) |

No Python changes are needed for a standard DAS.

## Folder structure

    ocems-pipeline/
    ├── README.md
    ├── requirements.txt
    ├── config/
    │   ├── plant_config.yaml        simulator plant (stations, templates, simulation)
    │   ├── regulatory/              standards library (India) used by "Fill from library" (rules/*.yaml)
    │   ├── data_rules.yaml          flags, 75% rules, 15-min block, grace (universal)
    │   └── sites/<factory>/...      onboarded factory site + device YAML (no demo site)
    ├── common/
    │   ├── device_profile.py        loads site + device files (v2 layout or legacy tags)
    │   ├── state_rules.py           loads the universal data rules (config/data_rules.yaml)
    │   ├── register_map.py          simulator register map (+ status bits, other DAS modes)
    │   ├── averaging.py             averaging rules shared by the simulator DAS and the collector
    │   └── config.py                simulator plant config
    ├── das_simulator/               test DAS (Modbus TCP server)
    │   ├── das_engine.py            internal 1-min / 15-min averaging
    │   ├── simulator.py             plant model
    │   ├── modbus_server.py
    │   ├── main.py                  generic simulator
    ├── gateway/
    │   ├── settings.py              environment settings
    │   ├── modbus_source.py         reads channels from any DAS (one block read per channel)
    │   ├── contract.py              the standard reading every adapter produces
    │   ├── adapters/                one Modbus adapter per kind of DAS: das_averages, instant, period
    │   ├── buffer.py                disk buffer: readings wait here while the database is down
    │   ├── ingester.py              stores standard readings: new values once, gaps as F
    │   ├── collector.py             the service: adapter -> ingester, health, labels
    │   ├── aggregator.py            15-min / 1-hour values the DAS does not publish (needs migration 003)
    │   ├── rollup.py                15-minute audit blocks from the DAS's own minutes
    │   └── metadata_reader.py       station labels from the site file
    ├── sql/schema.sql               tables, indexes, views (drops and recreates)
    └── tools/
        ├── validate_site.py         offline + live validation gate
        ├── new_site.py              quick read-only live check
        ├── onboarding_ui.py         factory wizard + register scanner
        ├── receiver_ui.py           read-only console (DAS + database)
        ├── reports.py               Compliance Report page: site, factory card, Readings tab
        ├── dashboard.py             Period report + Year-on-year tabs (air + water) of the Compliance Report
        ├── dashboard_data.py        dashboard calculations (daily averages, capture, mass, volume)
        ├── seed_demo_history.py     TEST DATA ONLY: simulated history for the dashboard
        └── verify_queries.sql       PGAdmin checks

## Setup

    python -m venv .venv
    .venv\Scripts\activate          (Linux/Mac: source .venv/bin/activate)
    pip install -r requirements.txt

In PGAdmin, create the database once:

    CREATE USER ocems WITH PASSWORD 'ocems';
    CREATE DATABASE ocems OWNER ocems;

Then run `sql/schema.sql` in the `ocems` database Query Tool (F5). **Warning:** it drops
and recreates the tables. On an existing database, apply the additive company-info
migration instead (no data is dropped):

    sql/migrate_add_company_info.sql

## Run the simulator end to end

Run every command from the project root.

Sites come from the database (see "Sites live in the database" below), so every command
takes a `site_id`, never a file.

    # 1. Simulator for one DAS of an activated site (listens on the DAS's own port, e.g. 5020)
    python -m tools.build_site_sim <site_id> [--device DAS2]
    python -m das_simulator.run_site --config-dir .runtime/sim/<site_id>__<DAS> --port 5020

    # 2. Collector for that DAS (Terminal 2); one collector per DAS
    $env:DB_DSN="postgresql://ocems:ocems@localhost:5432/ocems"
    python -m gateway.collector <site_id> [--device DAS2] [--once]

    # 3. Unified console (Terminal 3)
    streamlit run app.py

The simulator publishes exactly at the registers configured for the DAS, and the collector
reads the same configuration from the database. In the UI (**Collector & Simulator**) each
site has one row per DAS: collector and simulator state, last value stored, **Start / Stop
collector** and **Start / Stop simulator** (a real DAS has no simulator buttons). The button to
press next is the highlighted one. A site with several DAS shows "N of M collectors running"
with **Start all** (nothing running), **Start the rest** (some running) and **Stop all**.
Simulators of several sites can run at once; only a port already in use is refused, with
the site and DAS holding it.

To use a real DAS, set its host / port in onboarding Step 7 and activate again.

## Onboarding a factory (rule-driven, env-14)

    streamlit run app.py            # 1. Factory Onboarding -> "Guided onboarding (rule-driven)"

Four responsibilities are kept separate and linked by stable IDs:
factory configuration (company, site, process units, monitoring points),
regulatory master data (`config/regulatory/`, see its README), device configuration
(devices, channels, register addresses) and monitoring data.

| Step | What happens |
|---|---|
| 1 Company & factory | company_id, site_id, timezone, address, state / region, identifiers, consents |
| 2 Industry & plant | industry, plant category, capacity, commissioning date |
| 3 Processes | process units (`process_unit_id`, category, capacity); industry templates are only suggestions |
| 4 Monitoring points | stacks / outlets with a stable `monitoring_point_id`, process unit, discharge |
| 5 Applicability info | only the attributes that candidate rules reference (e.g. location category, pyritic sulphur %) |
| 6 Limits | one row per monitoring point + parameter: **monitor** tick, limit type (max / min / range), value(s), unit. An unticked row keeps its limit but gets no channel in Step 7 and is left out of reports, analytics and Live Monitor (flow channels are always kept for mass / load). *Fill from the standards library* (India) adds library limits (their rule code and source are kept in the site file, not shown); editing one makes it the site's own limit. A parameter that is not in the list (e.g. HCL) can be added here. Step 2 also offers *Other industry* with a typed name |
| 7 Devices & mappings | devices, channels (addresses from vendor document or register scan; synthetic layout only on simulated devices), channel → monitoring point + parameter |
| 8 Test, review & activate | all checks, offline validation with the collector's loader, optional read-only DAS / temporary simulator test, approval, activation |

Activation writes the existing `site.yaml` + device file (so the collector, simulator,
scanner, live monitor and reports work unchanged) plus an `onboarding:` section with the
factory configuration and confirmed assignments. Drafts are saved to
`config/onboarding/<site_id>.json`; an existing site can be imported into a draft. When
PostgreSQL is reachable the registry, regulatory master, versioned config snapshot and
compliance assignments are written too:

    python -m tools.migrate_db                 # applies sql/migrations/*.sql (additive)
    python -m regulatory.rule_validator        # catalogue integrity / governance checks
    python -m unittest discover -s tests -t .  # rule engine, onboarding, export round-trip

Limit values are checked against the government text before they are entered in
`config/regulatory/rules`, so Step 6 needs no acknowledgement and activation shows no
"not verified" warnings.

### Where limits come from (one place)

Reports, the dashboard and the General simulator use **exactly the limits entered in
onboarding Step 6** (stored in the site's active configuration; `regulatory/limits.py`).
The standards library (`config/regulatory`) only **suggests** them: it never blocks a
factory and never picks a value by itself.

- **From the library:** Step 6 offers the limits of the rules that apply; reports show
  "Site limit (library rule <code> v<n>)".
- **Typed from the factory's consent:** for anything the library does not know (an
  industry, plant category or answer that is not listed); reports show "Site limit (entered
  in onboarding)". Step 6 does not show or ask for a source.
- **Cross-check:** a typed limit that differs from a library suggestion for the same point
  and parameter is shown: *looser* = warning, *stricter* = a
  note. The value is never changed.
- **Not in the list = "Other":** Step 2 plant category and every Step 5 answer list have
  **Other (not in the list)** with a box for the real name ("Dairy"). Rules that need one of
  the listed values are then not suggested; nothing becomes an error. "Other industry" works
  the same way (plant details are still asked, for the record). Missing catalogue knowledge
  is only ever a warning or an info line: a factory can always be activated once its points,
  channels and limits are entered.
- A parameter without a limit in Step 6 is shown in reports without a compliance check
  ("No limit entered"); an unticked one is "Not monitored".

Older sites activated before Step 6 held the limits: a channel with a confirmed assignment
uses that rule version; otherwise the applicable catalogue rule, labelled "not yet
confirmed" (re-run onboarding to confirm).

Channel `range_min` / `range_max` (optional) is only the instrument's plausible range
used by the collector to flag faulty readings. Old `min` / `max` keys on channels or
tags are ignored, so a reading above a legal limit is recorded as an exceedance instead
of being dropped as a fault.

## Sites live in the database (env-22)

The database is the master configuration. Activating a site in onboarding stores a new
configuration version (`config_versions`) holding the run-time setup of **every DAS** of
the factory, and points `sites.active_config_version_id` at it. The collector, simulator,
live monitor, dashboard, reports and limits all load the site from there
(`storage/site_config.py`). No site file is written: onboarding Step 8 shows each DAS's
setup as YAML, with a **Download** button when a file is wanted (it is never saved into the
project).

Onboarding Step 8 works on the whole factory:
- a table of every DAS (what it sends, address, poll interval, channels, real or simulated);
- a read-only communication test of one DAS or **Test every DAS**, against the real DAS or
  temporary simulators built from the draft (about 1 minute however many DAS);
- for a site already in the database, **What changes** against the active version (DAS,
  channels, registers, limits) before you update it;
- after activation, **Start collectors** for every DAS that has none (running collectors pick
  up the new version by themselves within about 60 s).

- **Any number of DAS per factory.** Onboarding Step 7 has **Add another DAS**; a further
  simulated DAS gets the next port (5020, 5021 ...). DAS units of different kinds can be
  mixed (e.g. averages + 1-second instant), and one station's parameters may be split over
  several DAS. Refused: two DAS with the same name or the same address, and the same
  station + parameter on two DAS.
- **One collector per DAS:** `python -m gateway.collector <site_id> --device <DAS>` (the
  `--device` can be left out when the site has one DAS). Each has its own buffer
  (`.runtime/buffer/<site>.jsonl` for the first DAS, `<site>__<DAS>.jsonl` for others) and
  stores under the one `site_id`. One DAS going down never stops the others.
- **Database down at start:** the collector uses the last configuration it loaded
  (`.runtime/config_cache/<site_id>.json`) and buffers readings until the database is back.
- **New configuration activated:** a running collector checks every 60 s and reloads by
  itself; a collector whose DAS was removed stops.
- **Changing a site:** Onboarding -> Re-onboard opens the active database version as a
  draft; activating it makes the next version.
- **Older sites:** sites activated before env-22 are listed as *setup incomplete* until they
  are activated again, or imported once from their YAML (the only time YAML is read):

      python -m tools.import_sites            # show what would be imported
      python -m tools.import_sites --apply    # [--site <site_id>] [--force]

## General simulator from an onboarded site

The simulator is parameter-driven, not industry-driven. Simulation reference values live
in `config/compliance/parameters.yaml`; when a channel has a catalogue limit
(`regulatory/limits.py`) the simulation is centred on it.

    # Generate the simulator config of one DAS under .runtime/sim/<site_id>__<DAS>/
    python -m tools.build_site_sim <site_id> [--device DAS2] [--port 5021]

    # Run that generated simulator (same DAS engine and Modbus registers)
    python -m das_simulator.run_site --config-dir .runtime/sim/<site_id>__<DAS> --port 5021

In the unified console (`streamlit run app.py`, **Collector & Simulator**) every simulated
DAS row has **Start simulator**: it builds and runs a General simulator for that DAS on its
own port (the former Sugar/Distillery scenario simulators were removed; the General
simulator covers every industry). **Simulators running** at the bottom lists them all by port.

The sidebar **Register scanner** reads holding (FC3) or input (FC4) registers, honours
the documented address base (0, 1, 40001), and shows raw words plus interpretations for
uint32/int32, all four float32 word orders (ABCD, CDAB, BADC, DCBA).

The same checks are available from the command line:

    python -m tools.validate_site <site_id> [--device DAS2] --offline
    python -m tools.validate_site <site_id> [--device DAS2]

Without `--device` every DAS of the site is checked. Exit code 0 means each DAS is readable
and its usable values match the configuration. Visit
`station_metadata` for the labels (always from the labels typed in the site file during
onboarding; they are never read from DAS registers).

## Compliance Report: readings, period report, year-on-year

`streamlit run app.py` -> **5. Compliance Report** (the former page 6, Environmental Dashboard,
is merged into it). One site selector and one factory card for three tabs:

| Tab | Shows |
|---|---|
| Readings | every 15-minute or 1-minute value in a date range with its limit and compliance, counts, parameter summary, station filter |
| Period report | headline cards, summary by parameter, year-wise / month-wise comparison, charts per parameter, where the high values are, data capture, mass emissions / effluent discharged and pollution load |
| Year-on-year | the selected Indian financial year (April-March) next to the previous one |

The Period report and Year-on-year tabs are built only from the DAS 15-minute values
(`das_block_values`); limits only from the regulatory catalogue.

**Air and water are reported separately.** Each channel's station type decides its medium:
`STACK` = air, `EFFLUENT` = water (ETP outlet). A site with both (e.g. a sugar mill: boiler
stack + ETP) gets an **Air (Stack) | Water (Effluent / ETP)** switch, which applies to all three
tabs; a site with one medium shows it directly. Results of the two media never share a card, table or chart.

| | Air (Stack) | Water (Effluent / ETP) |
|---|---|---|
| Mass | tonnes (`mg/Nm3` x `Nm3/h`) | pollution load in **kg** (`mg/L` x `m3/h`, `m3/d`, `KLD`, `MLD`) |
| Volume | - | **effluent discharged (m3)** = sum of valid 15-min flow values x 15 min |
| Range limits (pH) | - | lowest and highest 15-min values with their times; a value below the range is a breach just like one above it; chart shows each day's lowest-highest band |

Load and volume need a FLOW channel at the ETP outlet; without one the dashboard says so
and shows quality only.

- **Period report** (any From-To range of months; one month = monthly report): headline
  cards (period average green/red against the limit, peak with its time, 15-minute values
  above the limit), summary table, year-wise (financial years) and month-wise tables when
  the range spans them, charts per parameter (daily peak bars + daily average line + limit,
  monthly averages, same month year by year, yearly average with % change, 15-minute values
  above limit per month), "where the high values are" (most polluted day/month, top 10
  days), data capture % (no target applied) and tonnes emitted. Results are cached 60 s.
- **Year-on-year**: the selected Indian financial year (April-March) next to the previous
  one: absolute emissions (tonnes), average concentration, and a comparison table
  (average, exceedance days, data capture, tonnes).

Rules: a day's average uses valid (U) values only; a day with none is "No valid data".
Two separate counts are shown and never mixed: **exceedance days** (daily average outside
the limit) and **15-minute values above the limit** (each valid DAS value compared with the
limit; the catalogue numbers are passed to the query as values, no formulas). A day is an
exceedance when its average breaks the catalogue limit. Tonnes = concentration x flow per 15-minute
block where both are valid, so they need exactly one **FLOW** channel at the same station
(map it in onboarding Step 7) with compatible units (`mg/Nm3` + `Nm3/h`, `mg/m3` + `m3/h`,
`mg/L` + `m3/d` ...). Otherwise the dashboard says why tonnes are not available.

Test data (clearly marked, removable):

    python -m tools.seed_demo_history --site <site_id> --days 400
    python -m tools.seed_demo_history --site <site_id> --clear

The script only fills empty 15-minute blocks and tags its rows with
`computed_at = 2000-01-01`, which is how `--clear` deletes exactly those rows.

## Device profile format (`profile_version: 2`)

A DAS that repeats the same register block per channel is described by one `layout`:

    profile_version: 2
    device:
      name: Vendor DAS
      connection:
        type: tcp                # tcp or rtu
        host: 192.168.1.50
        port: 502
        unit_id: 1
        timeout_s: 3
        address_base: 0          # 0 = protocol offsets, 1 = 1-based, 40001 = 4xxxx
        register: holding        # holding (FC3) or input (FC4)
      polling: {interval_s: 10, retries: 3, backoff_s: 1}
      layout:
        base: 0                  # documented address of channel index 0
        stride: 10               # registers per channel
        value_datatype: float32  # uint16/int16/uint32/int32/float32/float64/int64
        value_word_order: ABCD   # ABCD | CDAB | BADC | DCBA (big/little accepted)
        ts_datatype: uint32
        ts_word_order: ABCD
        status_map: {0: U, 1: C, 2: M, 3: F, 4: Z, 5: D}
        fields:                  # offsets inside a channel block; block_* are optional
          minute_value: 0
          minute_status: 2
          minute_ts: 3
          block_value: 5
          block_status: 7
          block_ts: 8
      registers:                 # optional DAS health registers
        heartbeat: 9000
        minute_seq: 9001
        channel_count: 9002

Channel register = `base + index * stride + field offset - address_base`.

The site file references channels by `index`:

    site:
      site_id: my_factory       # stable DB key; letters/digits/_/- (max 40)
      name: My factory
      timezone: Asia/Kolkata    # (older files also have state: CPCB_MPCB; it is ignored)
      device: vendor_das
      industries: [SUGAR]
      industry_name: "Sugar Industry"
      attributes: {commissioned: after_2014_08_25}
    channels:
      - {index: 0, station: STACK_BOILER_01, type: STACK, process: Boiler,
         parameter: PM, pollutant: PM, unit: mg/Nm3, min: 0, max: 200}

`block_*` fields are optional: a DAS that publishes only 1-minute values is supported.
Legacy `device.tags` files (profile v1) are still accepted.

### What the gateway reads

- **One Modbus request per channel.** The reader fetches one contiguous span covering the
  channel's fields, so value, status and timestamp come from the same response — no torn
  read when the DAS updates registers at a minute boundary.
- **Read-only.** No writes to the DAS.
- **DAS health:** `minute_seq` increments once per completed minute; a jump of more than
  one is logged and counted. `heartbeat` proves the DAS is alive.
- **Range check:** 1-minute values outside the channel's `range_min`/`range_max` are stored
  as faulty (`F`, blank).
- **Disk buffer:** every reading is written to `BUFFER_DIR/<site_id>.jsonl` (default
  `.runtime/buffer`) before the database step and removed only after the database commits.
  While the database is down, readings wait there (also across a collector restart);
  readings older than `BUFFER_MAX_DAYS` (default 7) are dropped with a warning. Page 3 shows
  how many are waiting.
- **Refused readings:** a start time in the future (more than 5 minutes) or not on its
  period boundary is not stored; it is logged (and kept in `rejected_readings` with
  migration 003).

### Kinds of DAS

Set in onboarding Step 7 (device row) or in the device file; leaving them out means today's
behaviour (DAS 1-min + 15-min averages, status codes, Unix seconds).

| Option | Values |
|---|---|
| `das_type` (device) | `das_averages` DAS publishes 1-min (+15-min, +1-hour) values · `instant` live values only, the collector averages polls per minute (75 % of the polls a minute should have) and does not store the polls · `period_15m` only 15-min values · `period_1h` only 1-hour values (onboarding: enter them in the block_* columns) · `period_n` only averages every N minutes, with `period_minutes` N = 2, 3, 4, 5, 6, 10, 12, 15, 20, 30 or 60 (onboarding: 'every N min'; registers in the block_* columns) |
| `status_type` | `code` (status_map) · `bits` with `status_bits`, e.g. `3:F,5:C,6:M,0:U`: first set bit in this order wins; when the U bit is not set the value is F · `none` |
| `ts_format` | `unix` · `unix_ms` · `datetime6` (6 registers Y M D h m s, local time) · `none` (no time register: the collector's clock dates the last completed period) |

Register addresses always come from the vendor's register map (Step 7); they are never
guessed. A channel whose fields are more than 125 registers apart is read in several
requests. Hourly values (made by the collector) are valid with 3 of 4 valid 15-minute
blocks (`hour.min_valid_blocks` in `config/data_rules.yaml`). O2 correction is the DAS's
job; values are stored as sent. Reports show "Not available" for a view finer than the DAS
sends. The general simulator copies the site's kind of DAS (`simulation.das_mode`,
`simulation.status_encoding` in its plant file).
- **Missing minutes:** gaps between observed minutes are filled with `F` rows (up to one
  day per gap) so capture percentages stay honest.

### Report periods for every kind of DAS

Reports offer 1-minute, 15-minute, 30-minute, 1-hour, 8-hour, 1-day, 1-month and 1-year
values, plus the DAS's own period when it is another one (for example 10-minute). A period
is shown only when it equals, or is a whole multiple of, what the DAS sends; the others are
listed as "not available" with the reason. Nothing is estimated.

| DAS sends | 15m | 30m | 1h | 8h | 1d | 1mo | 1y |
|---|---|---|---|---|---|---|---|
| 1 s – 1 min | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 10 min | – | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 15 min | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 30 min | – | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 1 hr | – | – | ✅ | ✅ | ✅ | ✅ | ✅ |

The collector builds them from the finest values the DAS sent (gateway/aggregator.py),
never over a value the DAS sent itself. Each is valid when 75 % of its pieces are valid
(`periods:` in `config/data_rules.yaml`): 1-hour from N-minute values (10-min: 5 of 6),
30-minute (23 of 30 minutes, 2 of 2 blocks), 8-hour (6 of 8 hours; fixed windows 00–08,
08–16, 16–24 site time), 1-day (18 of 24 hours), and calendar month / year (75 % of the
days; worked out in reports from the daily values). The 15-minute block and 1-hour rules
(12 of 15, 3 of 4) are unchanged. Built values show "Valid pieces" (e.g. "20 of 24").

### Monitoring standard (country rules)

Each site has a monitoring standard (`site.standard` in site.yaml, chosen in onboarding
Step 1; blank = `india_cpcb`). It sets the period the Period report, Year-on-year and the
default Reports period judge on, and when an hour or a day counts as valid. The rules are in
`config/standards/*.yaml` (`common/standards.py`); each file keeps official rules apart from
our own settings (75 %, editable) where the rule gives no number.

| Standard | Judged on | Hour valid | Day valid |
|---|---|---|---|
| India (CPCB), default | 15 min | 3 of 4 blocks (as before) | any valid value (as before) |
| EU (IED) | 30 min (half-hour: 75 %, our setting) | 75 % (our setting) | at most 5 of 48 half-hours missing (official) |
| US (EPA Part 60) | 1 hour | a valid value in each 15-min quarter (official) | 75 % of hours (our setting) |
| China (HJ 75-2017) | 1 hour | 45 of 60 minutes (official) | 75 % of hours (our setting) |

India output is unchanged (same queries, same wording). A day that fails the day rule shows
"Day not valid" and has no average. When the DAS cannot give the standard's period (an EU
site whose DAS sends only 1-hour values) the dashboard tabs say "not available" and why.
Still to do: limits per period (e.g. EU daily limits next to half-hour limits) and the US
30-day rolling average.

## Database

Tables (all measurement tables are keyed by `site_id` + `station_id`):

- `sites` — one row per factory.
- `station_metadata` — station labels per site.
- `minute_values` — 1-minute values published by the DAS (`value` is NULL unless `U`).
- `das_block_values` — 15-minute values published by the DAS.
- `block_15min_readings` — audit blocks recomputed from the DAS's minute values.
- `collector_health` — per collector: last cycle, last ok, heartbeat, minute sequence,
  missed minutes, faulty channels.
- `upload_log` — portal submission state.

Added by `sql/migrations/003_env20_collector.sql` (additive; apply with
`python -m tools.migrate_db`; the collector works without it and says so in its log):

- `das_value`, `source` (`das` / `collector`), `sequence`, `raw_status`, `received_at` on
  `minute_values` and `das_block_values`: the DAS's own number is kept for every flag;
  a collector-made value never replaces a DAS value.
- `hourly_values` — 1-hour values (from the DAS, or made by the collector: 3 of 4 blocks).
- `ingestion_gaps` — each run of missing values with its cause (`collector_down` or
  `not_read`).
- `rejected_readings` — readings refused, with the reason and the reading.

Added by `sql/migrations/004_env21_any_period.sql` (additive; same command):

- `das_period_values` — averages of a DAS that publishes every N minutes, as sent
  (1-min, 15-min and 1-hour values stay in their own tables). Without 004 such readings
  wait in the disk buffer and the collector says why.
- `period_values` — 30-minute, 8-hour and 1-day values built by the collector, with
  `valid_count` / `expected_count`.

Views:

- `v_minute_labeled` — minute values with station labels.
- `v_daily_availability` — daily availability per parameter; calibration (`C`, `Z`) and
  maintenance (`M`) minutes are excluded from the denominator; 85% is the CPCB target.
- `v_halfhour_capture` — 22 of 30 valid minutes and at most 10 missing minutes.
- `v_block_compare` — DAS 15-minute value next to our audit block and their difference.

## Status codes

| Code | Meaning | Value stored |
|---|---|---|
| U | Usable | Yes |
| C | Calibration (span) | No |
| Z | Zero calibration | No |
| M | Maintenance | No |
| D | Calibration drift | No |
| F | Faulty / no data | No |

A minute is valid when valid samples / expected samples >= the minute threshold
(75%). A 15-minute audit block is valid when valid minutes >= the block threshold
(75% of 15, so 12 minutes). Both come from `config/data_rules.yaml`, one file for every site.

## Settings

The platform does not upload to the MPCB / CPCB portal: the industry does that. The old
`upload_log` table is kept in the database (migrations are never undone) but nothing
writes to it.

| Variable | Default | Purpose |
|---|---|---|
| `DB_DSN` | postgresql://ocems:ocems@localhost:5432/ocems | Database connection |
| `BLOCK_LOOKBACK_HOURS` | 2 | Hours of audit blocks rebuilt each cycle |

## Known limitations

- **Gaps while the collector is down.** Modbus exposes only current values. Missed minutes
  become `F` rows (and, with migration 003, an `ingestion_gaps` row with the cause); there
  is no historical backfill unless the DAS keeps its own history. A database outage loses
  nothing: readings wait in the disk buffer.
- **One TCP client.** Many real DAS units accept one Modbus TCP client at a time; stop the
  receiver UI while diagnosing if it competes with the collector.
- **Status codes are fixed.** The six flags (U, C, Z, M, D, F) are enforced by the database;
  a DAS's own codes or bits are translated to them (`status_map` / `status_bits`) and, with
  migration 003, the register as read is kept in `raw_status`.
- **1-hour-only DAS:** the dashboard tabs (Period report, Year-on-year) are built from
  15-minute values and say "Not available"; use Reports with "1-hour values".
- **Instant DAS needs migration 003** for its 15-minute and 1-hour values (without it only
  the collector-made 1-minute values are stored).
- **Collector clock (`ts_format: none`)** dates a value to the last completed period by our
  clock; use it only when the DAS has no time register.
- **No O2 normalisation.** The DAS is expected to send O2-normalised values where the limit
  needs them; the collector stores values exactly as the DAS sends them. The simulator does
  not normalise either.
- **Not yet built.** Run-as-service / process supervision. Run the collector
  under Windows Task Scheduler / systemd / NSSM.
