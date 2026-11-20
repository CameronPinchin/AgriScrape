"""
classification/merge.py

Puts classifications (from Copilot or, later, an automated classifier) into
the SharePoint-layout workbook written by extraction (output/programs.xlsx).

Matching is by Source Link, never by row order, so a reply that skips,
reorders or merges programs cannot shift answers onto the wrong row.
Anything that does not line up is reported, not guessed.

Input: a text file holding the classifier's reply, one program per line:

    Source Link, Program Name, GE Category, GE Type, Framework, GE Sector,
    OECD Type, OECD Classification, WTO, WTO Classification,
    Direct Payment, Comments[, English Name, English Description]

The last two columns are optional. For programs published in French, the
classifier puts a faithful English translation there; the merge writes it
into Name and Description and records the original French name in
Comments. Replies without them (English provinces, older replies) merge
exactly as before.

Tab-separated is expected; comma-separated (CSV) and markdown tables are
also accepted, as are code fences and a header line, because chat models
add them even when told not to.

Usage:
    python -m classification.merge output/programs.xlsx copilot_reply.txt
    python -m classification.merge output/programs.xlsx reply.txt --out output/programs_classified.xlsx
    python -m classification.merge output/programs.xlsx reply.txt --overwrite

By default, cells that already hold a value are left alone (so manual
corrections survive a re-merge); --overwrite replaces them.
"""

from __future__ import annotations

import argparse
import csv
import io
import re
from pathlib import Path

from extraction.output_writer import (
    SHAREPOINT_COLUMNS,
    XLSX_REVIEW_FILL,
    _save_with_fallback,
)

# Order of fields in each line of the classifier's reply.
REPLY_FIELDS = [
    "Source Link",
    "Name",
    "GE Category",
    "GE Type",
    "Framework",
    "GE Sector",
    "OECD Type",
    "OECD Classification",
    "WTO",
    "WTO Classification",
    "Direct Payment",
    "Comments",
    # Optional: translations for programs published in French.
    "English Name",
    "English Description",
]

# Reply fields written into the workbook (Source Link and Name are only
# used for matching and checking).
CLASSIFICATION_FIELDS = REPLY_FIELDS[2:11]
TRANSLATION_NOTE_PREFIX = "Original (FR): "
# When a French name is replaced by its English translation, also record the
# French name in Comments so the row can be traced to the French source page.
# Set to False for a table with no French at all.
KEEP_ORIGINAL_NAME_NOTE = True

# Expected shape of a GE Category value, e.g. "C.12" or "C.12 Innovative
# Practices...". Anything else is written but reported for review.
GE_CATEGORY_PATTERN = re.compile(r"^C\.\d{1,2}\b")

COMMENT_PREFIX = "Classification: "


# --- Parsing the reply -----------------------------------------------------

def _split_line(line: str) -> list[str]:
    """Split one reply line into fields, whatever delimiter the model used."""
    if "\t" in line:
        return [part.strip() for part in line.split("\t")]
    if line.lstrip().startswith("|"):
        inner = line.strip().strip("|")
        return [part.strip() for part in inner.split("|")]
    return [part.strip() for part in next(csv.reader(io.StringIO(line)))]


def _is_noise(line: str) -> bool:
    """Code fences, blank lines and markdown table separators."""
    stripped = line.strip()
    if not stripped:
        return True
    if stripped.startswith("```"):
        return True
    if re.fullmatch(r"\|?[\s:\-|]+\|?", stripped):
        return True
    return False


def _is_header(fields: list[str]) -> bool:
    first = fields[0].strip().lower()
    return first in ("source link", "source_url", "source url", "url", "program name", "name")


def parse_reply(text: str) -> tuple[list[dict], list[str]]:
    """Return (rows, problems). Each row is a dict keyed by REPLY_FIELDS."""
    rows: list[dict] = []
    problems: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if _is_noise(line):
            continue
        fields = _split_line(line)
        if _is_header(fields):
            continue
        if len(fields) < 3 or not fields[0].lower().startswith("http"):
            problems.append(f"line {number}: not a program line (expected a Source Link first): {line[:80]!r}")
            continue
        if len(fields) > len(REPLY_FIELDS):
            # Too many fields: keep the 12 required ones (extra delimiters
            # almost always come from the free-text comment) and drop the
            # optional translations rather than misplace them.
            comment_index = REPLY_FIELDS.index("Comments")
            extra = fields[comment_index:]
            fields = fields[:comment_index] + [" ".join(extra)]
        while len(fields) < len(REPLY_FIELDS):
            fields.append("")
        row = dict(zip(REPLY_FIELDS, fields))
        row["_line"] = number
        rows.append(row)
    return rows, problems


