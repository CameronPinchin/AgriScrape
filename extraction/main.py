"""
main.py

Usage:
    python main.py --manifest manifest.json --out-csv output/programs.csv
"""

from __future__ import annotations

import argparse
import re
import time
from pathlib import Path

from extraction.fetcher import fetch_document as _fetch_raw
from extraction.field_extractor import (
    extract_fields_from_document,
    fields_from_listing_card,
    merge_field_results,
    name_for_generic_page,
    quality_flags,
)
from extraction.shared_guide import fields_for_program
from common.idgen import canonicalize_url, generate_program_id
from extraction.manifest_reader import get_programs, load_manifest
from extraction.output_writer import write_csv, write_json, write_run_log, write_xlsx
from extraction.pdf_parser import extract_pdf_text
from extraction.subprogram_splitter import (
    PARTNER_POINTER_RE,
    find_index_child_links,
    find_partner_link,
    find_schedule_links,
    find_subpage_links,
    is_index_page,
)
from extraction.validator import validate_record

DELAY_BETWEEN_PROGRAMS_SECONDS = 0.5
DELAY_BETWEEN_CHILD_FETCHES_SECONDS = 0.5
MAX_CHILDREN_PER_PAGE = 25 


# Document-type priority for choosing the PRIMARY document to extract from.
# The Limestone bug was an application form (full of contact/form
# boilerplate) being extracted instead of the guidelines PDF that actually
# describes the program. Lower number = higher priority.
DOC_TYPE_PRIORITY = {
    "guidelines": 0,
    "landing_page": 1,
    "program_page": 1,
    "unknown": 2,
    "resource": 3,           # applicant tools/templates/samples -- rarely the program itself
    "application_form": 4,   # deprioritized -- forms are the LEAST useful for field extraction
    "faq": 5,
    "news_release": 6,
}

# Hard cap on how many documents are fetched+extracted per program, applied
# AFTER order_documents ranks them. Bounds worst-case cost (a program with
# 17 attached PDFs no longer means 17 fetches) and, because ranking is now
# trustworthy (resource docs sink below landing_page/guidelines), the top N
# are the extraction-worthy ones. Tune here.
MAX_DOCUMENTS_PER_PROGRAM = 3

# Overview pages whose details live on sub-pages beneath them (see
# find_subpage_links). At most this many sub-pages are read per program.
MAX_SUBPAGES_PER_PROGRAM = 6
SUBPAGE_DETAIL_FIELDS = ("eligibility_requirements", "financial_assistance", "eligible_expenses")


def order_documents(documents_meta: list[dict]) -> list[dict]:
    """Return the program's documents sorted so the most extraction-worthy
    (guidelines / landing page) come first and tools/forms come last. Stable
    within a priority tier, so manifest order is otherwise preserved. This
    makes documents[0] -- the page-shape probe AND the primary extraction
    source -- reliably a real program document rather than a form or an
    attached tool/sample."""
    def key(doc: dict) -> int:
        return DOC_TYPE_PRIORITY.get((doc.get("document_type") or "unknown").lower(), 2)
    return sorted(documents_meta, key=key)


def _is_program_page(doc: dict, program_url: str) -> bool:
    """The program's own web page: its URL is the program's canonical URL."""
    if not program_url:
        return False
    doc_url = (doc.get("canonical_url") or doc.get("url") or "").rstrip("/")
    return doc_url == program_url.rstrip("/")


def order_and_cap_documents(documents_meta: list[dict], program_url: str = "") -> tuple[list[dict], int]:
    """Order documents, then keep only the top MAX_DOCUMENTS_PER_PROGRAM.
    Returns (kept, dropped_count) so the caller can log how many were
    skipped by the cap.

    The program's own web page is always kept: its heading and opening
    paragraph are the best source for the program name and description.
    Without this, a program with three attached PDFs that outrank the page
    (Alberta: funding list, terms and conditions, guidelines) never fetches
    its page at all. It takes the last kept slot, so documents[0] -- the
    primary document -- is unchanged."""
    ordered = order_documents(documents_meta)
    kept = ordered[:MAX_DOCUMENTS_PER_PROGRAM]
    if program_url and kept and not any(_is_program_page(d, program_url) for d in kept):
        page = None
        for doc in ordered[MAX_DOCUMENTS_PER_PROGRAM:]:
            if _is_program_page(doc, program_url):
                page = doc
                break
        if page is not None:
            if len(kept) < MAX_DOCUMENTS_PER_PROGRAM:
                kept.append(page)
            else:
                kept[-1] = page
    return kept, len(ordered) - len(kept)


