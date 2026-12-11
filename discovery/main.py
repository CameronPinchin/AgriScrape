"""
main.py

Controller for the Manifest Discovery System.

Pipeline (per the 9-step design):
    1. Load configuration                       -- config_loader.py
    2. Visit each configured entry point        -- crawler.py
    3. Extract hyperlinks                       -- finder.py
    4. Score links against discovery keywords   -- finder.py
    5. Produce candidate ProgramSource objects  -- this module
    6. Retrieve candidate documents             -- crawler.py
    7. Classify discovered documents            -- document_classifier.py
    8. Validate resulting entries               -- validator.py
    9. Export a unified manifest                -- exporter.py

Usage:
    python main.py --config-dir config/provinces --out output/manifest.json
"""

from __future__ import annotations

import argparse
import time

from common import crawler
from discovery import finder
from discovery import document_classifier
from discovery.config_loader import ProvinceConfig, load_all_province_configs
from common.crawler import RawDocument
from common.discovery_filters import looks_like_blocked_page, looks_like_dead_page
from discovery.exporter import export_manifest
from discovery.logging_config import setup_logging
from common.models import (
    DiscoveredDocument,
    ProgramSource,
    canonicalize_url,
    content_hash,
    generate_document_id,
    generate_program_id,
    utcnow_iso,
)
from discovery.validator import validate_programs

DELAY_BETWEEN_REQUESTS_SECONDS = 0.5
# Deliberately low threshold -- over-discover here, let a human or a later
# stage filter, rather than silently missing a real program.
MIN_CANDIDATE_SCORE = 0.05


def fetch_and_classify(
    url: str, is_primary: bool, province_config: ProvinceConfig, logger
) -> tuple[DiscoveredDocument, RawDocument]:
    """Fetch + classify a single document. Returns both the structured
    DiscoveredDocument and the raw fetch result (the caller may need the
    raw HTML to go looking for secondary related documents)."""
    raw = crawler.fetch(url)
    canonical = canonicalize_url(url)
    doc_type = "unknown"
    doc_content_hash = None

    if raw.ok:
        doc_type = document_classifier.classify_document(
            raw, is_primary_candidate=is_primary, type_keywords=province_config.document_type_keywords
        )
        if raw.content_bytes:
            doc_content_hash = content_hash(raw.content_bytes)
    else:
        logger.warning(f"  fetch failed for {url}: {raw.error}")

    doc = DiscoveredDocument(
        document_id="",  # filled in by caller once program_id is known
        url=url,
        canonical_url=canonical,
        document_type=doc_type,
        content_type="pdf" if raw.is_pdf else ("html" if raw.text else "unknown"),
        http_status=raw.http_status,
        content_hash=doc_content_hash,
        crawl_timestamp=raw.fetched_at,
        fetch_error=raw.error,
    )
    return doc, raw