def _diagnose_reply(text: str, rows: list[dict]) -> list[str]:
    """Explain the two common copy/paste failures in plain words, instead of
    leaving the user with a list of unreadable lines."""
    hints = []
    content = [ln for ln in text.splitlines() if not _is_noise(ln)]
    links = re.findall(r"https?://", text)
    if len(links) > len(content) + 1:
        hints.append(
            f"HINT: the reply has {len(links)} links but only {len(content)} line(s), so its line breaks were "
            "lost when copying. Ask for the answer inside a code block and use the code block's copy button."
        )
    if not rows and content and "\t" not in text and "," not in content[0] and "|" not in content[0]:
        hints.append(
            "HINT: no tabs, commas or table bars found, so the field separators were lost when copying "
            "(tabs usually turn into spaces). Ask for quoted CSV inside a code block instead."
        )
    if content and not rows and links and not content[0].lstrip().strip('"').lower().startswith("http"):
        hints.append(
            "HINT: lines must START with the Source Link. The reply starts with something else "
            "(an older prompt put Program Name first). Use the current classification_prompt.md."
        )
    return hints


# --- Matching --------------------------------------------------------------

def _url_key(url: str) -> str:
    """Loose canonical form for matching links (scheme, www, query, fragment,
    trailing slash and case don't matter)."""
    text = str(url or "").strip().lower()
    text = re.sub(r"^https?://", "", text)
    text = re.sub(r"^www\.", "", text)
    text = re.split(r"[?#]", text)[0]
    return text.rstrip("/")


def _name_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def _names_agree(a: str, b: str) -> bool:
    ka, kb = _name_key(a), _name_key(b)
    if not ka or not kb:
        return True
    return ka in kb or kb in ka


# --- Merge -----------------------------------------------------------------

