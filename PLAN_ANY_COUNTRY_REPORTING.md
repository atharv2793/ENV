# Plan: reporting for any country (any averaging period)

## Part 1 (priority, in progress on branch `env-21`): every DAS → proper reports

Take whatever the DAS sends (1 s, 1 min, 2–30 min, 1 hr), store it as sent, and build the
report periods 15m, 30m, 1h, 8h, 1d, 1mo, 1y. A report period is shown only when it equals,
or is a whole multiple of, what the DAS sends. Otherwise it is hidden, with the reason.

Decisions (owner, 2026-12-23):
1. A period that isn't a whole multiple (10-min DAS → 15-min report) is **hidden**, not estimated.
2. Validity is 75 %, as today (15m: 12 of 15; 1h: 3 of 4; 8h: 6 of 8; 1d: 18 of 24; month and year: 75 % of days).
3. 8-hour windows are **fixed**: 00–08, 08–16, 16–24, site time.
4. Month and year are **calendar** months and years.

| Phase | Steps | Status |
|---|---|---|
| A: input | `period_n` DAS type with `period_minutes` (2 3 4 5 6 10 12 15 20 30 60); readings with any `<N>m` code; migration 004 (`das_period_values`, `period_values`); ingester stores N-min values (kept in the buffer until 004 is applied); gaps; "not updating / DAS clock behind" warning | **done** (`common/periods.py`, tests in `tests/test_any_period.py`) |
| B: build | 30m, 1h, 8h, 1d into `period_values`; 1mo and 1y worked out from daily values | **done** |
| C: show | reports and dashboard periods with "not available" reasons; onboarding "every N min" field; live test warns when the DAS time does not fit N | **done** |
| D: proof | simulator N-minute mode, live Modbus check, README and HANDOFF | **done** (live collector run waits for migration 004) |

Keep validity rules in settings (data_rules.yaml), one line per period, so Part 2 can
replace them per country without rework.

**Part 2 progress (2026-12-23):** the dashboard and reports now follow the site's monitoring
standard, for India, EU, US and China (done on env-21; see README "Monitoring standard").
Still open from Part 2: limits matched to their own period, US 30-day rolling average,
"plant not operating" flag, more countries.

## Part 2 (later): rules for each country

**Status: plan only, not started.** Written 2026-12-23. Start only when the owner says go,
and re-check the code first, because it may have changed since this was written.

## Why

Today the system is set up for India (CPCB): reports and exceedance checks are built on fixed
15-minute blocks, and hours are made from 3 of 4 blocks. Other countries use other periods:

| Country | Limit applies to | Valid when |
|---|---|---|
| India (CPCB) | 15 min | 12 of 15 minutes; hour = 3 of 4 blocks |
| EU (Industrial Emissions Directive, incinerators) | 30 min and daily | day: at most 5 of 48 half-hours missing; at most 10 days a year discarded |
| USA (EPA Part 60) | 1 hour | a valid value in each 15-min quarter of the hour |
| USA (power plants, MATS / NSPS Da) | 30-day rolling | average of valid hours over the last 30 operating days |
| China (HJ 75-2017) | 1 hour | at least 45 valid minutes |
| South Korea (TMS) | 30 min | validity rule not confirmed |
| South Africa | daily | validity rule not confirmed |

Every country works the same way: short values are averaged into longer ones, and each average
counts only when enough data is there. Only the **periods** and the **validity rules** change.
Our stored 1-minute values already serve any country; the India-only part is everything built
on top of them.

## The idea

Move the India choices out of fixed code and into settings:

1. **Standard file**, one per country or rule set: which periods to build and when each one is valid.
2. **Site setting**: each site picks a standard. A site with none gets India, so it doesn't change.
3. **Limit period**: each limit says which period it is checked against.

## What stays exactly the same

- DAS simulator, Modbus reading, register scanner, adapters, disk buffer.
- Existing tables (`minute_values`, `das_block_values`, `hourly_values`) and migrations 001–003.
- India sites: same numbers, same reports, same alerts.
- Standing decisions: no O2 correction, Modbus only, no sending data to the regulator,
  STACK/EFFLUENT only, never invent limits or periods.

