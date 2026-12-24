# Plan: database as the master configuration (any number of DAS per factory)

**Status: approved 2026-12-24; phases A-E built on branch env-22 (2026-12-24), not committed.**
Written 2026-12-24.

| Phase | State | How it was checked |
|---|---|---|
| A | done | import `--apply` of the 7 YAML sites; for each, the database profile and limits equal the YAML ones |
| B | done | zz_sugar_two_stacks collected from the database; zz_two_das: 2 simulators (5020 averages, 5021 instant), both stored under one site_id, DAS2 stopped -> DAS1 kept storing |
| C | done | every page run (AppTest) with `config/sites` renamed away: no exceptions |
| D | done, see notes | zz_two_das activated through the wizard's activation code (scripted, not clicked through the UI) and shown in reports |
| E | done | `tests/test_site_config.py` (25); full suite 241 OK; README, HANDOFF section J |

Notes: later on 2026-12-24 the owner decided the view copy is unnecessary: activation writes
no file at all; Step 8 shows each DAS's YAML with Download buttons. The order "A -> B, then stop for the owner
to test" was replaced by the owner's "do start complete all phase".

**Owner decisions (2026-12-24): all five as recommended.** (1) local cache of the last good
configuration when the database is down at start; (2) old database-only sites listed as
"setup incomplete"; (3) reload automatically when a new configuration is activated;
(4) mixed DAS kinds, split stations, one process per DAS, ports 5020, 5021 ...; (5) YAML is
**for viewing only**: an export the project never reads at run time.
Re-check the code first; it may have changed since this was written.

## Why

Today one factory's setup lives in several copies, and the YAML copy is the one that counts:

| Copy | Where | Used by |
|---|---|---|
| Onboarding draft | `config/onboarding/<site>.json` | onboarding wizard |
| Site + device files | `config/sites/<site>/site.yaml` + `<device>.yaml` | collector, reports, dashboard, limits, live test, simulator builder (18 program files) |
| Simulator files | `.runtime/sim/<site>/` | simulator (generated) |
| Database | `sites`, `sources`, `connection_profiles`, `source_points`, `monitoring_points`, `monitored_parameters`, `point_mappings`, `compliance_assignments`, `config_versions` | written at activation, **read by nothing at run time** |

Problems this causes:
- A hand edit or a lost YAML file changes what the collector does, while the database says something else.
- `site.yaml` names one device (`device: DAS1`), so a factory with 2 or 3 DAS units cannot run.
- Every new option (standard, N-minute DAS, instant DAS) needed the YAML writer, loader, codec and
  checks changed.

## What the database already has (checked 2026-12-24)

- `sources`: one row per DAS (14 rows); a site may have many.
- `connection_profiles`: host / port / COM port / unit id per DAS.
- `source_points`: every channel with its registers, data type, word order, status map (69 rows).
- `monitoring_points`, `monitored_parameters`, `point_mappings`: which channel is which station / parameter.
- `compliance_assignments`: the limits each parameter is checked against.
- `config_versions`: each activation with its full snapshot (the draft), version number, active / retired.

**Missing at run time:** the DAS options (`das_type`, `status_type`, `status_bits`, `ts_format`,
`period_minutes`) are not in `sources.config`; the site's monitoring standard is not stored; nothing
loads a run-time profile from these tables. Also, 9 sites in the database have no YAML site
(older tests, e.g. `acme_kiln`), and `Sugars` has no active configuration.

## The idea

- The **active configuration version** in the database is the master for every site.
- On activation, onboarding stores in that version the exact **run-time profile of each DAS**
  (the same content the YAML gives today, encoded with `core/profile_codec.py`), and fills the
  missing DAS options into `sources.config`.
- Everything that runs (collector, reports, dashboard, limits, live readings, simulator, live
  test) loads the site from the database: **one profile per DAS**, all with the same `site_id`.
- YAML is no longer needed: an **Export to YAML** button (backup / reading) and a one-time
  **import** of today's YAML sites. Nothing is lost.
- Many DAS per factory come naturally: one collector loop per DAS (one row in `sources`).
- Every change is a new configuration version: what changed and when, and a way back.

```
Database (active config version of the site)
 ├─ DAS1  port 5020, das_averages   → collector 1 → buffer <site>__DAS1 ┐
 ├─ DAS2  port 5021, instant (1 s)  → collector 2 → buffer <site>__DAS2 ├→ same tables, same site_id
 └─ DAS3  COM3 RTU, period_1h       → collector 3 → buffer <site>__DAS3 ┘
```

