"""
validator.py

Responsible for ONE thing: ensure only internally-consistent, de-duplicated
ProgramSource entries make it into the exported manifest.

Only drops entries with problems severe enough to make them useless
downstream (no name hint, no documents at all). Everything else is logged
but kept -- a duplicate document URL, for instance, doesn't invalidate the
whole program.
"""

from __future__ import annotations

import re

from common.models import ALLOWED_DOCUMENT_TYPES, ProgramSource

SEVERE_PROBLEMS = {"missing program_name_hint", "no authoritative documents"}

# --- Fix 2: junk-URL document patterns (lifted from analyze_manifest.py) ---
# Documents whose URL matches one of these are supporting/non-program pages
# (terms, privacy, reference guides, sample templates, sitemaps, etc.) and
# are pruned before export.
JUNK_URL_PATTERNS = [
    r"terms[-_/]?and[-_/]?conditions", r"/terms\b", r"privacy", r"disclaimer",
    r"sitemap", r"/login", r"/search", r"/contact\b", r"copyright",
    r"reference[-_/]?guide", r"/sample", r"appendix", r"/faq\b",
    r"accessibility", r"/help\b", r"/feedback",
]
JUNK_URL_RE = re.compile("|".join(JUNK_URL_PATTERNS), re.IGNORECASE)


def _is_dead(doc) -> bool:
    """A document that failed to fetch: 4xx/5xx status or a recorded error."""
    status = getattr(doc, "http_status", None)
    if status is not None and status >= 400:
        return True
    return bool(getattr(doc, "fetch_error", None))


def _looks_like_truncated_pdf_url(doc) -> bool:
    url = (getattr(doc, "url", "") or "").lower()
    if not url.endswith(".pdf"):
        return False
    # e.g. https://novascotia.ca/programs/x-guidelines.pdf
    #  or  https://novascotia.ca/programs/docs/x-guidelines.pdf
    # (no program-slug directory between /programs/ and the file)
    return bool(re.search(r"/programs/(docs/)?[^/]+\.pdf$", url))


def prune_documents(program) -> list[dict]:
    actions: list[dict] = []
    docs = list(program.documents)

    # Partition
    junk = [d for d in docs if JUNK_URL_RE.search(getattr(d, "url", "") or "")]
    non_junk = [d for d in docs if d not in junk]
    live = [d for d in non_junk if not _is_dead(d)]
    dead = [d for d in non_junk if _is_dead(d)]

    kept = list(live)

    for d in junk:
        actions.append({"action": "pruned_junk_url", "url": getattr(d, "url", "")})

    for d in dead:
        if _looks_like_truncated_pdf_url(d):
            kept.append(d)
            actions.append({
                "action": "kept_flagged_truncated_pdf_url",
                "url": getattr(d, "url", ""),
                "note": "likely URL-resolution bug (missing program dir); real PDF exists deeper. Fix discovery URL join, do not drop.",
            })
        elif live:
            actions.append({"action": "pruned_dead", "url": getattr(d, "url", ""),
                            "http_status": getattr(d, "http_status", None)})
        else:
            # Dead doc is the ONLY source -- keep + flag rather than vanish.
            kept.append(d)
            actions.append({"action": "kept_flagged_dead_only_source", "url": getattr(d, "url", ""),
                            "http_status": getattr(d, "http_status", None),
                            "note": "program's only document is dead; kept so the problem is visible"})

    program.documents = kept
    return actions


def validate_programs(programs: list[ProgramSource]) -> tuple[list[ProgramSource], list[dict]]:
    issues: list[dict] = []
    valid: list[ProgramSource] = []

    seen_program_ids: dict[str, ProgramSource] = {}
    seen_document_urls: set[str] = set()

    for program in programs:
        problems: list[str] = []

        # Fixes 1 & 2: prune dead/junk documents BEFORE the rest of
        # validation, so downstream checks (and the "no documents" severe
        # problem) see the cleaned document set.
        prune_actions = prune_documents(program)
        if prune_actions:
            issues.append({
                "program_id": program.program_id,
                "canonical_url": program.canonical_url,
                "problems": [f"{a['action']}: {a.get('url','')}" for a in prune_actions],
                "dropped": False,
                "pruning": prune_actions,
            })

        if not program.program_name_hint or not program.program_name_hint.strip():
            problems.append("missing program_name_hint")

        if not program.documents:
            problems.append("no authoritative documents")

        if not program.authority or not program.authority.strip():
            problems.append("missing authority")

        if program.program_id in seen_program_ids:
            other = seen_program_ids[program.program_id]
            problems.append(f"duplicate program_id (collides with {other.canonical_url})")

        for doc in program.documents:
            if doc.document_type not in ALLOWED_DOCUMENT_TYPES:
                problems.append(f"invalid document_type '{doc.document_type}' on {doc.url}")
            if doc.canonical_url in seen_document_urls:
                problems.append(f"duplicate document URL across programs: {doc.canonical_url}")
            seen_document_urls.add(doc.canonical_url)

        dropped = any(p in SEVERE_PROBLEMS for p in problems)

        if problems:
            issues.append({
                "program_id": program.program_id,
                "canonical_url": program.canonical_url,
                "problems": problems,
                "dropped": dropped,
            })
            if dropped:
                continue

        seen_program_ids[program.program_id] = program
        program.status = "validated"
        valid.append(program)

    return valid, issues