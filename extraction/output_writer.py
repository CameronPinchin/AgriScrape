"""
output_writer.py

Persists final results: XLSX (the SharePoint import file), CSV, JSON, and a
run log.

Two different shapes are written on purpose:

* JSON and CSV keep the EXTRACTION schema (FIELDNAMES: eligibility,
  financial assistance, eligible expenses, confidence, flags...). JSON is
  what triage and classification read; CSV is the same data for people.

* XLSX uses the team's SHAREPOINT table layout (SHAREPOINT_COLUMNS), in that
  exact order, so its rows can be pasted or imported straight into the
  SharePoint table. Columns the scraper cannot fill (classification, OECD,
  WTO...) are written empty but present, which keeps the layout compatible.
  By default the XLSX has NO header row, because the import target already
  has one. See XLSX_INCLUDE_HEADER for the automated-flow case.
"""

from __future__ import annotations

import csv
import json
import os
from datetime import datetime
from pathlib import Path

FIELDNAMES = [
    "province",
    "program_id",
    "parent_program_id",
    "source_url",
    "program_name",
    "description",
    "year",
    "eligibility_requirements",
    "financial_assistance",
    "eligible_expenses",
    "extraction_confidence",
    "quality_flags",
]

# --- SharePoint table layout (XLSX) --------------------------------------

# Exact column order of the team's SharePoint table. Do not reorder: rows are
# imported by position. To change what goes in a column, edit
# _sharepoint_row(), not this list.
SHAREPOINT_COLUMNS = [
    "NEW",
    "Status",
    "GEID",
    "Location",
    "Release Type",
    "Name",
    "Program Start Date",
    "Program End Date",
    "GE Category",
    "GE Type",
    "Framework",
    "GE Sector",
    "OECD Type",
    "OECD Classification",
    "WTO",
    "WTO Classification",
    "Direct Payment",
    "Source Link",
    "Description",
    "Comments",
]

# Value put in "NEW" for every scraped row. Empty string leaves it blank.
NEW_MARKER = ""

# "Location" is written as the province's code, the way the team's
# SharePoint table records it: the standard two-letter codes, except PEI
# and NFLD. PROVINCE_NAMES is kept for reading full names (crosscheck.py).
LOCATION_CODES = {
    "AB": "AB",
    "BC": "BC",
    "MB": "MB",
    "NB": "NB",
    "NL": "NFLD",
    "NS": "NS",
    "ON": "ON",
    "PE": "PEI",
    "QC": "QC",
    "SK": "SK",
}

PROVINCE_NAMES = {
    "AB": "Alberta",
    "BC": "British Columbia",
    "MB": "Manitoba",
    "NB": "New Brunswick",
    "NL": "Newfoundland and Labrador",
    "NS": "Nova Scotia",
    "ON": "Ontario",
    "PE": "Prince Edward Island",
    "QC": "Quebec",
    "SK": "Saskatchewan",
}

# Flagged records get a note in "Comments" so reviewers know to check them.
# Clean records leave Comments empty for the team.
REVIEW_NOTE_PREFIX = "AgriScrape: needs review - "

# False: data rows only (for pasting/importing into the existing table).
# True: header row + a named Excel table (needed if a Power Automate flow
# reads the file with "List rows present in a table").
XLSX_INCLUDE_HEADER = True

# --- XLSX layout ----------------------------------------------------------

XLSX_SHEET_NAME = "Programs"
# The Excel TABLE name (Table Design > Table Name in Excel), not the file
# or sheet name. Excel rules: starts with a letter or underscore; only
# letters, digits, underscores and periods; no spaces; at most 255 chars.
# An invalid name is cleaned up by _valid_table_name() with a warning, e.g.
# "Program Administration and Support" -> "Program_Administration_and_Support".
# Keep this stable: automation will refer to the table by this name.
XLSX_TABLE_NAME = "Programs"
XLSX_TABLE_STYLE = "TableStyleMedium2"
XLSX_FONT_NAME = "Arial"
XLSX_FONT_SIZE = 10

# Column widths in Excel character units. Columns not listed get the
# default width (classification columns the team fills in).
XLSX_DEFAULT_WIDTH = 16
XLSX_COLUMN_WIDTHS = {
    "NEW": 7,
    "Status": 12,
    "GEID": 10,
    "Location": 18,
    "Release Type": 14,
    "Name": 40,
    "Program Start Date": 12,
    "Program End Date": 12,
    "Source Link": 40,
    "Description": 70,
    "Comments": 45,
}

# Fixed data-row height (points), about 5 lines of wrapped text. Without it,
# Excel sizes each row to its longest cell and a 5,000-character field makes
# a row taller than the screen. Readers can expand a row to see everything.
XLSX_ROW_HEIGHT = 75

# Excel's hard limit on characters in one cell. Longer text is cut and the
# cut is recorded in quality_flags rather than failing or truncating silently.
XLSX_MAX_CELL_CHARS = 32767
XLSX_TRUNCATION_MARK = " … [truncated: full text in programs.json]"