# --- Server-side includes loaded by script --------------------------------
# NB "services_renderer" pages ship an empty placeholder and load their real
# content from a fragment URL with jQuery:
#   <div id="dynamic_include_filter_div_48907"></div>
#   jQuery.get("\/content\/gnb\/...\/serviceinfo.201573....ttl.html", ...)
# A plain fetch never runs that script, so the page looks empty. The
# fragment is ordinary HTML on the same host: fetch it and put it where the
# placeholder is.
DYNAMIC_INCLUDE_RE = re.compile(
    r'<div id="(dynamic_include_filter_div_\d+)"\s*>\s*</div>\s*<script[^>]*>\s*'
    r'jQuery\.get\(\s*"([^"]+?\.html)"',
    re.IGNORECASE,
)
MAX_DYNAMIC_INCLUDES = 3
INCLUDE_PLACEHOLDER_RE = re.compile(r'<div id="(dynamic_include_filter_div_\d+)"\s*>\s*</div>', re.IGNORECASE)
# .../services/services_renderer.201573.Name.html
#   -> .../services/services_renderer/_jcr_content/mainContent_par/serviceinfo.201573.Name.ttl.html
SERVICES_PAGE_RE = re.compile(r"^(?P<base>.*/services_renderer)\.(?P<selectors>[^/]+?)\.html$", re.IGNORECASE)


def _services_fragment_url(page_url: str) -> str:
    match = SERVICES_PAGE_RE.match(page_url.split("?")[0].split("#")[0])
    if not match:
        return ""
    return f"{match.group('base')}/_jcr_content/mainContent_par/serviceinfo.{match.group('selectors')}.ttl.html"


def _expand_dynamic_includes(fetched):
    from urllib.parse import urljoin

    text = fetched.text or ""
    includes = []
    for div_id, path in DYNAMIC_INCLUDE_RE.findall(text)[:MAX_DYNAMIC_INCLUDES]:
        includes.append((div_id, urljoin(fetched.url or "", path.replace("\\/", "/"))))
    if not includes:
        # extraction.fetcher strips <script> contents, so the jQuery.get URL
        # is usually gone and only the placeholder div is left. NB's
        # fragment URL follows a fixed pattern from the page URL.
        placeholder_match = INCLUDE_PLACEHOLDER_RE.search(text)
        fragment_url = _services_fragment_url(fetched.url or "")
        if placeholder_match and fragment_url:
            includes.append((placeholder_match.group(1), fragment_url))
    if not includes:
        return fetched
    for div_id, fragment_url in includes:
        fragment = _fetch_raw(fragment_url)
        if fragment.error or not fragment.text:
            print(f"           ! include not loaded: {fragment_url}: {fragment.error}")
            continue
        placeholder = re.compile(r'<div id="' + re.escape(div_id) + r'"\s*>\s*</div>')
        text = placeholder.sub(lambda _m: fragment.text, text, count=1)
    try:
        fetched.text = text
        return fetched
    except Exception:
        import dataclasses
        return dataclasses.replace(fetched, text=text)


def fetch_document(url: str):
    """fetch_document from extraction.fetcher, with script-loaded includes
    (NB services pages) expanded into the HTML."""
    fetched = _fetch_raw(url)
    if fetched.error or fetched.content_type != "html":
        return fetched
    return _expand_dynamic_includes(fetched)


def extract_fields(fetched, pdf_text: str | None, name_hint: str = "") -> dict:
    """Extract one fetched document. A PDF is first tried as a guide that
    covers several programs: if it has a section for this program, only that
    section (plus the guide's shared eligibility table and funding levels)
    is used. Otherwise, normal extraction."""
    if fetched.content_type == "pdf" and fetched.pdf_bytes and name_hint:
        guide_fields = fields_for_program(fetched.pdf_bytes, name_hint)
        if guide_fields is not None:
            return guide_fields
    return extract_fields_from_document(fetched, pdf_text=pdf_text)


def extract_one_document(url: str, name_hint: str = "") -> tuple[dict | None, str | None, str]:
    """Fetch + extract a single URL. Returns (fields_or_None, error,
    content_type)."""
    fetched = fetch_document(url)
    if fetched.error:
        return None, fetched.error, fetched.content_type

    pdf_text = None
    if fetched.content_type == "pdf" and fetched.pdf_bytes:
        pdf_text = extract_pdf_text(fetched.pdf_bytes)
        if not pdf_text:
            return None, "no extractable text in PDF (likely scanned/image-based)", "pdf"

    return extract_fields(fetched, pdf_text, name_hint), None, fetched.content_type


