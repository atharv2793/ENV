# OCEMS Pipeline — Development Handoff

_Last updated: 2026-12-23_

## 1. Project & environment

- **Repo root:** `C:\Users\AtharvGawade\OneDrive - Dynamisch Inc\Desktop\ocems-pipeline`
- **OS:** Windows (PowerShell), Python venv at `.venv\Scripts\python.exe`
- **Stack:** Streamlit UI + Python Modbus/PostgreSQL collector (`app.py`, `gateway/`, `das_simulator/`, `tools/`, `common/`)
- **Main entry point:** `streamlit run app.py`
- **Latest commits:** `0a7efe4` / `2c72cf7` (`10 branch ok`)

### Current untracked / user files — do not delete

- `config/sites/Sugars.yaml`
- `config/devices/Sugars.yaml`

These are untracked onboarded files created by the user after the last commit.

### Processes currently running when this handoff was written

From `.runtime/processes.json`:

- `simulator:general` — site `Sugars`, port `5020`, PID `1712`
- `collector:Sugars` — PID `21188`

The user started these from the UI. **Do not kill or remove them without asking.**

Other existing sites/data that are user work and should not be removed:
- `config/sites/Sugar_mills/`
- `config/sites/new_site/` (steel test site created through onboarding)
- `.runtime/sim/new_site/`

---

## 2. What has been built so far

### A. Parameter-driven Generic simulator (core requirement)

The simulator is **parameter-driven, NOT industry-driven**.

- `config/compliance/parameters.yaml` — generic simulation reference catalog seeded from the existing DISTILLERY/SUGAR definitions. Supports PM, CO, NOx, SOx, SO2, O2, pH, temperature, TSS, BOD, COD, oil & grease, etc.
- `tools/build_site_sim.py`
  - Generates runtime simulator files from an onboarded `site.yaml` under `.runtime/sim/<site_id>/`:
    - `plant_config.yaml`
    - `<device_name>.yaml`
    - `site.yaml` (runtime site file pointing to `127.0.0.1:<port>`)
  - `_lookup_spec` maps channels to `parameters.yaml`.
  - `_effective_spec` applies channel `min_val`/`max_val` limits as simulation reference values:
    - both min & max -> `range` mode (baseline midpoint)
    - max only -> `upper` mode (baseline ~60% of max)
    - min only -> `free` mode around min
    - no limits -> catalog defaults
  - Supports O2 correction for STACK stations with O2 channel and O2-corrected gases.
  - `find_free_port` skips ports already accepting connections (Windows SO_REUSEADDR issue).
- `das_simulator/run_site.py` — runs the generated config using the **same** `DasEngine`, Modbus datastore/register map, and 1-min/15-min publishing as the scenario simulators.

### B. Exactly three simulators in UI

**Collector & Simulator → Simulators** shows only:

1. **Sugar** — scenario `scenarios/sugar.yaml`
2. **Distillery** — scenario `scenarios/distillery.yaml`
3. **General** — parameter-driven from an onboarded site

Key files:
- `tools/process_control.py`
  - `SCENARIO_SIMULATORS = {sugar, distillery}`
  - `GENERAL_SIMULATOR_KEY = "simulator:general"`
  - start/stop/status helpers, free-port allocation, managed processes in `.runtime/processes.json`
- `tools/build_scenario.py`
  - `write_scenario_runtime` writes isolated configs to `.runtime/sim/scenario_<name>/`
  - Legacy `main()` now also writes to runtime dirs; it **no longer writes into `config/sites/`**
- `das_simulator/run_scenario.py`
  - Optional `--config-dir`; when omitted, builds isolated runtime config instead of demo site files
- `tools/collector_ui.py`
  - Per-site collector cards
  - When a site's General simulator is running, the collector's Start button uses the generated runtime site file (`sim_site_path`) automatically
  - Three simulator cards only

### C. Onboarding

`tools/onboarding_ui.py`:

- **1. Factory & compliance**
  - Company / factory name, site id, timezone
  - Industry, industry label, industry codes, attributes
  - Address, city, district, geographic state
  - (state rules files removed: one universal `config/data_rules.yaml`)
  - Conditions section per industry from `industries.yaml`
  - Live parameter/limit preview grouped as station **categories** (one row per outlet category, like Sugar Industry), plus expandable full parameter table
  - "Load these channels & limits into Tab 3"