## Period list (fixed codes)

| Code | Meaning | Kind | Built from | Stored? |
|---|---|---|---|---|
| `1m` | 1 minute | fixed | DAS / collector | yes (already) |
| `10m` | 10 minutes | fixed | 1m | yes, new |
| `15m` | 15 minutes | fixed | 1m | yes (already) |
| `30m` | 30 minutes | fixed | 1m | yes, new |
| `1h` | 1 hour | fixed | 1m or 15m | yes (already) |
| `1d` | 1 day (site timezone) | fixed | 1h or 30m | yes, new |
| `30d` | last 30 days, recalculated daily | rolling | 1d | no, worked out when shown |
| `1mo` | calendar month | calendar | 1d | no, worked out when shown |
| `1y` | calendar year | calendar | 1d | no, worked out when shown |

More codes (for example `6m` or `365d`) can be added later. Rolling and calendar periods are
different numbers, so they get different codes (`30d` is not the same as `1mo`).

## Example standard files

```yaml
# config/standards/india_cpcb.yaml  (must give exactly today's results)
minute: {min_valid_fraction: 0.75}
periods:
  - {code: 15m, from: 1m,  rule: min_fraction, value: 0.75}   # 12 of 15
  - {code: 1h,  from: 15m, rule: min_count,    value: 3}      # 3 of 4
compliance_period: 15m

# config/standards/eu_ied.yaml
periods:
  - {code: 30m, from: 1m,  rule: min_fraction, value: 0.75}
  - {code: 1d,  from: 30m, rule: max_missing,  value: 5}      # at most 5 of 48 missing
compliance_period: 30m

# config/standards/us_part60.yaml
periods:
  - {code: 1h,  from: 1m, rule: each_quarter}                 # a valid value in each 15-min quarter
  - {code: 30d, from: 1h, rule: min_count, value: null}       # owner must enter the official number
compliance_period: 1h

# config/standards/china_hj75.yaml
periods:
  - {code: 1h, from: 1m, rule: min_count, value: 45}          # 45 of 60 minutes
compliance_period: 1h
```

The validity rule kinds are written once and shared:

- `min_fraction`: a share of the pieces must be valid.
- `min_count`: a number of pieces must be valid.
- `max_missing`: no more than N pieces may be missing.
- `each_quarter`: every quarter-hour needs a valid value.

## Steps

### Phase A: Foundations (nothing visible changes)

**Step 1. Period list and standard files**
- New `common/periods.py`: the code list and its checks.
- New `common/standards.py`: loads and checks `config/standards/*.yaml`.
- Four starting files: India, EU, US, China.
- `common/averaging.py`: one general "is this period valid under this rule" function. The
  existing functions stay and call it.
- Tests: the India file reproduces `config/data_rules.yaml` exactly, and each rule kind has
  its own tests.

**Step 2. A site picks its standard**
- Onboarding Step 1 gets a "Monitoring standard" dropdown, saved as `standard: india_cpcb` in `site.yaml`.
- A site without the setting is treated as India.
- The collector loads the standard with the profile.

**Step 3. Database: migration 004 (additions only)**
- New table `period_values`: site, station, parameter, period code, start, end, value, status,
  valid count, expected count, source (das/collector), computed time.
- New column `limit_period` next to the existing free-text averaging field, which is kept.
- No drops and no rewrites of existing rows. Copy the result into `sql/schema.sql` the same way 003 was.
- Apply to a real database only with the owner's approval.

### Phase B: Building the values

**Step 4. The collector builds periods from the standard**
- The aggregator builds the standard's periods in order (for example 1m → 30m → 1d).
- India keeps writing the old 15m and 1h tables exactly as now. Extra periods go to `period_values`.
- Same safety rules as today: never overwrite DAS values, recompute recent windows each cycle,
  use the site timezone for day boundaries.