def build_record(province: str, program_id: str, source_url: str, merged: dict, parent_id: str | None = None) -> tuple[dict, float, list[str]]:
    merged = dict(merged)
    merged["program_name"] = name_for_generic_page(merged.get("program_name", ""), merged.get("description", ""), source_url)
    cleaned, confidence, issues = validate_record(merged)

    # QA layer: quality_flags inspects the *content* of each field for
    # garbage the confidence score can't see (form boilerplate, bare-number
    # financial values, section-header-without-list, generic names). A
    # field can be FILLED but WRONG -- these flags let the downstream
    # classifier distrust specific fields. When flags fire, halve the
    # confidence so a record that looked like 1.0 but is actually garbage
    # (e.g. an application form scraped instead of guidelines) sorts to the
    # bottom for review instead of being silently trusted.
    flags = quality_flags(cleaned)
    if flags:
        confidence = round(confidence * 0.5, 2)

    record = {
        "province": province,
        "program_id": program_id,
        "source_url": source_url,
        "program_name": cleaned["program_name"],
        "description": cleaned["description"],
        "year": cleaned["year"],
        "eligibility_requirements": cleaned["eligibility_requirements"],
        "financial_assistance": cleaned["financial_assistance"],
        "eligible_expenses": cleaned["eligible_expenses"],
        "extraction_confidence": confidence,
        "quality_flags": flags,
    }
    if parent_id:
        record["parent_program_id"] = parent_id
    return record, confidence, issues


# Must contain triage's LISTING_CARD_MARKER ("from its listing card only").
LISTING_CARD_FLAG = "description: from its listing card only (program page repeats the listing); verify details"


DETAIL_FIELDS = ("eligibility_requirements", "financial_assistance", "eligible_expenses")


def _empty_detail_count(fields: dict) -> int:
    return sum(1 for f in DETAIL_FIELDS if not str(fields.get(f) or "").strip())


def _norm(text: str) -> str:
    return " ".join(str(text or "").split()).lower()


def _echoes_listing(fields: dict, all_fields: list[dict], blurbs: list[str]) -> bool:
    """True when a child page gave back the listing instead of its own
    program: its description is the same as a sibling's, or it holds the
    card text of two or more listed programs."""
    desc = _norm(fields.get("description"))
    if not desc:
        return False
    same = sum(1 for other in all_fields if other is not None and _norm(other.get("description")) == desc)
    if same >= 2:
        return True
    hits = sum(1 for b in blurbs if b and _norm(b)[:120] in desc)
    return hits >= 2


def process_children(
    children: list[dict], province: str, parent_id: str, kind: str
) -> tuple[list[dict], list[dict]]:
    """Fetch + extract each child link as its own program record (one hop,
    no further expansion). For index pages, a child page that only repeats
    the listing is rebuilt from its own card on the listing."""
    records: list[dict] = []
    log_entries: list[dict] = []
    used = children[:MAX_CHILDREN_PER_PAGE]

    extracted: list[dict | None] = []
    for child in used:
        child_url = child["url"]
        child_id = generate_program_id(province, child_url)
        print(f"  [{kind}] {child_id} <- {child_url}")
        fields, error, _ = extract_one_document(child_url)
        if fields is None:
            print(f"           ! child fetch/extract failed: {error}")
            log_entries.append({"id": child_id, "parent": parent_id, "stage": "child_fetch", "status": "failed", "error": error})
        extracted.append(fields)
        time.sleep(DELAY_BETWEEN_CHILD_FETCHES_SECONDS)

    blurbs = [child.get("blurb", "") for child in used]
    for child, fields in zip(used, extracted):
        if fields is None:
            continue
        child_url = child["url"]
        child_id = generate_program_id(province, child_url)
        from_card = False
        if kind == "index" and child.get("blurb") and _echoes_listing(fields, extracted, blurbs):
            fields = fields_from_listing_card(child.get("title", ""), child["blurb"])
            from_card = True
            print("           child page repeats the listing -- using its listing card text")

        merged = merge_field_results([fields], child.get("title", ""))
        record, confidence, issues = build_record(province, child_id, canonicalize_url(child_url), merged, parent_id=parent_id)
        records.append(record)
        entry = {
            "id": child_id, "parent": parent_id, "stage": "complete", "status": "ok",
            "confidence": confidence, "issues": issues, "split_from": kind,
        }
        if from_card:
            entry["from_listing_card"] = True
            record.setdefault("quality_flags", []).append(LISTING_CARD_FLAG)
        log_entries.append(entry)
        if issues:
            print(f"           issues: {'; '.join(issues)}")

    return records, log_entries


