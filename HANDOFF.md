# OCEMS Pipeline — Development Handoff

_Last updated: 2026-12-17_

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
- `das_simulator/run_site.py` — runs the generated config using the **same** `DasEngine`, Modbus datastore/register map, metadata map, and 1-min/15-min publishing as the scenario simulators.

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
  - Company / factory name, site id, state rules board, timezone
  - Industry, industry label, industry codes, attributes
  - Address, city, district, geographic state
  - Geographic state auto-maps to matching state rules file via `match_state_for_geography`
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
- State rules: `config/states/` has:
  - `cpcb_mpcb.yaml` (Maharashtra)
  - `cpcb_gpcb.yaml` (Gujarat)
  - `cpcb_kspcb.yaml` (Karnataka)
  - `cpcb_rpcb.yaml` (Rajasthan)
  - `cpcb_tnpcb.yaml` (Tamil Nadu)
- `common/state_rules.py` — lists state metadata and maps geographic states to state rule keys.

### E. Reports

`tools/reports.py`:

- Factory intro / company info in report header
- Stations summary
- **Live limits read from `industries.yaml` at report time** (no frozen snapshot)
- Uses `match_preview_item` per channel so multi-outlet industries get distinct correct limits
- `Parameter Summary` has **Process / Category** column
- Exports: Excel, PDF, CSV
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

## 3. Important invariants / constraints

When extending, preserve these:

1. **Simulator generation is parameter-driven**, not industry-driven. Industry/conditions drive compliance/reporting only.
2. **Do not change**:
   - DAS engine logic (`das_simulator/das_engine.py`)
   - Modbus register map/layout (`common/register_map.py`, `das_simulator/metadata_map.py`, profile v2 layout)
   - simulator write logic
   - collector read/store/rollup logic (`gateway/collector.py`, `gateway/rollup.py`, etc.)
   Keep changes additive and backward-compatible with existing site/device YAMLs.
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

# offline validation of a site
.venv\Scripts\python.exe -m tools.validate_site config\sites\Sugar_mills\site.yaml --offline

# generate generic simulator config for a site
.venv\Scripts\python.exe -m tools.build_site_sim config\sites\<site>\site.yaml --port 5030

# run generated generic simulator
.venv\Scripts\python.exe -m das_simulator.run_site --config-dir .runtime\sim\<site_id> --port 5030

# run scenario simulator in isolated runtime dir
.venv\Scripts\python.exe -m tools.build_scenario scenarios/sugar.yaml --port 5099
.venv\Scripts\python.exe -m das_simulator.run_scenario scenarios/sugar.yaml --port 5099 --config-dir .runtime\sim\scenario_sugar
```

`streamlit run app.py` is the normal UI; `Collector & Simulator` has the collector cards, health/DB status, and the three simulator cards.

---

## 5. Verification done previously

- Full STEEL flow: `industry_parameter_preview("STEEL", {})` -> 17 channels across 5 outlet categories -> onboarding -> General simulator -> per-outlet limits resolved correctly (Blast Furnace TSS max 50, Rolling Mill pH 6–9) -> Excel/PDF exports work.
- Three simulators (Sugar/Distillery/General) started and stopped simultaneously on separate ports.
- Temporary General simulator connection test passed for `Sugar_s` (6/6 usable 1-min channels) and cleaned up after itself.
- `compileall` passes.
- Offline validation passes for existing `Sugar_mills`, `Sugar_s` earlier, and `simulator_site` earlier (demo now removed).
- Site list contains no `sugar_demo` demo site; building scenarios no longer creates `config/sites/simulator_site.yaml`.

There is no formal committed pytest test suite yet; testing has been ad hoc Python/PowerShell scripts.

---

## 6. Known limitations / possible next work

- **State mapping coverage:** only Maharashtra, Gujarat, Karnataka, Rajasthan, Tamil Nadu currently mapped. For another state, add a rules YAML under `config/states/` with `geographic_states: [State Name]`; the onboarding geographic-state mapping picks it up automatically.
- **Factory address for new customers:** captured in onboarding fields (address, city, district, geographic state, timezone) and saved to site YAML + PostgreSQL + report header. Last user question was about how a new company's address/state mapping works; explained that the customer provides the address and geographic state auto-maps to the state board rule file.
- **Real DAS register addresses:** cannot be inferred from company/address. Use vendor register document or the sidebar **Register scanner** helper; enter addresses in Tab 3; run Test connection. General simulator does not need real DAS addresses because it uses generated runtime device map.
- **General simulator vs scenarios:** Sugar/Distillery scenario simulators include planned excursions/gaps from scenario YAML. General simulator has default simulation settings (gap probability 0.002 etc.) and no hand-authored excursions; it is site-driven and arbitrary-industry.
- **Temp simulator test wait:** takes up to ~1 minute because DAS engine publishes first 1-minute value at next minute boundary (spinner explains). This is intentional to avoid changing DAS engine logic.
- **Running processes:** user has `Sugars` General simulator (port 5020) and collector running; remember collector reads generated runtime config `.runtime/sim/Sugars/site.yaml`, not necessarily the original site file path.
- Before committing, check `git status` carefully and **do not include/delete** untracked user files (`config/sites/Sugars.yaml`, `config/devices/Sugars.yaml`).
