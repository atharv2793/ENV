# Regulatory master data

**This folder is the standards library (India: CPCB / E(P) Rules).** Since env-19 a site's
limits are entered in onboarding Step 6 ("Limits"): point, parameter, limit type, value(s)
and unit. The library is an optional helper: the applicability engine
(`regulatory/rule_matcher.py`) finds the rules that fit and "Fill from the standards library"
copies them in; the rule code, source and averaging are kept in the site file (not shown in
Step 6). Editing a library value turns the row into the site's
own limit. Limits are saved in the site file's `onboarding.site_limits`
and read by reports and the General simulator through `regulatory/limits.py`. Device channel
config never holds a limit. Sites made before env-19 still use their confirmed assignments.

To add or change a limit, edit `rules/*.yaml` (add a new version when a limit changes, so old
reports keep the old value) and run `python -m regulatory.rule_validator`.

| File | Contents |
|---|---|
| `industries.yaml` | Industry categories, plant categories, process-unit/monitoring-point *suggestions* |
| `process_categories.yaml` | Process / technology master (rotary kiln, boiler, ETP, ...) |
| `attributes.yaml` | Factory attributes that rules may test (scope, type, unit, options) |
| `parameters.yaml` | Extra parameters/requirements not in `config/compliance/parameters.yaml` (currently none) |
| `precedence.yaml` | Reviewed precedence policies for overlapping requirements (empty by default) |
| `rules/*.yaml` | Compliance rules with versions, conditions, limits and calculations |

SUGAR limits are in `rules/rules_sugar.yaml` (moved from the removed
`config/compliance/industries.yaml`, rule codes unchanged) with status `legacy_unverified`.
The old DISTILLERY, STEEL and GENERIC entries were removed, to be re-added from official tables. CEMENT limits
(rotary kiln without co-processing: PM by commissioning date and location, SO2 by limestone
pyritic sulphur, NOx by commissioning date and kiln technology; CPCB CEMS Guidelines S.No. 2)
are in `rules/rules_cement.yaml` with status `draft`. Plants **with co-processing of wastes**
(plant category `WITH_CO_PROCESSING`; same PM / SO2 / NOx rows, CPCB CEMS Guidelines S.No. 2,
pp. 63-66) have their own rules in `rules/rules_cement_coprocessing.yaml` (codes `CEM-COP-KILN-*`).
FOOD_FRUIT_PROCESSING effluent limits (E(P) Rules 1986, Sch. I, S.No. 51: soft drinks, fruit &
vegetables, bakery, confectioneries; selected by plant category and production capacity in
MT/day) are in `rules/rules_food_processing.yaml` with status `draft`. The "disposal via
septic tank" bands set no numeric limit and are not encoded.

TEXTILE effluent limits (G.S.R. 978(E), 10.10.2016: E(P) Rules 1986 Sch. I S.No. 6
substituted, S.No. 7 and 92 omitted) are in `rules/rules_textile.yaml` with status `draft`:
pH, suspended solids, BOD, oil & grease, COD and TDS at the final treated effluent outlet,
the same for every textile unit (no plant category). The lab-tested parameters (colour, total
chromium, sulphide, phenolic compounds, SAR, ammoniacal nitrogen) are left out by the owner's
decision, because OCEMS does not measure them. TDS does not apply to discharge into the sea
(note 2, Step 5 *receiving environment*) and is worked out from the intake water TDS (note 7,
Step 5 *TDS of the intake water*): 2100 mg/l, or intake + 1000 above 1100 mg/l, at most 3100.

BATTERY limits (E(P) Rules 1986 Sch. I S.No. 81, G.S.R. 7(E), 22.12.1998) are in
`rules/rules_battery.yaml` with status `draft`, by plant category: LEAD_ACID (PM 25 mg/Nm3 at
grid casting, oxide manufacturing, paste mixing and assembling stacks, 150 at the PVC section;
effluent pH 6.5-8.5, suspended solids 50), DRY_CELL (PM 50; effluent pH, TSS 100) and
SECONDARY_LEAD_SMELTER (PM 50; no effluent standard in the notification). Each emission source
is its own process category (`BATTERY_*`, `DRY_CELL_PROCESS`, `LEAD_SMELTING`). Lead,
manganese, mercury and zinc are lab tests and are left out by the owner's decision; the 30 m
minimum stack height is not assessed.

Coal / lignite THERMAL_POWER limits (EP Rules Sch. I S.No. 25: PM, SO2, NOx, Hg by unit
installation date and MW, SO2 applicability by location category A/B/C, retirement
exemptions) are in `rules/rules_thermal_power.yaml` with status `draft`. Each generating unit
is a `TPP_UNIT` process unit with its own installation date and capacity.

## Rule status

Limit values are checked against the government text by the team **before** they are
entered here, so the platform does not ask for verification: there are no
acknowledgements, no "not verified" warnings and no required review fields. `status` is
kept only as a label; the one status with an effect is `retired` (never assigned to a
factory). `python -m regulatory.rule_validator` checks structure only (codes, units,
conditions, calculations, overlapping versions).

## Conditions

Conditions are data, never code. Operators: `EQ NE GT GTE LT LTE IN NOT_IN BETWEEN
BEFORE ON_OR_AFTER AFTER IS_TRUE IS_FALSE`, nested with `all` / `any` / `not`.
`BETWEEN` takes explicit `min_inclusive` / `max_inclusive` flags so boundaries are
never implied.

## Calculations

Formula requirements name an approved implementation in `regulatory/calculations.py`
(`power_law_v1`, `fixed_minimum_v1`, `intake_increment_cap_v1`) and supply typed constants
and inputs. Formula strings are documentation only and are never executed. Used by
TEXTILE-TDS (`intake_increment_cap_v1`); Step 6 suggests the worked-out value as a plain
limit, so reports compare against a number, never a formula.

Stack height is not part of the platform: it checks measured emission values against
limits, and a chimney's physical height (a consent / construction matter) is never asked,
calculated or assessed.

## Authority levels

`central_statutory`, `state_specific`, `consent_condition`, `internal_threshold` are kept
separate. When two applicable rules cover the same monitoring point and parameter the
engine reports a conflict and keeps both; it never picks the stricter or looser limit
unless a reviewed policy in `precedence.yaml` says how.

## Which fields onboarding asks for

Steps 2-4 show an optional field only when a rule of the selected industry uses it
(`regulatory/fields.py`): plant category (rule scope), commissioning date, production
capacity, process capacity, discharge destination (rule conditions or calculation
inputs).
Example: Stone Crushing (one SPM limit, no conditions) asks for none of them; Cement asks
for plant category and commissioning date.

Force a field on or off per industry in `industries.yaml`:

```yaml
  STONE_CRUSHING:
    onboarding_fields:
      show: [production_capacity]   # ask even though no rule needs it
      hide: []                      # never ask
```

Allowed names: plant_category, plant_commissioning_date, production_capacity,
process_capacity, discharge_destination.