def process_overview_with_subpages(
    program: dict, own: dict, subpages: list[dict], name_hint: str
) -> tuple[list[dict], list[dict]]:
    """Build ONE record from an overview page plus the sub-pages beneath it.
    Name and description come from the overview page; each detail field is
    the sub-pages' text, each part headed by its sub-page title."""
    program_id = program["program_id"]
    used = subpages[:MAX_SUBPAGES_PER_PROGRAM]
    print(f"           overview page with {len(subpages)} sub-page(s) -- merging {len(used)} into one record")

    parts = {field: [] for field in SUBPAGE_DETAIL_FIELDS}
    child_results = []
    failed = 0
    for sub in used:
        fields, error, _ = extract_one_document(sub["url"])
        if fields is None:
            print(f"           ! sub-page failed: {sub['url']}: {error}")
            failed += 1
            continue
        child_results.append(fields)
        for field in SUBPAGE_DETAIL_FIELDS:
            text = (fields.get(field) or "").strip()
            if text:
                parts[field].append(f"{sub['title']}:\n{text}")

    combined = dict(own)
    for field in SUBPAGE_DETAIL_FIELDS:
        if parts[field]:
            combined[field] = "\n\n".join(parts[field])
    if not combined.get("year"):
        for fields in child_results:
            if fields.get("year"):
                combined["year"] = fields["year"]
                break

    merged = merge_field_results([combined], name_hint)
    record, confidence, issues = build_record(program["province"], program_id, program.get("canonical_url", ""), merged)
    log_entry = {
        "id": program_id, "stage": "complete", "status": "ok",
        "confidence": confidence, "issues": issues,
        "documents_used": 1 + len(child_results),
        "subpages_found": len(subpages), "subpages_merged": len(child_results), "subpages_failed": failed,
    }
    return [record], [log_entry]


# A " - X" or " | X" ending shared by several program names in one run is
# the website's own title (gov.nl.ca: "Limestone Program - Forestry,
# Agriculture and Lands"), not part of any program's name. Detected by
# repetition, so no province's site name has to be listed anywhere.
TITLE_SUFFIX_SPLIT = re.compile(r"\s+[|\u2013\u2014-]\s+")
MIN_SHARED_SUFFIX_RECORDS = 3


def strip_shared_title_suffix(records: list[dict], run_log: list[dict]) -> None:
    by_province: dict[str, list[dict]] = {}
    for record in records:
        by_province.setdefault(record.get("province", ""), []).append(record)
    for province, group in by_province.items():
        counts: dict[str, int] = {}
        for record in group:
            parts = TITLE_SUFFIX_SPLIT.split(record.get("program_name") or "")
            if len(parts) > 1:
                suffix = parts[-1].strip().lower()
                counts[suffix] = counts.get(suffix, 0) + 1
        shared = {suffix for suffix, n in counts.items() if n >= MIN_SHARED_SUFFIX_RECORDS}
        if not shared:
            continue
        for record in group:
            name = record.get("program_name") or ""
            parts = TITLE_SUFFIX_SPLIT.split(name)
            if len(parts) > 1 and parts[-1].strip().lower() in shared:
                cut = name[: name.rfind(parts[-1])]
                # Drop the separator left at the end of the kept part.
                record["program_name"] = re.sub(r"\s+[|\u2013\u2014-]\s*$", "", cut).strip()
        run_log.append({"stage": "postprocess", "province": province, "status": "stripped_site_title_suffix",
                        "suffixes": sorted(shared)})