def discover_province(province_config: ProvinceConfig, logger) -> list[ProgramSource]:
    logger.info(f"=== Discovering: {province_config.province_name} ({province_config.province_code}) ===")

    # canonical_url -> best-scoring CandidateLink seen so far (a page can
    # be discovered from more than one entry point)
    all_candidates: dict[str, finder.CandidateLink] = {}

    # Steps 2-4: visit entry points, extract + score links
    for entry_url in province_config.entry_points:
        logger.info(f"[entry] {entry_url}")
        entry_doc = crawler.fetch(entry_url)
        if not entry_doc.ok:
            logger.warning(f"  ! could not fetch entry point: {entry_doc.error}")
            continue
        if looks_like_blocked_page(full_text=(entry_doc.text or "")):
            logger.warning(f"  ! entry point is a bot-protection page; no links taken from it: {entry_url}")
            continue

        candidates = finder.find_candidate_links(
            entry_doc, province_config.discovery_keywords,
            section_filters=province_config.section_filters,
            allowed_domains=province_config.allowed_domains,
        )
        logger.info(f"  found {len(candidates)} scored candidate links")

        for candidate in candidates:
            if candidate.score < MIN_CANDIDATE_SCORE:
                continue
            canonical = canonicalize_url(candidate.url)
            existing = all_candidates.get(canonical)
            if existing is None or candidate.score > existing.score:
                all_candidates[canonical] = candidate

        time.sleep(DELAY_BETWEEN_REQUESTS_SECONDS)

    logger.info(f"Total unique candidate programs: {len(all_candidates)}")

    # Steps 5-7: build a ProgramSource per candidate; retrieve + classify its documents
    programs: list[ProgramSource] = []
    for canonical_url, candidate in all_candidates.items():
        program_id = generate_program_id(province_config.province_code, canonical_url)
        logger.info(f"[program] {program_id} <- {candidate.url}")

        primary_doc, primary_raw = fetch_and_classify(candidate.url, True, province_config, logger)

        # Dead-page gate: don't let a 404/error page become a program. This
        # catches both a bad HTTP status and a "soft 404" (HTTP 200 whose
        # body is a 'Page not found' error page, common on gov sites).
        if primary_doc.http_status is not None and primary_doc.http_status >= 400:
            logger.info(f"  skip: {candidate.url} returned HTTP {primary_doc.http_status}")
            continue
        if primary_raw.ok and looks_like_blocked_page(full_text=(primary_raw.text or "")):
            logger.warning(f"  skip: {candidate.url} returned a bot-protection page (site blocks automated access)")
            continue
        if primary_raw.ok and looks_like_dead_page(full_text=(primary_raw.text or "")):
            logger.info(f"  skip: {candidate.url} looks like a 404/error page (soft 404)")
            continue

        # Business-rule filter, not a structural one -- FAQ pages, news
        # releases, etc. are valid classifications (document_classifier can
        # detect them) but a province can declare them out of scope for the
        # manifest entirely via excluded_document_types in its config.
        if primary_doc.document_type in province_config.excluded_document_types:
            logger.info(f"  skip: {candidate.url} classified as excluded type '{primary_doc.document_type}'")
            continue

        primary_doc.document_id = generate_document_id(program_id, primary_doc.canonical_url)
        documents = [primary_doc]

        # If the primary document is HTML, look for secondary related
        # documents (guidelines PDFs, application forms) linked from it,
        # rather than treating each as its own separate "program".
        if primary_doc.content_type == "html":
            related_urls = finder.find_related_document_urls(
                primary_raw, allowed_domains=province_config.allowed_domains
            )
            for related_url in related_urls:
                related_canonical = canonicalize_url(related_url)
                if related_canonical == primary_doc.canonical_url:
                    continue
                related_doc, _ = fetch_and_classify(related_url, False, province_config, logger)
                if related_doc.document_type in province_config.excluded_document_types:
                    logger.info(f"  skip related doc: {related_url} classified as excluded type '{related_doc.document_type}'")
                    continue
                related_doc.document_id = generate_document_id(program_id, related_doc.canonical_url)
                documents.append(related_doc)
                time.sleep(DELAY_BETWEEN_REQUESTS_SECONDS)

        # Documents the finder attached to the candidate itself (e.g. the
        # shared guide for a program whose own link is only a form). Fetched
        # whatever the primary document's type.
        known = {d.canonical_url for d in documents}
        for related_url in getattr(candidate, "related_urls", []) or []:
            related_canonical = canonicalize_url(related_url)
            if related_canonical in known:
                continue
            related_doc, _ = fetch_and_classify(related_url, False, province_config, logger)
            if related_doc.document_type in province_config.excluded_document_types:
                continue
            related_doc.document_id = generate_document_id(program_id, related_doc.canonical_url)
            documents.append(related_doc)
            known.add(related_canonical)
            time.sleep(DELAY_BETWEEN_REQUESTS_SECONDS)

        program = ProgramSource(
            program_id=program_id,
            province=province_config.province_code,
            program_name_hint=candidate.link_text or candidate.url,
            canonical_url=canonical_url,
            authority=province_config.authority,
            documents=documents,
            discovery_keywords_matched=candidate.matched_keywords,
            discovery_score=candidate.score,
            crawl_timestamp=utcnow_iso(),
        )
        programs.append(program)
        time.sleep(DELAY_BETWEEN_REQUESTS_SECONDS)

    return programs


def run(
    config_dir: str = "config/provinces",
    out: str = "output/manifest.json",
    log_file: str = "output/discovery.log",
    provinces: list[str] | None = None,
) -> dict:
    """Programmatic entrypoint for the discovery phase.

    Called directly by run.py (the pipeline controller) with explicit
    params, and by main() below when run standalone from the CLI. Contains
    the full discovery logic; main() is just an argparse wrapper around it.

    `provinces`: optional list of province codes (e.g. ["BC"]) to restrict
    the run to a subset; None runs every configured province.

    Returns a small summary dict so the controller can log/inspect the
    result without re-reading the manifest file.
    """
    logger = setup_logging(log_file)
    configs = load_all_province_configs(config_dir)

    if provinces:
        wanted = {p.upper() for p in provinces}
        configs = [c for c in configs if c.province_code.upper() in wanted]

    logger.info(f"Loaded {len(configs)} province configuration(s): {[c.province_code for c in configs]}")

    all_programs: list[ProgramSource] = []
    for province_config in configs:
        all_programs.extend(discover_province(province_config, logger))

    logger.info(f"Discovered {len(all_programs)} total candidate programs across all provinces")

    valid_programs, issues = validate_programs(all_programs)
    logger.info(f"{len(valid_programs)} programs passed validation; {len(issues)} issue(s) logged")
    for issue in issues:
        logger.warning(f"  [{issue['program_id']}] {'; '.join(issue['problems'])} (dropped={issue['dropped']})")

    manifest = export_manifest(valid_programs, out)
    logger.info(f"Exported manifest with {manifest['program_count']} programs to {out}")

    return {
        "manifest_path": out,
        "program_count": manifest["program_count"],
        "candidates_discovered": len(all_programs),
        "validation_issues": len(issues),
        "provinces": [c.province_code for c in configs],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Discover provincial agriculture program sources.")
    parser.add_argument("--config-dir", default="config/provinces")
    parser.add_argument("--out", default="output/manifest.json")
    parser.add_argument("--log-file", default="output/discovery.log")
    parser.add_argument("--provinces", nargs="*", default=None,
                        help="Restrict to these province codes (e.g. --provinces BC). Default: all.")
    args = parser.parse_args()

    run(
        config_dir=args.config_dir,
        out=args.out,
        log_file=args.log_file,
        provinces=args.provinces,
    )


if __name__ == "__main__":
    main()