This replaces the earlier multi-DAS idea of a `devices:` list in site.yaml.

## Stays exactly the same

Modbus reader, adapters, DAS simulator logic, register map, record format, measurement tables,
migrations 001-004, stored rows of existing sites, the rules of the collector (buffer first,
store after), regulatory catalogue files (`config/regulatory`), standards files
(`config/standards`), `config/data_rules.yaml`.

## Phases

| Phase | What | Main files | Done when |
|---|---|---|---|
| **A. Database holds the full setup** | Activation also stores each DAS's run-time profile in the config version, and the DAS options in `sources.config`. New `load_site_devices(conn, site_id)` returns one profile per DAS from the active version. Import tool: each YAML site → a new config version (`python -m tools.import_sites`). | `onboarding/persistence.py`, `core/profile_codec.py`, new `storage/site_config.py`, new `tools/import_sites.py` | For all 6 YAML sites, the profile loaded from the database equals the one loaded from YAML (test) |
| **B. Collector from the database** | `python -m gateway.collector <site_id>` starts one loop per DAS; buffer per DAS (`<site>__<device>`; a single-DAS site keeps today's buffer name, so nothing waiting is lost). One DAS down never stops the others. The aggregator works on each DAS's channels only (needed when DAS units of different kinds share a site). Local cache of the last good configuration so the collector can start while the database is down (decision 1). Reload when a new configuration version is activated (decision 3). | `gateway/collector.py`, `gateway/buffer.py`, `gateway/aggregator.py`, `tools/process_control.py` | 2 simulators (5020, 5021) for one factory, both stored under one site_id; stop one, the other keeps storing |
| **C. Screens from the database** | Site pickers list sites from the database (active configuration). Reports, dashboard, live readings and limits read the database (`compliance_assignments` for limits instead of `limit_ref` in site.yaml). Report periods per station from its own DAS. | `tools/reports.py`, `tools/dashboard*.py`, `regulatory/limits.py`, `tools/collector_ui.py`, `app.py` | Every page works with no `config/sites` folder present (test with a renamed folder) |
| **D. Onboarding without YAML** | Activation writes only to the database (+ draft). "Edit an existing site" starts from the database version, not from YAML. Step 7: many DAS, simulator ports 5020, 5021 … filled in automatically. Step 8: live test per DAS. Export to YAML button. Simulator builder from the database (its `.runtime/sim` files stay generated). | `tools/onboarding_wizard.py`, `onboarding/drafts.py`, `onboarding/device_mapping.py`, `tools/validate_site.py`, `tools/build_site_sim.py` | Onboard a new 2-DAS factory from start to reports with no YAML written |
| **E. Clean-up and proof** | YAML loader kept only for import / export. README, HANDOFF. Tests: single-DAS sites unchanged, 2- and 3-DAS sites, duplicate channel refused, DAS of different kinds in one site, database down at collector start, new version reloaded. Live run with 2 simulators. | `tests/`, docs | Full suite green, live run checked |

Order: A → B, then stop for the owner to test. Then C → D → E.

## Database changes

Probably none to the measurement tables. Additive only, if needed:
- `sites.standard` (or keep the standard inside the configuration version: no migration).
- Optional `device` column on the value tables, to see which DAS sent a value (not in this plan
  unless asked).
Any migration is shown first and applied only when the owner says so.

## Decisions for the owner

1. **Database down when a collector starts:** use the local cache of the last good configuration
   (recommended: the collector still reads the DAS and buffers) or refuse to start?
2. **9 database sites with no YAML / no run-time profile** (old tests such as `acme_kiln`): leave
   them listed as "setup incomplete, activate again in onboarding" (recommended) or remove them?
3. **New configuration activated while a collector runs:** reload automatically within a minute
   (recommended) or only on restart?
4. From the multi-DAS plan (still apply): DAS units of different kinds in one factory: yes;
   one station's parameters split across DAS units: yes (same station + parameter twice: refused);
   one process per DAS; simulator ports 5020, 5021 … automatically, editable.
5. **Keep Export to YAML** as a button (recommended) or drop YAML completely?

## Before starting

The env-21 work (any DAS period, country standards, migration 004) is not committed yet. Commit
it first so this work starts from a clean point (owner commits, or asks for it).