def process_program(program: dict) -> tuple[list[dict], list[dict]]:
    """Returns (records, log_entries) -- plural, because umbrella/index
    pages legitimately produce many records from one manifest entry."""
    program_id = program["program_id"]
    province = program["province"]
    name_hint = program.get("program_name_hint", "")
    # Order guidelines/landing-first, then HARD CAP at MAX_DOCUMENTS_PER_PROGRAM.
    # Ordering makes documents[0] a real program document (not a form/tool);
    # the cap bounds worst-case fetch cost (a 17-PDF program no longer means
    # 17 fetches). Safe to cap because the classifier now sinks resource docs
    # below landing_page/guidelines, so the top N are the useful ones.
    all_docs = program.get("documents", [])
    documents_meta, capped_out = order_and_cap_documents(all_docs, program.get("canonical_url", ""))

    cap_note = f" (capped from {len(all_docs)}, dropped {capped_out})" if capped_out else ""
    print(f"[fetch]    {program_id} - {len(documents_meta)} document(s){cap_note}")

    # Fetch the primary document first and check its page shape before
    # doing any normal extraction.
    primary_url = documents_meta[0]["url"] if documents_meta else None
    primary_fetched = fetch_document(primary_url) if primary_url else None

    if primary_fetched and not primary_fetched.error and primary_fetched.content_type == "html" and primary_fetched.text:
        # UMBRELLA/SCHEDULE check
        schedule_links = find_schedule_links(primary_fetched.text, primary_url)
        if len(schedule_links) >= 2:
            print(f"           umbrella page detected: {len(schedule_links)} schedule sub-programs -- splitting")
            records, log_entries = process_children(schedule_links, province, program_id, kind="schedule")
            log_entries.append({
                "id": program_id, "stage": "split", "status": "umbrella_split",
                "children_found": len(schedule_links), "children_extracted": len(records),
            })
            return records, log_entries

        # INDEX/LISTING check
        if is_index_page(primary_fetched.text):
            child_links = find_index_child_links(primary_fetched.text, primary_url)
            if child_links:
                print(f"           index page detected: {len(child_links)} listed programs -- splitting")
                records, log_entries = process_children(child_links, province, program_id, kind="index")
                log_entries.append({
                    "id": program_id, "stage": "split", "status": "index_split",
                    "children_found": len(child_links), "children_extracted": len(records),
                })
                return records, log_entries
            print("           looks like an index page but no child links found -- extracting as-is (check run log)")

        # OVERVIEW-WITH-SUB-PAGES check: the page itself has no eligibility
        # or funding, but pages directly beneath it do. Merge them into this
        # one program record (they are parts of one program, not separate
        # programs), labelling each part with its sub-page title.
        # Only when the program has no PDF: a guidelines PDF is the better
        # source for details, and the normal path below will use it.
        has_pdf = any((d.get("content_type") or "").lower() == "pdf" or d.get("url", "").lower().endswith(".pdf")
                      for d in documents_meta)
        subpages = []
        if not has_pdf:
            subpages = find_subpage_links(primary_fetched.text, primary_url)
        if len(subpages) >= 2:
            own = extract_fields_from_document(primary_fetched)
            if not own.get("eligibility_requirements") and not own.get("financial_assistance"):
                return process_overview_with_subpages(program, own, subpages, name_hint)

    # NORMAL single-program path: extract from all listed documents and merge
    per_document_results = []
    documents_used = 0
    for i, doc_meta in enumerate(documents_meta):
        url = doc_meta["url"]
        if i == 0 and primary_fetched is not None:
            # Reuse the already-fetched primary document
            if primary_fetched.error:
                print(f"           ! fetch failed for {url}: {primary_fetched.error}")
                continue
            pdf_text = None
            if primary_fetched.content_type == "pdf" and primary_fetched.pdf_bytes:
                pdf_text = extract_pdf_text(primary_fetched.pdf_bytes)
                if not pdf_text:
                    print(f"           ! no extractable text in PDF: {url}")
                    continue
            per_document_results.append(extract_fields(primary_fetched, pdf_text, name_hint))
            documents_used += 1
            continue

        fields, error, _ = extract_one_document(url, name_hint)
        if fields is None:
            print(f"           ! fetch/extract failed for {url}: {error}")
            continue
        per_document_results.append(fields)
        documents_used += 1

    if not per_document_results:
        return [], [{
            "id": program_id, "stage": "fetch", "status": "failed",
            "error": "no documents could be fetched or parsed",
        }]

    merged = merge_field_results(per_document_results, name_hint)

    # POINTER PAGE: the province's page says a partner delivers the program
    # and links to the partner's page, where the details are. Followed one
    # hop, only when the result is still thin.
    partner_url = None
    if (primary_fetched is not None and not primary_fetched.error and primary_fetched.content_type == "html"
            and primary_fetched.text and _empty_detail_count(merged) >= 2):
        known = {d["url"].split("#")[0].rstrip("/") for d in documents_meta}
        link = find_partner_link(primary_fetched.text, primary_url)
        if link and link.rstrip("/") not in known:
            fields, error, _ = extract_one_document(link, name_hint)
            if fields is None:
                print(f"           ! partner page failed: {link}: {error}")
            else:
                print(f"           pointer page -- adding partner page {link}")
                partner_url = link
                own = per_document_results[0]
                if PARTNER_POINTER_RE.search(own.get("description") or ""):
                    # "Administered by the Food Centre ... visit ..." is not a
                    # description; let the partner page's intro replace it.
                    per_document_results[0] = {**own, "description": ""}
                per_document_results.append(fields)
                documents_used += 1
                merged = merge_field_results(per_document_results, name_hint)

    record, confidence, issues = build_record(province, program_id, program.get("canonical_url", ""), merged)

    log_entry = {
        "id": program_id, "stage": "complete", "status": "ok",
        "confidence": confidence, "issues": issues, "documents_used": documents_used,
    }
    if partner_url:
        log_entry["partner_page"] = partner_url
    if issues:
        print(f"           issues: {'; '.join(issues)}")

    return [record], [log_entry]


