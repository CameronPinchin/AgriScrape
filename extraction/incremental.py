"""
incremental.py

Change detection so the extraction stage only re-processes programs that
are NEW or whose source documents have CHANGED since the last run --
skipping unchanged programs (the slow majority) and reusing their previous
extracted records verbatim.

SAFETY / EDGE CASES
-------------------
- First run (no previous manifest): every program is NEW. Nothing is
  skipped, so a cold start behaves exactly like the non-incremental run.
- A document with a null content_hash (a 404 / fetch error at discovery
  time) is treated as hash "MISSING:<document_id>". If a program is
  *entirely* un-fetchable both runs, its hash-set is stable and it counts
  as UNCHANGED (there's nothing new to extract anyway). If it was fetchable
  before and is now 404 (or vice-versa), the hash-set differs -> CHANGED,
  so the record gets refreshed (and will likely be dropped/flagged).
- A previously-extracted record that can't be found in the old
  programs.json (e.g. it was filtered out last run) forces the program to
  be re-extracted even if UNCHANGED, since there's no record to reuse.
"""

from __future__ import annotations

import json
from pathlib import Path

NEW = "new"
CHANGED = "changed"
UNCHANGED = "unchanged"


def _document_hash_set(program: dict) -> frozenset:
    """A stable fingerprint of a program's documents: the set of
    (document_id, content_hash) pairs. A null hash becomes a MISSING
    sentinel keyed on document_id so a 404 doc is stable run-to-run but
    distinguishable from a fetched one."""
    pairs = []
    for doc in program.get("documents", []):
        doc_id = doc.get("document_id") or doc.get("canonical_url") or doc.get("url", "")
        h = doc.get("content_hash")
        pairs.append((doc_id, h if h else f"MISSING:{doc_id}"))
    return frozenset(pairs)


def load_previous_manifest(path: str | None) -> dict[str, dict]:
    """Return {program_id: program_dict} from a previous manifest.json, or
    an empty dict if the file is missing/unreadable (=> cold start)."""
    if not path or not Path(path).exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}
    return {p["program_id"]: p for p in manifest.get("programs", [])}


def load_previous_records(path: str | None) -> dict[str, dict]:
    """Return {program_id: extracted_record} from a previous programs.json,
    or empty if missing/unreadable. Used to REUSE records for unchanged
    programs."""
    if not path or not Path(path).exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            records = json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}
    # programs.json is a flat list of records; key by program_id. A program
    # can legitimately have multiple records (umbrella/index split children
    # share a parent), so keep a list per id.
    by_id: dict[str, list] = {}
    for rec in records:
        by_id.setdefault(rec.get("program_id"), []).append(rec)
    return by_id


def classify_programs(
    current_programs: list[dict],
    previous_manifest: dict[str, dict],
) -> dict[str, str]:
    """Return {program_id: NEW|CHANGED|UNCHANGED} for every current program."""
    statuses: dict[str, str] = {}
    for program in current_programs:
        pid = program["program_id"]
        prev = previous_manifest.get(pid)
        if prev is None:
            statuses[pid] = NEW
        elif _document_hash_set(program) != _document_hash_set(prev):
            statuses[pid] = CHANGED
        else:
            statuses[pid] = UNCHANGED
    return statuses


def plan_run(
    current_programs: list[dict],
    previous_manifest_path: str | None,
    previous_records_path: str | None,
) -> tuple[list[dict], list[dict], dict]:
    """
    Decide what to extract vs. reuse.

    Returns:
      to_extract   -- list of current program dicts needing extraction
                      (NEW or CHANGED, plus any UNCHANGED whose old record
                      is missing so can't be reused).
      reused_records -- list of extracted records carried over verbatim
                        from the previous programs.json for UNCHANGED
                        programs.
      summary      -- counts + per-id status, for logging.
    """
    prev_manifest = load_previous_manifest(previous_manifest_path)
    prev_records = load_previous_records(previous_records_path)
    statuses = classify_programs(current_programs, prev_manifest)

    to_extract: list[dict] = []
    reused_records: list[dict] = []
    forced_reextract = 0

    for program in current_programs:
        pid = program["program_id"]
        status = statuses[pid]

        if status in (NEW, CHANGED):
            to_extract.append(program)
            continue

        # UNCHANGED: reuse prior record(s) if we have them; otherwise we
        # must re-extract (nothing to carry over).
        old = prev_records.get(pid)
        if old:
            reused_records.extend(old)
        else:
            to_extract.append(program)
            forced_reextract += 1

    summary = {
        "total": len(current_programs),
        "new": sum(1 for s in statuses.values() if s == NEW),
        "changed": sum(1 for s in statuses.values() if s == CHANGED),
        "unchanged": sum(1 for s in statuses.values() if s == UNCHANGED),
        "reused_records": len(reused_records),
        "forced_reextract_missing_record": forced_reextract,
        "to_extract": len(to_extract),
        "statuses": statuses,
        "cold_start": not prev_manifest,
    }
    return to_extract, reused_records, summary