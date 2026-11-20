"""
document_classifier.py

Responsible for ONE thing: classify a retrieved document's ROLE (landing
page, guidelines, application form, resource, faq, news release, unknown).
Rule-based on URL patterns + content type, per the project's design
philosophy of deterministic discovery before any LLM step.

Classification never fails/raises -- an unrecognized document just becomes
"unknown", which downstream stages can flag rather than crash on.

WHY "resource" EXISTS (the BC over-collection fix)
--------------------------------------------------
Previously, ANY pdf with no keyword match defaulted to "guidelines". BC
program pages attach many applicant TOOLS -- sample logs, checklists,
templates, translated copies, resource lists, case studies -- and every one
of them became "guidelines", so 13+ tool PDFs outranked the real program
page in document selection (the "SAMPLE MEETING LOG" winning extraction).

These tools are NOT the program description. They're now classified as
"resource" -- a low-priority role that ranks BELOW the landing page and
real guidelines in order_documents, so it's only used as a last resort.
The resource check runs BEFORE the pdf-defaults-to-guidelines fallback,
which is the specific line that caused the mislabeling.
"""

from __future__ import annotations

import re

from common.crawler import RawDocument
from common.models import ALLOWED_DOCUMENT_TYPES

DEFAULT_TYPE_KEYWORDS = {
    "guidelines": ["guideline", "guidelines"],
    "application_form": ["application", "apply", "form"],
    "faq": ["faq", "frequently-asked", "frequently_asked"],
    "news_release": ["news", "newsroom", "release", "media-release"],
}

# Filename/URL signals that a PDF is an applicant TOOL/RESOURCE, not the
# program's own guidelines. Checked before the pdf->guidelines fallback.
# Ordered by how strongly each implies "supporting material, not program".
RESOURCE_URL_PATTERNS = [
    r"sample",                # ..._logsample.pdf, sample_plan.pdf
    r"checklist",             # writing_a_business_plan_checklist.pdf
    r"template",              # resource_trainingplantemplate.pdf
    r"\bresources?\b",        # business_planning_resources.pdf
    r"translated",            # ..._punjabi-translated.pdf
    r"punjabi|french|chinese|-fr\b|_fr\b",   # translated copies
    r"example",               # ...withexample.pdf
    r"guide_to|_guide\b|reference[-_]?guide",  # how-to guides (not program guidelines)
    r"worksheet|workbook",
    r"tool\b|assessment_tool",  # technology_investment_assessment_tool...
    r"tipsheet|tip_sheet|fact[-_]?sheet|factsheet",
    r"case[-_]?study|familyfarm|succession",   # narrative/case-study docs
    r"presentation|slides|webinar",
    r"map\b|poster|infographic",
]
RESOURCE_URL_RE = re.compile("|".join(RESOURCE_URL_PATTERNS), re.IGNORECASE)

# A genuine guidelines doc often says so explicitly in the filename. If a
# doc matches BOTH a resource pattern and this, prefer guidelines (e.g.
# "program_guidelines_with_examples.pdf" is still guidelines).
STRONG_GUIDELINES_RE = re.compile(r"guideline|program[-_]?guide\b", re.IGNORECASE)


def _classify_pdf_role(url_lower: str) -> str:
    """For a PDF with no explicit form/faq/news keyword: decide guidelines
    vs resource. Genuine guidelines win ties; otherwise tool/template/
    sample/translation patterns demote it to 'resource'. A plain PDF with
    no resource signal stays 'guidelines' (the sensible default for an
    undifferentiated program PDF)."""
    if STRONG_GUIDELINES_RE.search(url_lower):
        return "guidelines"
    if RESOURCE_URL_RE.search(url_lower):
        return "resource" if "resource" in ALLOWED_DOCUMENT_TYPES else "unknown"
    return "guidelines"


def classify_document(
    raw_doc: RawDocument,
    is_primary_candidate: bool,
    type_keywords: dict[str, list[str]] | None = None,
) -> str:
    """
    `is_primary_candidate` indicates this document IS the URL the finder
    originally scored as a program candidate (as opposed to a secondary
    document discovered by scanning that page, e.g. a linked PDF).
    """
    keywords = type_keywords or DEFAULT_TYPE_KEYWORDS
    url_lower = raw_doc.url.lower()

    # Explicit keyword matches first (application_form / faq / news_release /
    # guidelines-by-name). NOTE: we intentionally do NOT let the bare
    # "guidelines" keyword swallow resource docs -- STRONG_GUIDELINES_RE in
    # _classify_pdf_role handles the genuine-guidelines case. So here we
    # skip the "guidelines" keyword group and let the PDF-role logic decide,
    # to avoid a filename like "business_planning_resources" (no guideline
    # word) never reaching the resource check. Non-guidelines keyword groups
    # still win outright.
    for doc_type, kw_list in keywords.items():
        if doc_type not in ALLOWED_DOCUMENT_TYPES:
            continue
        if doc_type == "guidelines":
            continue  # handled by _classify_pdf_role below
        if any(kw in url_lower for kw in kw_list):
            return doc_type

    # A form keyword can appear in tool filenames ("...checklist_form.pdf");
    # the loop above already returned application_form for those, which is
    # fine -- forms are low priority anyway.

    if raw_doc.is_pdf:
        return _classify_pdf_role(url_lower)

    if is_primary_candidate:
        return "landing_page"

    return "unknown"