def run(
    manifest: str = "manifest.json",
    out_json: str = "output/programs.json",
    out_csv: str = "output/programs.csv",
    log: str = "output/run_log.json",
    out_xlsx: str = "output/programs.xlsx",
) -> dict:
    """Programmatic entrypoint for the extraction phase.

    Called directly by run.py (the pipeline controller) with explicit
    params, and by main() below when run standalone from the CLI. Contains
    the full extraction logic; main() is just an argparse wrapper around it.

    Returns a summary dict so the controller can log/inspect the result
    without re-reading the output files.
    """
    manifest_data = load_manifest(manifest)
    programs = get_programs(manifest_data)
    print(f"Loaded manifest with {len(programs)} program(s)")

    records: list[dict] = []
    run_log: list[dict] = []
    seen_record_ids: set[str] = set()

    for program in programs:
        program_records, log_entries = process_program(program)
        run_log.extend(log_entries)
        for record in program_records:
            # A child program can be reachable from more than one manifest
            # entry (e.g. listed on an index page AND discovered directly).
            # Deterministic IDs make this trivially detectable -- keep the
            # first extraction, log the duplicate.
            if record["program_id"] in seen_record_ids:
                run_log.append({"id": record["program_id"], "stage": "dedupe", "status": "duplicate_skipped"})
                continue
            seen_record_ids.add(record["program_id"])
            records.append(record)
        time.sleep(DELAY_BETWEEN_PROGRAMS_SECONDS)

    strip_shared_title_suffix(records, run_log)

    Path(out_json).parent.mkdir(parents=True, exist_ok=True)
    # JSON first: it is the dataset and the input to triage/classification.
    # The people-facing formats come after, so a problem writing the
    # spreadsheet can never cost the run its data.
    write_json(records, out_json)
    out_csv = write_csv(records, out_csv)
    out_xlsx = write_xlsx(records, out_xlsx)
    write_run_log(run_log, log)

    ok_count = sum(1 for e in run_log if e.get("status") == "ok")
    failed_count = sum(1 for e in run_log if e.get("status") == "failed")
    split_count = sum(1 for e in run_log if e.get("stage") == "split")
    low_confidence = sum(1 for r in records if r["extraction_confidence"] < 1.0)

    print(f"\nDone: {len(records)} records written ({ok_count} extractions ok, {failed_count} failed, "
          f"{split_count} umbrella/index page(s) split).")
    if low_confidence:
        print(f"{low_confidence} record(s) have confidence < 1.0 -- check {log} for details.")
    print(f"Output: {out_xlsx} / {out_csv} / {out_json}")

    return {
        "programs_json": out_json,
        "programs_csv": out_csv,
        "programs_xlsx": out_xlsx,
        "records_written": len(records),
        "extractions_ok": ok_count,
        "extractions_failed": failed_count,
        "pages_split": split_count,
        "low_confidence": low_confidence,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract structured program data from manifest.json (no LLM).")
    parser.add_argument("--manifest", default="manifest.json", help="Path to the discovery project's manifest.json")
    parser.add_argument("--out-xlsx", default="output/programs.xlsx")
    parser.add_argument("--out-csv", default="output/programs.csv")
    parser.add_argument("--out-json", default="output/programs.json")
    parser.add_argument("--log", default="output/run_log.json")
    args = parser.parse_args()

    run(
        manifest=args.manifest,
        out_json=args.out_json,
        out_csv=args.out_csv,
        log=args.log,
        out_xlsx=args.out_xlsx,
    )


if __name__ == "__main__":
    main()