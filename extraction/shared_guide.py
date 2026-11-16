"""
shared_guide.py

Reads ONE program's part out of a guide that covers SEVERAL programs.

Newfoundland's Sustainable CAP Program Guide is one 77-page PDF for six
programs. Each program's own page is only an application form, so without
this every one of the six gets either a form (blanks and checkboxes) or the
whole guide (all six programs' text at once). The guide is laid out the way
multi-program guides usually are:

  * each program has its own section, and the program's name runs as a
    header across the top of each of that section's pages;
  * an overview table lists every program with its eligible recipients;
  * a funding-levels section applies to all of the programs.

fields_for_program() finds the section whose running header matches the
program, and builds the record from: the section (description, eligible
activities and expenses), the program's overview-table row (eligibility),
and the shared funding-levels section (funding). It returns None when the
PDF is not a multi-program guide or the program is not in it, so callers
fall back to normal extraction. Deterministic; no network access.
"""

from __future__ import annotations

import io
import re

import pdfplumber

from extraction.section_extractor import (
    _trim_to_sentence,
    extract_pdf_intro,
    extract_pdf_sections,
    match_section_with_children,
)

# Lines at the top of every page that are not a running header.
PAGE_MARKING_RE = re.compile(r"^(unclassified|non classifi|protected [ab]\b|classification)", re.IGNORECASE)
# A running header names a program; it must look like one.
PROGRAM_HEADER_RE = re.compile(r"\b(program|programme|initiative|fund)\b", re.IGNORECASE)
# A guide counts as multi-program when at least this many sections exist.
MIN_SECTIONS = 2
# The shared funding section, by heading.
FUNDING_LEVELS_HEADING_RE = re.compile(r"^(cost[- ]shared )?funding levels?$|^funding (levels|limits)$", re.IGNORECASE)
# Page footers ("Sustainable Canadian Agricultural Partnership 25").
FOOTER_RE = re.compile(r"^(\d{1,3}\s+)?[A-Z][\w ,'&-]{5,80}?\s+\d{1,3}$|^\d{1,3}\s+[A-Z][\w ,'&-]{5,80}$")
EXPENSE_KEYWORDS = ["eligible expenses", "eligible costs", "eligible activities", "eligible projects"]
EXPENSE_EXCLUDE = ["ineligible"]


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _page_header(text: str) -> str:
    """First line of a page that is not a security marking."""
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or PAGE_MARKING_RE.match(line):
            continue
        return line
    return ""


def _program_sections(pages: list[str]) -> dict[str, list[int]]:
    """Map running-header program names to the pages they head. A header
    must repeat on at least two pages to count (a one-off first line is
    just a page title)."""
    sections: dict[str, list[int]] = {}
    for index, text in enumerate(pages):
        header = _page_header(text)
        if header and PROGRAM_HEADER_RE.search(header) and len(header.split()) <= 12:
            sections.setdefault(header, []).append(index)
    return {name: idx for name, idx in sections.items() if len(idx) >= 2}


def _match_section(hint: str, sections: dict[str, list[int]]) -> str | None:
    """The section whose header is the program the hint names. Exact match
    first ("Agriculture Research" vs "Agriculture Research Program"), then
    the hint contained in the header."""
    hint_n = _normalize(hint)
    if not hint_n:
        return None
    for name in sections:
        name_n = _normalize(name)
        if name_n == hint_n or name_n == f"{hint_n} program" or name_n == f"{hint_n} programme":
            return name
    matches = [name for name in sections if hint_n in _normalize(name)]
    if len(matches) == 1:
        return matches[0]
    return None


def _strip_page_lines(text: str, header: str) -> str:
    out = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped or PAGE_MARKING_RE.match(stripped) or stripped == header or FOOTER_RE.match(stripped):
            continue
        out.append(line)
    return "\n".join(out)


def _overview_eligibility(pdf, program_header: str) -> str:
    """Eligible recipients from an overview table row whose first non-empty
    cell names the program."""
    target = _normalize(program_header)
    for page in pdf.pages:
        for table in page.extract_tables() or []:
            for row in table:
                cells = [" ".join((c or "").split()) for c in row]
                filled = [c for c in cells if c]
                if len(filled) < 2:
                    continue
                first = _normalize(filled[0])
                # A cell can hold two stacked program names ("... Climate
                # Change Program Resilient Agricultural Landscape ..."), so
                # the program only has to come first.
                if first == target or first.startswith(target + " "):
                    return filled[-1]
    return ""


def _funding_levels(pages: list[str]) -> str:
    """The shared funding-levels section: from its heading to the end of
    that page (minus footers)."""
    for text in pages:
        lines = (text or "").splitlines()
        for i, line in enumerate(lines):
            if FUNDING_LEVELS_HEADING_RE.match(line.strip()):
                body = [l for l in lines[i + 1:] if l.strip() and not FOOTER_RE.match(l.strip())]
                return "\n".join(body).strip()
    return ""


# Multi-program guides open each program with its objective sentence
# ("The objective of the Agriculture Research Program is to ..."). It can
# start mid-line, and a section can also state a sub-initiative's objective,
# so the sentence naming the program itself is preferred.
OBJECTIVE_RE = re.compile(r"\bthe (objective|purpose|goal|aim)s? of\b", re.IGNORECASE)
DESCRIPTION_MAX_CHARS = 500


def _objective_description(section_text: str, program_header: str) -> str:
    lines = [l.strip() for l in section_text.splitlines() if l.strip()]
    key = _normalize(program_header).replace(" program", "").replace(" programme", "")
    found: list[str] = []
    for i, line in enumerate(lines):
        match = OBJECTIVE_RE.search(line)
        if not match:
            continue
        para = [line[match.start():]]
        for nxt in lines[i + 1:]:
            # The paragraph ends at a list item or a numbered heading.
            if re.match(r"^([\u2022\uf0b7•\-]|\d+(\.\d+)*\s)", nxt):
                break
            para.append(nxt)
        text = _trim_to_sentence(" ".join(para), DESCRIPTION_MAX_CHARS)
        if key and key in _normalize(text[:200]):
            return text
        found.append(text)
    if found:
        return found[0]
    return ""


def fields_for_program(pdf_bytes: bytes, program_hint: str) -> dict | None:
    """Fields for one program from a multi-program guide, or None."""
    if not pdf_bytes or not program_hint:
        return None
    try:
        pdf = pdfplumber.open(io.BytesIO(pdf_bytes))
    except Exception:
        return None
    with pdf:
        pages = [page.extract_text() or "" for page in pdf.pages]
        sections = _program_sections(pages)
        if len(sections) < MIN_SECTIONS:
            return None
        header = _match_section(program_hint, sections)
        if header is None:
            return None

        section_text = "\n".join(_strip_page_lines(pages[i], header) for i in sections[header])
        parsed = extract_pdf_sections(section_text)
        expenses = match_section_with_children(parsed, EXPENSE_KEYWORDS, exclude=EXPENSE_EXCLUDE)
        return {
            "program_name": header,
            "description": _objective_description(section_text, header) or extract_pdf_intro(section_text),
            "year": "",
            "eligibility_requirements": _overview_eligibility(pdf, header),
            "financial_assistance": _funding_levels(pages),
            "eligible_expenses": expenses,
            "_source": "pdf",
            "_shared_guide_section": header,
        }