**Step 5. Long periods (30d, 1mo, 1y)**
- Worked out from daily values when a report or dashboard is opened; not stored.
- Each needs a validity rule in the standard. When the rule isn't met, show "not enough data",
  not a number.

### Phase C: Limits use their own period

**Step 6. A period on every limit**
- Onboarding limits Step 6 gets a period dropdown with the codes above.
- Catalogue rules: `averaging_period` uses the same codes.
- Old free text ("daily average", "15 min", "hourly") is converted to a code only when the
  meaning is clear. Anything else stays "not stated". Never guess.
- The wizard shows an error when a limit's period can't be built from what the DAS sends
  (for example `10m` from a DAS that only sends 15-min values).

**Step 7. Exceedance checks per period**
- Each limit is compared only with values of its own period (30m limit against 30-min values,
  1d against daily values, 30d against the 30-day rolling average).
- When the period isn't stated, keep today's behaviour (the site's main period) and show
  "period not stated in rule".
- Change `tools/reports.py` and `tools/dashboard_data.py` together so they always agree.

### Phase D: Reports and screens

**Step 8. Reports**
- `GRANULARITIES` in `tools/reports.py` (today fixed to 15-min, 1-min and 1-hour) comes from
  the site's standard, plus 1-minute.
- The default is the standard's `compliance_period`.
- Summary shows "values over limit" and "data capture %" for each period.

**Step 9. Dashboard and collector screen**
- Each limit is shown with its period, for example "SO2 ≤ 100 mg/Nm³ (30-min)".
- "Days exceeded" stays for daily limits. Other limits show "periods exceeded".
- The collector screen shows which standard the site uses.

### Phase E: Proof and documentation

**Step 10. Simulator and tests**
- EU and US test sites, and a full live run like the one for migration 003.
- Regression test: existing India sites (for example `zz_sugar_two_stacks`) give the same results as before.

**Step 11. Documentation**
- README and HANDOFF: standards, the period list, and how to add a country with one YAML file
  and no code change.

Stop after each phase so the owner can check it before the next one.

## Open decisions (answer before starting)

1. **Countries in the first version:** India plus EU, US and China as files? (Suggested: all four.)
2. **"Not operating" status:** the EU and US leave out start-up, shut-down and plant-off time.
   Add it now or later? (Suggested: later, as its own step.)
3. **India storage:** keep the old tables for India only (suggested), or also copy India's values
   into `period_values`?
4. **Validity numbers for 30d, 1mo and 1y:** where no official rule gives one, the owner enters
   it in the standard file. We don't invent it.

## What this does not solve on its own

- Catalogue limits have `averaging_period` empty today. Someone has to fill it in from the official rule.
- A DAS that only sends 15-min or 1-hour values can't give shorter periods.
- Start-up and shut-down time stays in the averages until decision 2 is done.

## Sources (research 2026-12-23)

- EU IED Annex VI Part 8: https://legislation.gov.uk/eudr/2010/75/annex/VI/part/8/adopted/data.xht
- US 40 CFR 60.13: https://www.ecfr.gov/current/title-40/chapter-I/subchapter-C/part-60/subpart-A/section-60.13
- US MATS 30-day rolling (40 CFR 63.7525): https://www.law.cornell.edu/cfr/text/40/63.7525
- China HJ 75-2017: https://codeofchina.com/standard/HJ75-2017.html
- India CPCB OCEMS: https://cpcb.nic.in/upload/thrust-area/ocems_data_submission.pdf
- South Korea TMS (KOICA): https://www.unescap.org/sites/default/d8files/event-documents/1.1%20Situation%20and%20Monitoring%20system%20of%20air%20pollution%20in%20the%20Republic%20of%20Korea_by%20Young%20Seop%20Shin%20%28KOICA%29.pdf
- South Africa (Eskom monthly report): https://www.eskom.co.za/dataportal/wp-content/uploads/2025/04/Monthly-Emissions-Report-_November-2024.pdf
