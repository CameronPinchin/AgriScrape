"""
validator.py

Checks what the extractor returned and flags anything worth a second look, 
important for a rule-based extractor, where a missed
section heading silently means a legitimately-present field comes back
empty rather than the extractor "knowing" it failed.

"""

from __future__ import annotations

REQUIRED_FIELDS = [
    "program_name",
    "description",
    "year",
    "eligibility_requirements",
    "financial_assistance",
    "eligible_expenses",
]

SCORED_FIELDS = [f for f in REQUIRED_FIELDS if f != "eligible_expenses"]


def validate_record(extracted: dict) -> tuple[dict, float, list[str]]:
    issues: list[str] = []
    cleaned = {field: str(extracted.get(field, "")).strip() for field in REQUIRED_FIELDS}

    filled_count = sum(1 for field in SCORED_FIELDS if cleaned[field])
    confidence = round(filled_count / len(SCORED_FIELDS), 2)

    if not cleaned["program_name"]:
        issues.append("missing program_name")
    if not cleaned["financial_assistance"]:
        issues.append("missing financial_assistance -- no matching section heading or $/% found")
    if not cleaned["eligibility_requirements"]:
        issues.append("missing eligibility_requirements -- no matching section heading found")
    if not cleaned["description"]:
        issues.append("missing description -- no intro paragraph found before first heading")
    if not cleaned["year"]:
        issues.append("missing year -- no year/range/'ongoing' pattern found")
    if confidence < 1.0:
        issues.append(f"only {filled_count}/{len(SCORED_FIELDS)} core fields filled")

    return cleaned, confidence, issues
