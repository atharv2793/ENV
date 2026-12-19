"""Rule-driven factory onboarding (pure logic; the Streamlit UI is tools/onboarding_wizard.py).

    models.py          onboarding draft structure, stable IDs, suggestions
    compliance.py      review decisions -> confirmed compliance assignments
    device_mapping.py  devices, channels, channel -> monitoring-point mappings, YAML export
    validation.py      step-by-step validation of a draft
    drafts.py          save / load / import drafts
    persistence.py     PostgreSQL persistence (registry, regulatory master, assignments)
"""