- **2. Connection**
  - TCP / RTU settings; Modbus address base, register type, etc.
- **3. Stations & channels**
  - Editable channel rows; "Load from selected industry" builds channels with limits
  - `sync_channel_limits` uses shared station/process-aware matching (`match_preview_item`)
  - "Load example from simulator files" / `example_rows()` **removed** because it depended on the deleted demo site
- **4. Test & save**
  - **1. Validate** offline
  - **2. Test connection (read-only)** with target radio:
    - **Real DAS (TCP/RTU, read-only)** — existing behavior
    - **General simulator (temporary test, no save needed)** — writes temp configs, starts temporary simulator on ports `5400–5599`, waits for first 1-minute boundary (~up to 1 min), reads Modbus, shows readings, stops and deletes temp files
  - **3. Save files** — enabled after offline validation (live test optional)
  - **4. Save & start General simulator** — saves site then starts General simulator on next free port
  - PostgreSQL `sites` upsert with company/address/geography/conditions; falls back gracefully if DB unavailable

### D. Compliance & states

- `config/compliance/industries.yaml` — SUGAR, DISTILLERY and **STEEL** (`Steel Industry (Integrated Steel Plant)`), etc.
  - STEEL added with 5 effluent outlet categories:
    - Coke Oven Effluent Outlet
    - Sintering Plant Effluent Outlet
    - Blast Furnace Effluent Outlet
    - Steel Making Shop Effluent Outlet
    - Rolling Mill Effluent Outlet
  - Correct per-outlet limits preserved (e.g. Coke Oven TSS 100, Blast Furnace TSS 50, Rolling Mill pH 6.0–9.0 vs others 6.0–8.5, oil_grease max 10)
- `common/compliance.py`
  - `norm_key`, `format_conditions`, `industry_parameter_preview`, `site_conditions_from_meta`
  - **`match_preview_item(preview, station_type=..., station=..., process=..., pollutant=...)`**
    - matches by pollutant
    - prefers station type
    - scores station/process/unit name matches before falling back to first pollutant row
    - needed because multiple STEEL outlets share pollutant IDs with different limits
- Data rules: one universal `config/data_rules.yaml` (flags, 75 % thresholds, 15-min block, grace);
  the per-state `config/states/` files were removed (all five had the same values).
- `common/state_rules.py` — lists state metadata and maps geographic states to state rule keys.

### E. Reports

`tools/reports.py`:

- Factory intro / company info in report header
- Stations summary
- **Live limits read from `industries.yaml` at report time** (no frozen snapshot)
- Uses `match_preview_item` per channel so multi-outlet industries get distinct correct limits
- `Parameter Summary` has **Process / Category** column
- No file exports (CSV/Excel/PDF downloads were removed); the report is on-screen only
- Missing industry limit falls back to channel min/max with label `Channel range (fallback)`; if neither exists, `No compliance limit configured`

### F. Database & collector company info

- `sql/schema.sql` and additive migration `sql/migrate_add_company_info.sql`
- `gateway/collector.py` `store_site` upserts company/address/city/district/geographic state/conditions with legacy fallback
- `common/device_profile.py` `SiteProfile` extended with company metadata
- `common/state_rules.py` shared helpers

### G. Demo sugar site removal

Previously `config/sites/simulator_site.yaml` (site_id `sugar_demo`, "Demo sugar mill (simulated)") was tracked and appeared in all site lists. Removed and prevented recreation:

- Deleted `config/sites/simulator_site.yaml`
- `tools/build_scenario.py` CLI now writes only `.runtime/sim/scenario_<name>/`
- `das_simulator/run_scenario.py` without `--config-dir` uses `write_scenario_runtime`
- Removed onboarding "Load example from simulator files" button and `example_rows()`
- `README.md` updated

Note: legacy `config/plant_config.yaml` and `config/devices/simulator.yaml` still exist for `das_simulator/main.py` default CLI. They do not appear as sites in UI.

---

### H. New collector design (branch env-20, in progress)

Goal: one collector for any Modbus DAS (instant, 1-min, 1-min + 15-min, 15-min, 1-hour;
status codes or bits). Plan: 9 steps, each explained and approved before it is built.
Decisions: hourly valid with 3 of 4 blocks; O2 correction only in the DAS; raw 5-10 s
samples not stored; database changes are additions only.