# Flagged rows get a light amber fill so reviewers see them.
XLSX_REVIEW_FILL = "FFF2CC"


def _valid_table_name(name: str) -> str:
    """Return an Excel-legal table name, warning if it had to change.

    Spaces and other illegal characters become underscores; a leading
    digit gets an underscore prefix. Names that look like cell references
    (e.g. "A1", "R1C1") are also illegal, so those get a prefix too.
    """
    import re

    cleaned = re.sub(r"[^A-Za-z0-9_.]", "_", name.strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        cleaned = "Programs"
    if not re.match(r"[A-Za-z_]", cleaned[0]):
        cleaned = "_" + cleaned
    if re.fullmatch(r"([A-Za-z]{1,3}\d+|[Rr]\d*[Cc]\d*|[RrCc])", cleaned):
        cleaned = "_" + cleaned
    cleaned = cleaned[:255]
    if cleaned != name:
        print(f"WARNING: Excel table name {name!r} is not valid; using {cleaned!r}.")
    return cleaned


def _flags_to_text(flags) -> str:
    """quality_flags is a list in JSON; people-facing outputs get one string."""
    if isinstance(flags, list):
        return " | ".join(str(f) for f in flags)
    if flags is None:
        return ""
    return str(flags)


def _save_with_fallback(path: str, write_to) -> str:
    """Write a people-facing file without failing the run if it is locked.

    Excel locks a workbook (and a CSV) while it is open, so a run would
    crash at the very end if someone left the previous output open. To
    avoid that, the file is first written to a temporary name in the same
    folder, then swapped into place. If the swap is refused (file in use),
    the new output is kept under a timestamped name instead, e.g.
    programs_20261113-101500.xlsx, and a warning says so.

    write_to: a function taking the temporary path and writing the file.
    Returns the path actually written.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f"{target.stem}.tmp{target.suffix}")
    write_to(str(temp))
    try:
        os.replace(temp, target)
        return str(target)
    except PermissionError:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        alternate = target.with_name(f"{target.stem}_{stamp}{target.suffix}")
        os.replace(temp, alternate)
        print(
            f"WARNING: {target} is open in another program (probably Excel) and "
            f"could not be replaced. New output saved as {alternate} instead."
        )
        return str(alternate)


def write_csv(records: list[dict], path: str) -> str:
    """Write the extraction-schema CSV. Returns the path actually written
    (a timestamped name if the usual file was open in Excel)."""

    def _write(temp_path: str) -> None:
        with open(temp_path, "w", newline="", encoding="utf-8") as f:
            # extrasaction="ignore" so records that happen to carry extra
            # keys (e.g. _triage) never raise.
            writer = csv.DictWriter(f, fieldnames=FIELDNAMES, restval="", extrasaction="ignore")
            writer.writeheader()
            for record in records:
                row = dict(record)
                # quality_flags arrives as a list; flatten to a readable
                # string for CSV. Left untouched (as a list) in the JSON
                # output, which is what the classifier consumes.
                row["quality_flags"] = _flags_to_text(row.get("quality_flags"))
                writer.writerow(row)

    return _save_with_fallback(path, _write)


def _clean_cell_text(value: str) -> tuple[str, bool]:
    """Make a string safe for an Excel cell.

    Removes control characters Excel cannot store (they sometimes come out
    of PDF text extraction and would make openpyxl raise), and enforces the
    per-cell character limit. Returns (text, was_truncated).
    """
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

    text = ILLEGAL_CHARACTERS_RE.sub("", value)
    if len(text) <= XLSX_MAX_CELL_CHARS:
        return text, False
    keep = XLSX_MAX_CELL_CHARS - len(XLSX_TRUNCATION_MARK)
    return text[:keep] + XLSX_TRUNCATION_MARK, True


def _split_years(year) -> tuple[str, str]:
    """Map the extracted "year" field to (start, end) for the date columns.

    "2026-2027" -> ("2026", "2027"); "2024" -> ("2024", "");
    "Ongoing" -> ("", "Ongoing"); anything else -> ("", "").
    Values are year text, not dates: the scraper only finds years.
    """
    import re

    text = str(year or "").strip()
    match = re.fullmatch(r"(\d{4})\s*[-\u2013/]\s*(\d{2,4})", text)
    if match:
        start, end = match.group(1), match.group(2)
        if len(end) == 2:
            end = start[:2] + end
        return start, end
    if re.fullmatch(r"\d{4}", text):
        return text, ""
    if text.lower() == "ongoing":
        return "", "Ongoing"
    return "", ""


def _location(record: dict) -> str:
    code = str(record.get("province") or "").upper()
    return LOCATION_CODES.get(code, code)


def _flag_list(record: dict) -> list[str]:
    flags = record.get("quality_flags")
    if isinstance(flags, list):
        return [str(f) for f in flags]
    if flags:
        return [str(flags)]
    return []


def _sharepoint_row(record: dict) -> tuple[list, bool]:
    """Turn one extraction record into SharePoint-table cell values.

    Returns (values in SHAREPOINT_COLUMNS order, needs_review). Columns the
    scraper cannot fill stay empty strings, so every row has all columns.
    """
    start, end = _split_years(record.get("year"))
    flags = _flag_list(record)

    values = {column: "" for column in SHAREPOINT_COLUMNS}
    values["NEW"] = NEW_MARKER
    values["Location"] = _location(record)
    values["Name"] = record.get("program_name") or ""
    values["Program Start Date"] = start
    values["Program End Date"] = end
    values["Source Link"] = record.get("source_url") or ""
    values["Description"] = record.get("description") or ""

    truncated = []
    for column in SHAREPOINT_COLUMNS:
        text, was_cut = _clean_cell_text(str(values[column]))
        values[column] = text
        if was_cut:
            truncated.append(column)
    for column in truncated:
        flags.append(f"{column}: longer than Excel's cell limit, truncated (full text in programs.json)")

    needs_review = bool(flags)
    if needs_review:
        note, _ = _clean_cell_text(REVIEW_NOTE_PREFIX + " | ".join(flags))
        values["Comments"] = note

    return [values[column] for column in SHAREPOINT_COLUMNS], needs_review


def write_xlsx(records: list[dict], path: str) -> str:
    """Write records in the SharePoint table layout (SHAREPOINT_COLUMNS).

    Data rows only by default (XLSX_INCLUDE_HEADER = False), ready to paste
    or import under the existing table's header. With the header on, the
    rows are also wrapped in a named Excel table for automated flows.

    Formatting: Arial 10, wrapped text, fixed column widths and row heights,
    clickable Source Link, amber fill on rows that need review.

    Returns the path actually written (a timestamped name if the usual file
    was open in Excel).
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import Table, TableStyleInfo

    Path(path).parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()
    ws = wb.active
    ws.title = XLSX_SHEET_NAME

    body_font = Font(name=XLSX_FONT_NAME, size=XLSX_FONT_SIZE)
    header_font = Font(name=XLSX_FONT_NAME, size=XLSX_FONT_SIZE, bold=True, color="FFFFFF")
    link_font = Font(name=XLSX_FONT_NAME, size=XLSX_FONT_SIZE, color="0563C1", underline="single")
    wrap_top = Alignment(wrap_text=True, vertical="top")
    review_fill = PatternFill(start_color=XLSX_REVIEW_FILL, end_color=XLSX_REVIEW_FILL, fill_type="solid")

    if XLSX_INCLUDE_HEADER:
        # Explicit fill matching the table style's header, because some
        # viewers ignore table styles and would show white-on-white.
        header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
        ws.append(SHAREPOINT_COLUMNS)
        for cell in ws[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(wrap_text=True, vertical="center")

    link_col = SHAREPOINT_COLUMNS.index("Source Link") + 1

    for record in records:
        values, needs_review = _sharepoint_row(record)
        ws.append(values)
        row_idx = ws.max_row
        ws.row_dimensions[row_idx].height = XLSX_ROW_HEIGHT
        for col_idx, cell in enumerate(ws[row_idx], start=1):
            cell.font = body_font
            cell.alignment = wrap_top
            # openpyxl treats any string starting with "=" as a formula.
            # Scraped text is never a formula, so force it to plain text.
            if isinstance(cell.value, str) and cell.value.startswith("="):
                cell.data_type = "s"
            # Empty columns stay truly empty, not zero-length strings.
            if cell.value == "":
                cell.value = None
            if col_idx == link_col and cell.value:
                cell.hyperlink = cell.value
                cell.font = link_font
            if needs_review:
                cell.fill = review_fill

    for col_idx, name in enumerate(SHAREPOINT_COLUMNS, start=1):
        width = XLSX_COLUMN_WIDTHS.get(name, XLSX_DEFAULT_WIDTH)
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    if XLSX_INCLUDE_HEADER:
        # A table needs at least one data row; an empty run gets a blank one.
        if not records:
            ws.append([None] * len(SHAREPOINT_COLUMNS))
        last_col = get_column_letter(len(SHAREPOINT_COLUMNS))
        table = Table(displayName=_valid_table_name(XLSX_TABLE_NAME), ref=f"A1:{last_col}{ws.max_row}")
        table.tableStyleInfo = TableStyleInfo(
            name=XLSX_TABLE_STYLE, showRowStripes=True, showColumnStripes=False,
            showFirstColumn=False, showLastColumn=False,
        )
        ws.add_table(table)
        ws.freeze_panes = "A2"

    return _save_with_fallback(path, wb.save)


def write_json(records: list[dict], path: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(records, f, indent=2, ensure_ascii=False)


def write_run_log(log_entries: list[dict], path: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(log_entries, f, indent=2, ensure_ascii=False)