def merge(workbook_path: str, reply_path: str, out_path: str, overwrite: bool = False) -> dict:
    from openpyxl import load_workbook
    from openpyxl.styles import PatternFill

    text = Path(reply_path).read_text(encoding="utf-8-sig")
    rows, problems = parse_reply(text)
    problems.extend(_diagnose_reply(text, rows))

    wb = load_workbook(workbook_path)
    ws = wb.worksheets[0]
    col = {name: SHAREPOINT_COLUMNS.index(name) + 1 for name in SHAREPOINT_COLUMNS}

    first_row = 1
    if str(ws.cell(1, 1).value or "").strip() == SHAREPOINT_COLUMNS[0]:
        first_row = 2

    # Index workbook rows by Source Link.
    by_link: dict[str, int] = {}
    for r in range(first_row, ws.max_row + 1):
        key = _url_key(ws.cell(r, col["Source Link"]).value)
        if key:
            by_link[key] = r

    review_fill = PatternFill(start_color=XLSX_REVIEW_FILL, end_color=XLSX_REVIEW_FILL, fill_type="solid")
    filled_rows: set[int] = set()
    unmatched: list[str] = []
    name_mismatch: list[str] = []
    odd_category: list[str] = []
    duplicates: list[str] = []
    translated: list[str] = []
    kept_existing = 0

    for row in rows:
        target = by_link.get(_url_key(row["Source Link"]))
        if target is None:
            unmatched.append(f"line {row['_line']}: {row['Name'] or row['Source Link']}")
            continue
        if target in filled_rows:
            duplicates.append(f"line {row['_line']}: {row['Name']} (program already classified above; ignored)")
            continue
        filled_rows.add(target)

        sheet_name = ws.cell(target, col["Name"]).value
        if not _names_agree(row["Name"], sheet_name):
            name_mismatch.append(f"line {row['_line']}: reply says {row['Name']!r}, sheet row {target} is {sheet_name!r}")

        for field in CLASSIFICATION_FIELDS:
            value = row[field].strip()
            if not value:
                continue
            cell = ws.cell(target, col[field])
            if cell.value not in (None, "") and not overwrite:
                kept_existing += 1
                continue
            cell.value = value

        category = row["GE Category"].strip()
        if category and not GE_CATEGORY_PATTERN.match(category):
            odd_category.append(f"row {target}: {sheet_name} -> {category!r}")
            ws.cell(target, col["GE Category"]).fill = review_fill

        # Translations (optional). Name and Description are pipeline columns
        # holding the scraped French text; they are replaced once, and the
        # French name is kept in Comments. A row already translated keeps its
        # English text unless --overwrite.
        english_name = row["English Name"].strip()
        english_desc = row["English Description"].strip()
        comments_cell = ws.cell(target, col["Comments"])
        already = TRANSLATION_NOTE_PREFIX in str(comments_cell.value or "")
        if (english_name or english_desc) and (overwrite or not already):
            original_name = str(ws.cell(target, col["Name"]).value or "").strip()
            if english_name:
                ws.cell(target, col["Name"]).value = english_name
            if english_desc:
                ws.cell(target, col["Description"]).value = english_desc
            if KEEP_ORIGINAL_NAME_NOTE and english_name and original_name and not already and english_name != original_name:
                note = TRANSLATION_NOTE_PREFIX + original_name
                existing = str(comments_cell.value or "").strip()
                if existing:
                    comments_cell.value = existing + "\n" + note
                else:
                    comments_cell.value = note
            translated.append(f"row {target}: {original_name[:50]} -> {english_name[:50]}")

        comment = row["Comments"].strip()
        if comment:
            cell = ws.cell(target, col["Comments"])
            existing = str(cell.value or "").strip()
            new_text = COMMENT_PREFIX + comment
            if new_text not in existing:
                if existing:
                    cell.value = existing + "\n" + new_text
                else:
                    cell.value = new_text

    missing = []
    for r in range(first_row, ws.max_row + 1):
        if ws.cell(r, col["Source Link"]).value and r not in filled_rows:
            missing.append(f"row {r}: {ws.cell(r, col['Name']).value}")

    written = _save_with_fallback(out_path, wb.save)

    summary = {
        "output": written,
        "reply_lines": len(rows),
        "classified": len(filled_rows),
        "missing_from_reply": missing,
        "unmatched_reply_lines": unmatched,
        "name_mismatches": name_mismatch,
        "unexpected_ge_category": odd_category,
        "duplicates": duplicates,
        "unparsed_lines": problems,
        "existing_values_kept": kept_existing,
        "translated": translated,
    }
    return summary


def _print_summary(summary: dict) -> None:
    print(f"Classified {summary['classified']} program(s) from {summary['reply_lines']} reply line(s).")
    print(f"Written to: {summary['output']}")
    if summary["existing_values_kept"]:
        print(f"{summary['existing_values_kept']} cell(s) already had a value and were kept (use --overwrite to replace).")
    sections = [
        ("missing_from_reply", "Programs with NO classification in the reply (re-run these)"),
        ("unmatched_reply_lines", "Reply lines whose Source Link is not in the workbook"),
        ("name_mismatches", "Link matched but the name differs (check these rows)"),
        ("unexpected_ge_category", "GE Category not in the form C.<number> (highlighted)"),
        ("duplicates", "Programs classified more than once in the reply"),
        ("unparsed_lines", "Lines that could not be read"),
        ("translated", "Rows given an English name/description (original French kept in Comments)"),
    ]
    for key, title in sections:
        items = summary[key]
        if items:
            print(f"\n{title}: {len(items)}")
            for item in items:
                print(f"  - {item}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Merge classifier output into the SharePoint-layout programs.xlsx by Source Link.")
    ap.add_argument("workbook", help="programs.xlsx written by extraction")
    ap.add_argument("reply", help="text file with the classifier's reply")
    ap.add_argument("--out", default=None, help="output path (default: <workbook>_classified.xlsx)")
    ap.add_argument("--overwrite", action="store_true", help="replace cells that already hold a value")
    args = ap.parse_args()

    out = args.out
    if out is None:
        src = Path(args.workbook)
        out = str(src.with_name(f"{src.stem}_classified{src.suffix}"))

    _print_summary(merge(args.workbook, args.reply, out, overwrite=args.overwrite))


if __name__ == "__main__":
    main()