- **Step 1 (done):** `gateway/contract.py` (standard `Reading`), `gateway/adapters/`
  (`DasAveragesAdapter`, wraps the unchanged `ModbusSource`), `gateway/ingester.py`
  (the storage logic moved out of the collector unchanged). The collector now runs
  adapter -> ingester. `store_new_values` stays as a wrapper for the old interface.
  `tests/test_ingest.py` pins the rows the old collector wrote; the new path must match.
- **Step 2 (done):** `gateway/buffer.py` (`ReadingBuffer`): every reading is written to
  `<BUFFER_DIR>/<site_id>.jsonl` (default `.runtime/buffer`, fsync per write) before the
  database step, and the file is emptied only after the database commits. If the database
  is down, readings wait in the file (also across a collector restart) and are stored on
  the next good cycle. Readings older than `BUFFER_MAX_DAYS` (default 7) are dropped with
  a warning. The collector loop is now `CollectorLoop.cycle()` (testable with fakes);
  `tests/test_buffer.py` covers the buffer and "database down, then back, nothing lost".
- **Step 3 (done):** `sql/migrations/003_env20_collector.sql` (additive; applied only by
  `python -m tools.migrate_db`): `das_value`, `source`, `sequence`, `raw_status`,
  `received_at` on `minute_values` and `das_block_values`; new `hourly_values`,
  `ingestion_gaps` (cause `collector_down` or `not_read`), `rejected_readings`. The
  ingester checks `information_schema` on each connect (`schema_level`): with 003 it fills
  the new columns/tables, without it it writes exactly the old rows (hourly values are
  skipped with a warning). In both modes a reading whose start is in the future (> 5 min) or
  not on its period boundary is refused (logged; kept in `rejected_readings` with 003), and
  NaN/infinity from a float register is stored as F. A collector-made value never replaces
  a DAS value (`ON CONFLICT ... WHERE source <> 'das' OR EXCLUDED.source = 'das'`).
  Tests: `tests/test_ingest_env20.py` (fake connection; SQL not yet run on a real database).
