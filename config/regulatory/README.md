# Regulatory master data

**This folder is the one and only place compliance limits are defined.** Factories never
type limits: onboarding collects factory characteristics, the applicability engine
(`regulatory/rule_matcher.py`) decides which rules apply, and a reviewer confirms them.
Reports, the General simulator and the scenario simulators all read limits from here
through `regulatory/limits.py`. Site and device channel files never hold a limit (a
channel only carries `limit_ref`, the confirmed assignment ids).

To add or change a limit, edit `rules/*.yaml` (add a new version, do not overwrite a
verified one) and run `python -m regulatory.rule_validator`.

| File | Contents |
|---|---|
| `industries.yaml` | Industry categories, plant categories, process-unit/monitoring-point *suggestions* |
| `process_categories.yaml` | Process / technology master (rotary kiln, boiler, ETP, ...) |
| `attributes.yaml` | Factory attributes that rules may test (scope, type, unit, options) |
| `parameters.yaml` | Extra parameters/requirements not in `config/compliance/parameters.yaml` (e.g. stack height) |
| `precedence.yaml` | Reviewed precedence policies for overlapping requirements (empty by default) |
| `rules/*.yaml` | Compliance rules with versions, conditions, limits and calculations |

SUGAR / DISTILLERY / STEEL limits are in `rules/rules_sugar.yaml`, `rules_distillery.yaml`
and `rules_steel.yaml` (moved from the removed `config/compliance/industries.yaml`, rule
codes unchanged) with status `legacy_unverified`. Cement examples are in
`rules/cement_illustrative.yaml`.

## Rule status

| status | meaning |
|---|---|
| `verified` | Source, clause/table, dates and reviewer present; usable in production |
| `draft` | Being transcribed; not reviewed |
| `illustrative` | Example used to test the design; **not verified law** |
| `legacy_unverified` | In-house transcription (SUGAR/DISTILLERY/STEEL); needs source verification |
| `retired` | Kept for history; never assigned to new factories |

`python -m regulatory.rule_validator` checks the whole catalogue. A rule can only be
`verified` when it has a clause/table reference, an effective date and a reviewer.
There is no separate source register: rules are not cross-checked against a sources file.

## Conditions

Conditions are data, never code. Operators: `EQ NE GT GTE LT LTE IN NOT_IN BETWEEN
BEFORE ON_OR_AFTER AFTER IS_TRUE IS_FALSE`, nested with `all` / `any` / `not`.
`BETWEEN` takes explicit `min_inclusive` / `max_inclusive` flags so boundaries are
never implied.

## Calculations

Formula requirements (e.g. stack height) name an approved implementation in
`regulatory/calculations.py` (`power_law_v1`, `fixed_minimum_v1`) and supply typed
constants and inputs. Formula strings are documentation only and are never executed.

## Authority levels

`central_statutory`, `state_specific`, `consent_condition`, `internal_threshold` are kept
separate. When two applicable rules cover the same monitoring point and parameter the
engine reports a conflict and keeps both; it never picks the stricter or looser limit
unless a reviewed policy in `precedence.yaml` says how.

## Which fields onboarding asks for

Steps 2-4 show an optional field only when a rule of the selected industry uses it
(`regulatory/fields.py`): plant category (rule scope), commissioning date, production
capacity, process capacity, discharge destination (rule conditions or calculation
inputs), stack height (stack-height rules). Stack diameter is never needed by a rule.
Example: Stone Crushing (one SPM limit, no conditions) asks for none of them; Cement asks
for plant category, commissioning date and stack height.

Force a field on or off per industry in `industries.yaml`:

```yaml
  STONE_CRUSHING:
    onboarding_fields:
      show: [production_capacity]   # ask even though no rule needs it
      hide: []                      # never ask
```

Allowed names: plant_category, plant_commissioning_date, production_capacity,
process_capacity, stack_height_m, stack_diameter_m, discharge_destination.
