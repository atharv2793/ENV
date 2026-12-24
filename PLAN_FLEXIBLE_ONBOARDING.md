# Plan: smooth, flexible onboarding (any factory can be onboarded)

**Status: parts 1-5 and 7 built 2026-12-24 on branch env-22 (not committed); part 6 (gaps list)
not built, waiting for the owner.** Part 5 built as recommended (warning only).

## Owner's view (2026-12-24)

- The **results** (reports, dashboard, compliance) come from what is entered for the factory:
  its processes, monitoring points, channels and Step 6 limits. Confirmed in the code: reports
  read only the Step 6 limits of the active configuration; the plant category is used only in
  onboarding (which library limits to suggest, which plant details to ask, a warning) and
  stored in `sites` for information.
- The **catalogue** (industries, plant categories, rules) only **helps**: it suggests. It must
  never stop a factory from being onboarded. Example: India food processing lists 5
  subcategories; a real factory may be one of 8, 9, 10 others.
- **Country standards** (India / EU / US / China) are for **showing results** only (report
  periods, valid hour / day). No filtering of rules by country. (Side effect, accepted: the
  Step 6 library suggestions are India's rules whatever the country; they are suggestions only.)

## Where onboarding is not smooth today

| Step | Today | Problem |
|---|---|---|
| 2 Plant category | Catalogue list or "(not specified)" | A real subcategory not in the list cannot be named; reports and the database show nothing |
| 2 "Other industry" | Industry name only | Fine for limits (typed in Step 6), but plant details are not asked |
| 5 Applicability | Answers only from the catalogue's options | An answer that is not an option cannot be given; the step looks unfinished |
| 6 Limits | Library suggestions + free table | A typed limit has no source (reports say "entered in onboarding"); not clear to the user that a missing suggestion just means "type it from the consent" |
| All | Warnings and errors mixed | Missing catalogue knowledge must never look like a mistake |

## The plan

| Part | What | Main files |
|---|---|---|
| **1. "Other" plant category** | Step 2: **Other (not in the list)** + a box for its name ("Dairy", "Malt"). Stored with the site (configuration version and the `sites` table). Step 6 then says plainly: "no library limits for this category: enter the limits from the factory's consent"; library rules of the industry that do not depend on the category are still suggested. | `tools/onboarding_wizard.py`, `onboarding/validation.py`, `onboarding/persistence.py` |
| **2. "Other" answers in Step 5** | Every answer list gets **Other** + text. Rules that depend on that answer are listed as "not suggested (answer not in the catalogue)", never as an error. | `tools/onboarding_wizard.py`, `regulatory/rule_matcher.py` (only: "other" matches nothing) |
| **3. Never blocked** | Missing catalogue knowledge is a **warning** (or an info line), never an error. Errors stay only for real mistakes: no site_id, a limit without unit, impossible value, duplicate limit, a channel without registers, two DAS on one address. A factory can always be activated once points, channels and limits are entered. | `onboarding/validation.py` |
| **4. Source of a typed limit** | *Dropped by the owner on 2026-12-24: Step 6 does not show the source.* Was: Step 6 **source** column (e.g. "CTO MPCB/123, valid to 2027-03-31"); reports show it ("Site limit: CTO MPCB/123") instead of "entered in onboarding". | `tools/onboarding_wizard.py`, `onboarding/site_limits.py` (reports already show `source`) |
| **5. Cross-check with a suggestion** (question 1) | When the library suggests a limit for the same point and parameter and the typed one differs: looser = strong warning, stricter = a note, same = stays linked to the rule. Never picks a value. | `onboarding/site_limits.py`, `tools/onboarding_wizard.py` |
| **6. Catalogue gaps list** (question 2) | Every "Other" used by an activated site (site, step, what was typed), so the catalogue can be completed later; sites are never changed automatically. | new `onboarding/catalogue_gaps.py`, a list on the onboarding page |
| **7. Tests and docs** | Today's sites unchanged (same suggestions and limits); an "Other" category site activates with typed limits; Step 5 "Other"; no error from missing catalogue knowledge; source shown in reports. README, HANDOFF. | `tests/`, docs |

Order: 1 + 3 -> 2 -> 4 -> 5 -> 6 -> 7.

## What does not change

- Existing sites keep exactly their categories, limits and results.
- Limits are never invented; the stricter or looser one is never chosen automatically.
- Country standards: results only.
- No database migration (the draft, the configuration version and `sites.plant_category`
  already hold what is needed; an "Other" category is stored as its typed name).

## Questions for the owner

1. **Part 5, cross-check:** build it (warning only, recommended), or leave it out?
2. **Part 6, gaps list:** build it now (read from the activated configurations, no new table),
   or later?