- **Step 4 (done):** register options, all optional (see the `common/device_profile.py`
  docstring): device `das_type` (`das_averages` default, `instant`, `period_15m`,
  `period_1h`); layout/tag `status_type` code|bits|none with `status_bits` priority list
  (first set bit wins; a listed U bit not set = F); `ts_format` unix|unix_ms|datetime6|none
  (none = dated by the collector's clock to the last completed period); `hour_value`,
  `hour_status`, `hour_ts` fields (legacy tags: `hour`, `hour_ts`). A channel whose fields
  are more than 125 registers apart is read in several requests (`Channel.spans`) instead
  of being refused. `ChannelReading` and `Reading` carry the raw status register. Checked
  live: the new reader gives exactly the HEAD reader's values on zz_sugar_two_stacks.
  Tests: `tests/test_register_options.py`. Not yet None-safe for the new DAS types:
  `onboarding/drafts.py` (import) and `tools/receiver_ui.py` assume `ch.minute` (step 8).
- **Step 5 (done):** `common/averaging.py` holds the averaging rules (minute 75 %, block
  12 of 15, hour `hour.min_valid_blocks` 3 of 4 in `config/data_rules.yaml`); the DAS engine
  uses it (same results). DAS engine fix: after a sleep/pause into a later block, the
  unfinished block is published under its own start and the next block starts empty
  (before, old minutes were mixed into the next block). `gateway/adapters/instant.py`
  makes 1-minute averages from polls (denominator = polls a minute should have; the start
  minute is skipped; polls are not stored). `gateway/aggregator.py` makes 15-minute values
  from minutes for channels without a DAS block register and 1-hour values (3 of 4) for
  channels without a DAS hour register, source `collector`, never over a DAS value; it
  runs only with migration 003.
- **Step 6 (done):** `gateway/adapters/period.py` for `period_15m` / `period_1h` DAS
  (health judged by the published period). The ingester stores 1-hour readings in
  `hourly_values`. Reports: new "1-hour values" view; a view finer than the DAS sends says
  "Not available"; without migration 003 the 1-hour view says which file to apply.
  Tests: `tests/test_averaging.py`. New SQL checked with the PostgreSQL parser (pglast),
  not yet run on a real database.
- **Step 7 (done):** simulator modes in the plant file `simulation.das_mode`
  (das_averages default | instant | period_15m | period_1h) and `simulation.status_encoding`
  (code default | bits: U bit 0, F 3, D 4, C 5, M 6, Z 7). Registers are reused (see
  `common/register_map.py`); period_1h publishes 1-hour values (3 of 4 blocks) in the
  15-minute registers. `tools/build_site_sim.py` copies the onboarded site's das_type and
  status type, so the temporary simulator behaves like the real DAS. Tests:
  `tests/test_sim_modes.py` (engine -> generated device file -> real reader -> adapter, per
  mode); live TCP check of instant + bits on zz_sugar_two_stacks.
- **Step 8 (done):** onboarding Step 7 device row has `das_type` ("DAS sends"), `status`,
  `status_bits`, `time format` (blank = today's defaults; old drafts unchanged). With all
  defaults the export writes exactly the old files (layout); otherwise explicit tags
  (`onboarding/legacy_config._option_configs`). For `period_1h` the block_* columns hold
  the 1-hour registers. Draft validation asks for the registers each kind of DAS needs.
  `validate_live` judges the period the DAS publishes; a fresh temporary simulator of a
  15-min/1-hour DAS passes on a clean register read with a note. Step 8 table shows the
  right columns per kind. Site import reads the options back. Page 3 shows the kind of
  DAS, readings waiting in the disk buffer and gaps in the last 24 h (with 003).
  `tools/receiver_ui.py` handles channels without 1-minute registers. Checked: Step 8
  temporary simulator on the Food draft as das_averages, period_1h, instant + bits.
  Tests: `tests/test_onboarding_das_options.py`.
- **Step 9 (done):** README ("Kinds of DAS", disk buffer, migration 003 tables), this file.
- **After step 9 (2026-12-23, approved):** migration 003 applied to the `ocems` database
  (`schema_migrations` now lists 001, 002, 003). `sql/schema.sql` has the same additions for
  fresh installs. Aggregator SQL checked on real data in rolled-back transactions (DAS
  blocks untouched; hourly 3-of-4 values match direct averages). Live run of
  zz_sugar_two_stacks (simulator + collector) on the env20 schema. Dashboard tabs show
  "Not available" for a 1-hour-only DAS (they are built from 15-minute values; use Reports
  "1-hour values").
- Still open: the temporary simulator test waits for a minute boundary even for an
  instant DAS (about 1 minute).

### I. Every DAS → proper reports (branch env-21)

Plan and owner decisions: `PLAN_ANY_COUNTRY_REPORTING.md` Part 1 (Part 2, rules per
country, is for later and not started). Owner decisions 2026-12-23: a period that isn't a
whole multiple of what the DAS sends is hidden (never estimated); 75 % validity; fixed 8-hour
windows; calendar month and year.

- **Input:** `das_type: period_n` + `period_minutes` (2 3 4 5 6 10 12 15 20 30 60), registers
  in the block fields. `common/periods.py` has the period codes ("1m", "<N>m", "1h") and
  report availability. Readings carry any code; the ingester stores N-minute values in
  `das_period_values` (15 → das_block_values, 60 → hourly_values as before); gaps and refused
  readings as for other periods. Without migration 004 the store step raises
  `MigrationNeeded` before touching anything, so readings stay in the disk buffer. Reader
  warns "not updating or DAS clock behind" after two periods.
- **Build:** `gateway/aggregator.py` `build_plan` / `build_sql`: 15m and 1h from N-minute
  values, 30m, 8h, 1d into `period_values` (only with schema `env21`). SQL checked on the
  real database in rolled-back transactions (10-min day: hours 5/6 → U, 4/6 → M; 8h; 1d).
- **Show:** Reports "Period" selector from `report_periods`; not-available reasons; month /
  year from daily values (`CALENDAR_SQL`, checked in a rolled-back transaction). Dashboard
  tabs say "not available" when the DAS gives no 15-minute values. Onboarding Step 7 "every
  N min" column; Step 8 shows which report periods the DAS allows and warns when the DAS time
  does not fit N.
- **Simulator:** `das_mode: period_n` + `das_period_minutes`; the general simulator copies it.
  Live check over Modbus TCP with a 2-minute copy of zz_sugar_two_stacks: 7 channels "2m", U.
- **Tests:** `tests/test_any_period.py` (30). Full suite 200 OK.
- **Country rules (monitoring standard):** owner decisions 2026-12-23: India, EU, US, China;
  where a rule gives no number use 75 % marked "our setting, editable"; India day average
  unchanged. `config/standards/*.yaml` + `common/standards.py`; `site.standard` (onboarding
  Step 1 dropdown, written to site.yaml only when not India). `build_plan` follows the
  standard (US each-quarter hour SQL, China hour from minutes, EU day from half-hours);
  dashboard `dashboard_basis` picks the table (15m das_block_values, 30m das_period_values /
  period_values, 1h hourly_values), `_t()` relabels text (India unchanged; India SQL is
  byte-identical); Reports default to the compliance period. Checked in a rolled-back
  transaction (EU 42/48 → M, 43/48 → U; US hour missing a quarter → M) and with AppTest of
  both dashboard tabs per standard. Tests: `tests/test_standards.py` (16). Full suite 216 OK.
- **Migration 004 applied** to the `ocems` database on 2026-12-23 (owner's request), with
  `python -m tools.migrate_db` (recorded in `schema_migrations`); the collector detects
  schema `env21`. A running collector picks this up only after a restart.
- **Not done yet:** a live collector run storing N-minute values and building 30m / 8h / 1d.

### J. Database is the master configuration; any number of DAS per factory (branch env-22)

Plan: `PLAN_DB_MASTER_CONFIG.md` (owner decisions 2026-12-24: all five as recommended; YAML
is for viewing only).

- **Where a site lives:** `config_versions.snapshot.runtime` = `{version: 1, devices: [one
  profile per DAS], onboarding: {site_limits, compliance_assignments, ...}}`, plus the
  onboarding `draft`. `sites.active_config_version_id` names the active version.
  `storage/site_config.py`: `load_site_config(site_id)` -> `SiteConfig` (`.devices`,
  `.device(name)`, `.device_of(station, parameter)`, `.profile` = all DAS merged for
  reports), `list_sites()` (ready / "setup incomplete"), `check_devices()` (unique names,
  unique addresses, a station + parameter on one DAS only). Cache of the last good load in
  `.runtime/config_cache/<site_id>.json`, used only when the database cannot be reached.
- **Collector:** `python -m gateway.collector <site_id> [--device DAS] [--once]`, one process
  per DAS (process key `collector:<site>` for one DAS, `collector:<site>:<DAS>` for several).
  Buffer `<site>.jsonl` for the first DAS, `<site>__<DAS>.jsonl` for the others. Checks the
  active version every 60 s and reloads; stops when its DAS was removed. A YAML path as
  argument is refused with a hint. The aggregator builds periods only from its own DAS's
  channels (`channel_keys`).
- **Simulator:** `tools/build_site_sim.py <site_id> [--device]`: slots taken from the DAS's
  register addresses (`sim_slots`), so it publishes where the collector reads; listens on the
  DAS's port; files in `.runtime/sim/<site>__<DAS>/`. `process_control.start_site_simulator(cfg,
  device)`.
- **Screens:** one site picker (`tools/site_picker.py`) on Live monitor, Reports, Dashboard;
  sites listed from the database. Collector page: one row per DAS (Start / Stop collector,
  Start / Stop simulator, only the next action highlighted, no simulator buttons for a real
  DAS); site header "N of M collectors running" with Start all / Start the rest / Stop all
  as fits (`collector_ui.header_actions`, `das_state`); simulators of several sites at once,
  only a port clash refused, naming the holder (`process_control.simulator_on_port`);
  "setup incomplete" list. Reports: a DAS selector only when the DAS periods differ.
- **Onboarding:** Step 7 "Add another DAS" (ports 5020, 5021 ... for simulated DAS); errors for
  a duplicate address and for a DAS with no mapped channel. Step 8 per-DAS YAML view,
  validation and live test; activation stores to the database first (nothing is activated
  if that fails); no site file is written (Step 8 shows the YAML with Download buttons;
  owner's decision 2026-12-24, the Step 1 folder-name field was removed); then starts one simulator per
  simulated DAS. Re-onboard opens the active database version (`draft_from_database`).
- **Step 8 for the database setup (2026-12-24, owner's go):** a table with one row per DAS
  (`das_rows`: kind, address, poll, channels, stations, simulated or real); communication test
  per DAS or **Test every DAS**, against the real DAS or temporary simulators built in memory
  from the draft (`onboarding_ui.check_with_temp_simulators`: one per DAS, all started
  together, ~1 minute; live check: zz_two_das DAS1 + DAS2 passed in 41 s); before updating a
  site, **What changes from vN** (`storage.site_config.config_changes`: DAS added / removed /
  connection / settings, channels added / removed / moved / registers, limits); after
  activation **Start collectors** for DAS without one (running collectors reload by
  themselves). `process_control.das_collector_status` / `start_das_collector` /
  `stop_das_collector` (also used by the Collector page) count a collector started before
  the site had several DAS for its first DAS, so it is never started twice.
- **Import of older sites:** `python -m tools.import_sites [--apply] [--site] [--force]`. Run
  with `--apply` on 2026-12-24: danone_test_01 v2, Food v4, stone_test_02 v4, zz_dash_sugar
  v1, zz_dash_test v1, zz_instant_1s v2, zz_sugar_two_stacks v2 (previous versions retired).
  For all 7 the database profile and limits equal the YAML ones. 9 old database-only test
  sites (acme_kiln ...) and `Sugars` (never activated) are listed as "setup incomplete".
- **Live checks (2026-12-24):** zz_sugar_two_stacks from the database: 7 minute values,
  0 faulty. New test site **zz_two_das** (v1, activated through the wizard's activation code):
  DAS1 das_averages port 5020 (STACK_1, STACK_2 PM), DAS2 instant 1 s port 5021 (ETP_OUTLET 5
  parameters); both collectors stored under one site_id; DAS2 simulator stopped -> DAS1 kept
  storing, DAS2 retried. Every page ran (AppTest) with `config/sites` renamed away: no
  exceptions; the reports for zz_two_das show the stacks (Air) and the ETP (Water, 1-minute).
- **Tests:** `tests/test_site_config.py` (32: 3 DAS, database down -> cache, reload on new
  version, DAS removed -> stop, activation writes no file, change list, DAS table, collector of
  a DAS, Collector page header / next action, simulators of several sites). Full suite 248 OK.

### K. Flexible onboarding: the catalogue suggests, never blocks (branch env-22)

Plan: `PLAN_FLEXIBLE_ONBOARDING.md` (owner 2026-12-24: results come from what is entered;
categories only help; country standards are for showing results only, no rule filtering).

- **"Other (not in the list)":** Step 2 plant category (`plant_category: OTHER` +
  `plant_category_other`, stored in `sites.plant_category` as "Other: <name>",
  `models.plant_category_label`) and every Step 5 answer list (`<attribute>: OTHER` +
  `<attribute>__other`, `models.other_key`). The rule matcher needs no change: OTHER matches
  none of the listed values, so category-scoped rules are not applicable (not "unresolved").
  Checked on the Food draft: listed category 4 library limits, Other none and nothing
  unresolved, empty category 8 unresolved. "Other industry" asks capacity / commissioning
  date too (for the record).
- **Never blocked:** a missing / removed plant category is a warning, "Other" an info line
  (new severity `info`, shown in the checks table, not counted in the step marks).
- **Step 6:** `site_limits.compare_with_library` / `cross_check`: a typed limit looser than
  the library suggestion = warning, stricter = info, different kind = warning; never changes a
  value. Shown under the table and in the checks. The **source** is not shown or asked for in
  Step 6 (owner, 2026-12-24); library rows still store their table reference.
- **Tests:** `tests/test_flexible_onboarding.py` (12). Full suite 260 OK. AppTest: Food draft
  with its category and with "Other: Dairy" at Steps 2, 5, 6, 8: no exceptions; looser BOD
  (500 vs 30) shows the warning.
- **Not done (owner to decide):** the catalogue gaps list (plan part 6).

### L. Textile industry (branch env-22)

Source: G.S.R. 978(E), 10.10.2016 (E(P) Rules Sch. I S.No. 6 substituted; S.No. 7, 92
omitted), PDF supplied by the owner on 2026-12-24.

- `industries.yaml` TEXTILE (no plant categories: one set of limits for all unit types; ETP
  template, final treated effluent outlet). `rules/rules_textile.yaml` (draft): TEXTILE-PH
  6.5-8.5, -TSS 100, -BOD 30 (BOD3 at 27 C), -OIL-GREASE 10, -COD 250, -TDS, all mg/l at
  ETP outlets.
- Owner's decision: colour, total Cr, sulphide, phenolics, SAR and NH3-N are lab tests, not
  OCEMS, so they are not encoded. Notes 1, 3-6 (consent / CETP / ZLD / records) set no number
  and are not encoded; a stricter consent limit is typed in Step 6.
- TDS: not for sea discharge (note 2, `receiving_environment NOT_IN [Sea]`); limit from the new
  attribute `intake_water_tds` (note 7) via the new reviewed calculation
  `intake_increment_cap_v1` (2100, or intake + 1000 above 1100, cap 3100). Without the intake
  the TDS row says "answer it in Step 5". `site_limits.row_from_requirement` now turns a
  worked-out calculated requirement into a normal max limit.
- **Tests:** `tests/test_textile.py` (5). Full suite 265 OK. AppTest of a textile draft:
  Step 2 no messages, Step 5 asks the intake TDS and receiving environment, Step 6 offers all
  six (TDS 2500 for intake 1500) and "Use" adds the row with rule TEXTILE-TDS.

### M. Battery manufacturing industry (branch env-22)

Source: E(P) Rules 1986 Sch. I S.No. 81 (pp. 479-480, G.S.R. 7(E), 22.12.1998), PDF and
reference table supplied by the owner on 2026-12-24.

- `industries.yaml` BATTERY with plant categories LEAD_ACID, DRY_CELL, SECONDARY_LEAD_SMELTER;
  new process categories BATTERY_GRID_CASTING / _OXIDE_MFG / _PASTE_MIXING / _ASSEMBLING /
  _PVC_SECTION, DRY_CELL_PROCESS, LEAD_SMELTING (the lead acid PM limit depends on the source).
  Template: ETP only (stacks are added in Step 3 from the list).
- `rules/rules_battery.yaml` (draft, 8 rules): BATT-LA-PM 25, BATT-LA-PVC-PM 150, BATT-LA-PH,
  BATT-LA-TSS 50, BATT-DC-PM 50, BATT-DC-PH, BATT-DC-TSS 100, BATT-SLS-PM 50.
- Owner's decision: Pb, Mn, Hg, Zn are periodic lab tests, not encoded. Stack height 30 m and
  the hood / fan / bag filter wording are not encoded.
- **Tests:** `tests/test_battery.py` (5). Full suite 270 OK. AppTest of a lead acid draft:
  Step 2 lists the three categories, Step 6 offers PM 25 / PM 150 / pH / TSS 50.

### N. Unused files removed (2026-12-24, owner approved)

`gateway/uploader.py` (no regulator upload), `core/rule_packs.py`, `core/quality.py`,
`regulatory/evaluation.py` (and its one test), `config/devices/new.yaml`,
`config/devices/new_site1.yaml`; README uploader section dropped. Database untouched: tables
`upload_log`, `rule_packs`, `rule_pack_versions` stay (migrations are never undone). Local
only: old `.runtime` logs / temp folders of sites that no longer exist. Full suite 269 OK;
all five pages open without exceptions.

## 3. Important invariants / constraints

When extending, preserve these:

1. **Simulator generation is parameter-driven**, not industry-driven. Industry/conditions drive compliance/reporting only.
2. **Do not change without approval** (env-20 changed these with approval, see 2.H):
   - DAS engine logic (`das_simulator/das_engine.py`): default mode must publish exactly as before
   - Modbus register map/layout (`common/register_map.py`, profile v2 layout)
   - simulator write logic
   - collector read/store/rollup logic (`gateway/collector.py`, `gateway/ingester.py`,
     `gateway/rollup.py`): existing sites must write exactly the old rows
     (`tests/test_ingest.py` pins them)
   Keep changes additive and backward-compatible with existing site/device YAMLs; a missing
   option means today's behaviour.
3. Station `type` remains only `STACK` or `EFFLUENT`. ETP/STP/outlet names are station/process **categories**.
4. Reports read limits **live** from `industries.yaml`; do not freeze a limit snapshot into site files.
5. Limit matching should prefer station/process/unit/category names before falling back to pollutant/type only.
6. General simulator should keep using channel min/max limits as reference values when available.
7. UI exposes exactly **three** simulators: Sugar, Distillery, General.
8. Do not recreate or re-add a static demo sugar site into `config/sites/`.

---

## 4. Useful commands

Run from repo root with `.venv\Scripts\python.exe`.

```powershell
# compile check
.venv\Scripts\python.exe -m compileall -q app.py gateway tools common das_simulator

# run unified UI
.venv\Scripts\python.exe -m streamlit run app.py

# run onboarding standalone (optional)
.venv\Scripts\python.exe -m streamlit run tools/onboarding_ui.py

# offline validation of a site (every DAS, or one with --device)
.venv\Scripts\python.exe -m tools.validate_site <site_id> --offline

# generate generic simulator config for one DAS of a site (from the database)
.venv\Scripts\python.exe -m tools.build_site_sim <site_id> [--device DAS2]

# run generated generic simulator
.venv\Scripts\python.exe -m das_simulator.run_site --config-dir .runtime\sim\<site_id>__<DAS> --port 5020

# collector for one DAS (from the database)
.venv\Scripts\python.exe -m gateway.collector <site_id> [--device DAS2] [--once]

# import sites activated before env-22 from their YAML (dry run without --apply)
.venv\Scripts\python.exe -m tools.import_sites --apply

# run scenario simulator in isolated runtime dir
.venv\Scripts\python.exe -m tools.build_scenario scenarios/sugar.yaml --port 5099
.venv\Scripts\python.exe -m das_simulator.run_scenario scenarios/sugar.yaml --port 5099 --config-dir .runtime\sim\scenario_sugar
```

`streamlit run app.py` is the normal UI; `Collector & Simulator` has the collector cards, health/DB status, and the three simulator cards.

---

## 5. Verification done previously

- Full STEEL flow: `industry_parameter_preview("STEEL", {})` -> 17 channels across 5 outlet categories -> onboarding -> General simulator -> per-outlet limits resolved correctly (Blast Furnace TSS max 50, Rolling Mill pH 6–9).
- Three simulators (Sugar/Distillery/General) started and stopped simultaneously on separate ports.
- Temporary General simulator connection test passed for `Sugar_s` (6/6 usable 1-min channels) and cleaned up after itself.
- `compileall` passes.
- Offline validation passes for existing `Sugar_mills`, `Sugar_s` earlier, and `simulator_site` earlier (demo now removed).
- Site list contains no `sugar_demo` demo site; building scenarios no longer creates `config/sites/simulator_site.yaml`.

There is no formal committed pytest test suite yet; testing has been ad hoc Python/PowerShell scripts.

---

## 6. Known limitations / possible next work

- **Data rules:** universal for every site and country (`config/data_rules.yaml`); a per-site override (e.g. 30-minute blocks) is not built.
- **Factory address for new customers:** captured in onboarding fields (address, city, district, geographic state, timezone) and saved to site YAML + PostgreSQL + report header. Last user question was about how a new company's address/state mapping works; the customer provides the address and state / region (no state rule file any more).
- **Real DAS register addresses:** cannot be inferred from company/address. Use vendor register document or the sidebar **Register scanner** helper; enter addresses in Tab 3; run Test connection. General simulator does not need real DAS addresses because it uses generated runtime device map.
- **General simulator vs scenarios:** Sugar/Distillery scenario simulators include planned excursions/gaps from scenario YAML. General simulator has default simulation settings (gap probability 0.002 etc.) and no hand-authored excursions; it is site-driven and arbitrary-industry.
- **Temp simulator test wait:** takes up to ~1 minute because DAS engine publishes first 1-minute value at next minute boundary (spinner explains). This is intentional to avoid changing DAS engine logic.
- **Running processes:** user has `Sugars` General simulator (port 5020) and collector running; remember collector reads generated runtime config `.runtime/sim/Sugars/site.yaml`, not necessarily the original site file path.
- Before committing, check `git status` carefully and **do not include/delete** untracked user files (`config/sites/Sugars.yaml`, `config/devices/Sugars.yaml`).
