"""
crosscheck.py

Compares a scraped province file against the team's SharePoint Programs
table so that programs already in the table are not entered twice.

Inputs:
  1. An export of the SharePoint Programs workbook (File > Save a copy /
     Download). It has a header row; the header is found by its column
     names, wherever it is, so an Excel table or a plain sheet both work.
  2. Our output for one province (output/<PROV>/programs_<PROV>.xlsx, with
     or without a header row), ideally AFTER classification/merge.py, so
     French names are already in English like the table's.

Each scraped row is matched against the existing rows in tiers:

  DUPLICATE (link)     same Source Link (scheme, www, query, trailing slash
                       and case ignored)
  DUPLICATE (name)     same province and the same name once punctuation,
                       accents, "the", "program/programme" and bracketed
                       acronyms are ignored
  POSSIBLE DUPLICATE   same province and a close name (similar wording, or
                       the same bracketed acronym such as "(RALP)"), or the
                       same name with a different link. Kept in the import
                       file but listed for a person to decide.
  NEW                  no match

Outputs, next to the scraped file (or --out-dir):
  <name>_new.xlsx          the scraped file with DUPLICATE rows removed;
                           formatting kept. This is the file to import.
  <name>_crosscheck.xlsx   one row per scraped program: its result, and the
                           existing row it matched (row number, name, link).

Usage:
  python3 crosscheck.py Programs.xlsx output/ON/programs_ON.xlsx
  python3 crosscheck.py Programs.xlsx output/ON/programs_ON.xlsx --out-dir output/ON
  python3 crosscheck.py Programs.xlsx output/ON/programs_ON.xlsx --drop-possible
"""

from __future__ import annotations

import argparse
import re
import sys
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from extraction.output_writer import PROVINCE_NAMES, SHAREPOINT_COLUMNS

# --- Matching settings -------------------------------------------------------

# Name similarity (0-1) at or above which two names in the same province are
# reported as a possible duplicate.
SIMILAR_NAME_RATIO = 0.85
# Share of meaningful words two names must have in common to be reported.
SHARED_WORDS_RATIO = 0.75

# Words that do not tell programs apart.
NAME_FILLER_WORDS = {
    "the", "a", "an", "of", "and", "for", "to", "in", "on", "program", "programs",
    "programme", "programmes", "le", "la", "les", "de", "du", "des", "et", "pour",
}

# --- Reading -----------------------------------------------------------------

STATUS_LINK = "DUPLICATE (link)"
STATUS_NAME = "DUPLICATE (name)"
STATUS_POSSIBLE = "POSSIBLE DUPLICATE"
STATUS_NEW = "NEW"
STATUS_STRENGTH = {"NEW": 0, "POSSIBLE DUPLICATE": 1, "DUPLICATE (name)": 2, "DUPLICATE (link)": 3}


def _cell_text(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _find_header(ws) -> tuple[int, dict[str, int]] | None:
    """Row number and {column name: column index} of the first row that has
    both "Name" and "Source Link" in it."""
    for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 50)):
        names = {}
        for cell in row:
            text = _cell_text(cell.value)
            if text:
                names[text.lower()] = cell.column
        if "name" in names and "source link" in names:
            return row[0].row, names
    return None


def read_existing(path: str) -> list[dict]:
    """Rows of the SharePoint Programs workbook, from every sheet that has
    the expected header."""
    wb = load_workbook(path, read_only=False, data_only=True)
    rows: list[dict] = []
    for ws in wb.worksheets:
        found = _find_header(ws)
        if found is None:
            continue
        header_row, columns = found
        name_col = columns["name"]
        link_col = columns["source link"]
        location_col = columns.get("location")
        for row in ws.iter_rows(min_row=header_row + 1):
            name = _cell_text(row[name_col - 1].value)
            link = _cell_text(row[link_col - 1].value)
            if not name and not link:
                continue
            location = ""
            if location_col is not None:
                location = _cell_text(row[location_col - 1].value)
            rows.append({
                "sheet": ws.title, "row": row[0].row,
                "name": name, "link": link, "location": location,
            })
    if not rows:
        raise SystemExit(
            f"No rows found in {path}: no sheet has a header row with both "
            f"'Name' and 'Source Link'."
        )
    return rows


def read_scraped(path: str) -> tuple[list[dict], int]:
    """Rows of our province file, by SharePoint column position. Returns
    (rows, header row number or 0)."""
    wb = load_workbook(path)
    ws = wb.active
    header_row = 0
    found = _find_header(ws)
    if found is not None:
        header_row = found[0]
    name_col = SHAREPOINT_COLUMNS.index("Name") + 1
    link_col = SHAREPOINT_COLUMNS.index("Source Link") + 1
    location_col = SHAREPOINT_COLUMNS.index("Location") + 1
    comments_col = SHAREPOINT_COLUMNS.index("Comments") + 1
    rows = []
    for row in ws.iter_rows(min_row=header_row + 1):
        name = _cell_text(row[name_col - 1].value)
        link = _cell_text(row[link_col - 1].value)
        if not name and not link:
            continue
        rows.append({
            "row": row[0].row, "name": name, "link": link,
            "location": _cell_text(row[location_col - 1].value),
            "original_name": original_name(_cell_text(row[comments_col - 1].value)),
        })
    return rows, header_row


# classification/merge.py keeps a translated row's French name in Comments
# ("Original (FR): Programme d'appui ..."). The team's table holds Quebec
# names in French, so that name is matched too.
ORIGINAL_NAME_RE = re.compile(r"Original \(FR\):\s*(.+?)\s*$", re.MULTILINE)


def original_name(comments: str) -> str:
    match = ORIGINAL_NAME_RE.search(comments or "")
    if match:
        return match.group(1).strip()
    return ""


# --- Normalising -------------------------------------------------------------

def url_key(url: str) -> str:
    """Same rule as classification/merge.py, so both agree on what a
    matching link is."""
    text = str(url or "").strip().lower()
    text = re.sub(r"^https?://", "", text)
    text = re.sub(r"^www\d?\.", "", text)
    text = re.split(r"[?#]", text)[0]
    return text.rstrip("/")


_NAME_TO_CODE = {name.lower(): code for code, name in PROVINCE_NAMES.items()}
_EXTRA_LOCATION_NAMES = {"pei": "PE", "p.e.i.": "PE", "nfld": "NL", "newfoundland": "NL", "québec": "QC", "b.c.": "BC"}


def location_key(location: str) -> str:
    """Province code for "Ontario", "ON", "on", "Québec", "PEI" and so on.
    Anything unrecognised is kept as written (lower case)."""
    text = str(location or "").strip()
    lowered = text.lower()
    if text.upper() in PROVINCE_NAMES:
        return text.upper()
    if lowered in _NAME_TO_CODE:
        return _NAME_TO_CODE[lowered]
    if lowered in _EXTRA_LOCATION_NAMES:
        return _EXTRA_LOCATION_NAMES[lowered]
    return lowered


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return text.replace("’", "'").lower()


def acronyms(name: str) -> set[str]:
    """Bracketed acronyms: "(RALP)", "(PADAAR)"."""
    return {a.lower() for a in re.findall(r"\(([A-Z][A-Za-z0-9&\-]{1,11})\)", str(name or ""))}


# The team's table often names a row after the uploaded guideline file:
# "Get Growing_Guidelines_2025-2026.pdf", "Growing Greenhouses Program.pdf",
# "On-Farm Efficiency Program_2024-25.pdf". The program name is the part
# before the first underscore, without the file extension.
FILE_EXTENSION_RE = re.compile(r"\.(pdf|docx?|xlsx?|html?)$", re.IGNORECASE)
YEAR_TAG_RE = re.compile(r"(?:19|20)\d{2}(?:\s*[-–/]\s*(?:19|20)?\d{2})?")


def table_name(name: str) -> str:
    """The program name inside a table Name that may be a file name."""
    text = FILE_EXTENSION_RE.sub("", str(name or "").strip())
    if "_" in text:
        text = text.split("_", 1)[0]
    return text.replace("_", " ").strip()


def year_tag(name: str) -> str:
    """The guideline year in a file-name style Name ("2025-2026"), if any."""
    match = YEAR_TAG_RE.search(FILE_EXTENSION_RE.sub("", str(name or "")))
    if match:
        return match.group(0)
    return ""


def name_words(name: str) -> list[str]:
    # Years never tell programs apart here ("Prime-Vert 2026-2029.pdf").
    text = YEAR_TAG_RE.sub(" ", table_name(name))
    text = re.sub(r"\([^)]*\)", " ", _fold(text))
    words = re.findall(r"[a-z0-9]+", text)
    return [w for w in words if w not in NAME_FILLER_WORDS]


def name_key(name: str) -> str:
    return "".join(name_words(name))


# Words too common in program names to suggest a match on their own.
GENERIC_NAME_WORDS = {
    "agriculture", "agricultural", "agri", "food", "farm", "farms", "initiative", "initiatives",
    "ministerielle", "development", "support", "soutien", "management", "assistance", "fund",
    "funding", "grant", "grants", "volet", "stream", "streams", "intake", "guidelines", "guideline",
    "canada", "canadian", "sustainable", "partnership", "partenariat", "durable", "aide", "financiere",
    "agricole", "agricoles", "agroalimentaire", "producers", "producteurs", "pilot", "new", "nouveau",
    "market", "markets", "marche", "marches", "opportunities", "opportunity", "rebate", "rebates",
    "program", "programs", "programme", "plant", "plants", "crops", "livestock", "water", "energy",
    "health", "sante", "research", "recherche", "innovation", "processing", "transformation",
    "environmental", "climate", "climatiques", "business", "entreprises", "training", "skills",
    "quebec", "ontario", "alberta", "british", "columbia", "manitoba", "saskatchewan", "brunswick",
    "newfoundland", "labrador", "scotia", "prince", "edward", "island", "provincial", "regional", "region",
    "recovery", "technologies", "technology", "bioalimentaire", "growth", "croissance",
}
DISTINCTIVE_MIN_CHARS = 5
# A word in up to this many table names still counts as distinctive (a
# program entered once per stream: "AgroPerformance - Volet 1", "- Volet 2").
DISTINCTIVE_MAX_ROWS = 2


def distinctive_words(existing_rows: list[dict]) -> set[str]:
    """Words that appear in at most two table names: a scraped name sharing one
    ("Roots", "AgroPerformance", "AgriRecovery") is worth a person's look
    even when the rest of the wording differs."""
    counts: dict[str, int] = {}
    for row in existing_rows:
        for word in set(name_words(row["name"])):
            counts[word] = counts.get(word, 0) + 1
    return {w for w, n in counts.items()
            if n <= DISTINCTIVE_MAX_ROWS and len(w) >= DISTINCTIVE_MIN_CHARS and w not in GENERIC_NAME_WORDS}


def shared_distinctive_word(a: str, b: str, distinctive: set[str]) -> str:
    common = set(name_words(a)) & set(name_words(b)) & distinctive
    if common:
        return sorted(common)[0]
    return ""


def names_close(a: str, b: str) -> bool:
    """Similar wording, or the same bracketed acronym."""
    if acronyms(a) & acronyms(b):
        return True
    wa, wb = name_words(a), name_words(b)
    if not wa or not wb:
        return False
    ratio = SequenceMatcher(None, " ".join(wa), " ".join(wb)).ratio()
    if ratio >= SIMILAR_NAME_RATIO:
        return True
    shared = len(set(wa) & set(wb)) / max(len(set(wa)), len(set(wb)))
    return shared >= SHARED_WORDS_RATIO


# --- Matching ----------------------------------------------------------------

def _same_province(scraped: dict, existing: dict) -> bool:
    """Rows with no Location on the SharePoint side are compared too, so a
    missing province never hides a duplicate."""
    if not existing["location"]:
        return True
    return location_key(scraped["location"]) == location_key(existing["location"])


def match(scraped: dict, existing_rows: list[dict], by_link: dict[str, list[dict]],
          distinctive: set[str] | None = None) -> tuple[str, dict | None, str]:
    """Match on the row's name, then on its original French name if it has
    one; the stronger result wins."""
    result = _match_one(scraped, scraped["name"], existing_rows, by_link, distinctive)
    french = scraped.get("original_name") or ""
    if result[0] in (STATUS_LINK, STATUS_NAME) or not french:
        return result
    other = _match_one(scraped, french, existing_rows, by_link, distinctive)
    if STATUS_STRENGTH[other[0]] > STATUS_STRENGTH[result[0]]:
        return other[0], other[1], (other[2] + " (French name)").strip()
    return result


def _match_one(scraped: dict, scraped_name: str, existing_rows: list[dict], by_link: dict[str, list[dict]],
               distinctive: set[str] | None = None) -> tuple[str, dict | None, str]:
    """(status, matched existing row or None, note)."""
    if distinctive is None:
        distinctive = set()
    key = url_key(scraped["link"])
    if key and key in by_link:
        return STATUS_LINK, by_link[key][0], ""

    same_province = [e for e in existing_rows if _same_province(scraped, e)]
    target = name_key(scraped_name)
    if target:
        for existing in same_province:
            if name_key(existing["name"]) == target:
                if existing["link"] and url_key(existing["link"]) != key:
                    # Same name, different page: usually the same program
                    # linked to its guide instead of its web page, but it can
                    # also be a new intake or a renamed program.
                    return STATUS_POSSIBLE, existing, "same name, different link"
                return STATUS_NAME, existing, ""

    for existing in same_province:
        if names_close(scraped_name, existing["name"]):
            return STATUS_POSSIBLE, existing, "similar name"
    for existing in same_province:
        word = shared_distinctive_word(scraped_name, existing["name"], distinctive)
        if word:
            return STATUS_POSSIBLE, existing, f"shares the word '{word}'"
    return STATUS_NEW, None, ""


# --- Writing -----------------------------------------------------------------

def write_import_file(scraped_path: str, out_path: Path, rows_to_drop: list[int], header_row: int) -> None:
    """Copy of the scraped workbook without the duplicate rows. Rows are
    deleted from the bottom up so earlier row numbers stay valid; a named
    table (header mode) is resized to match."""
    wb = load_workbook(scraped_path)
    ws = wb.active
    # openpyxl's delete_rows moves values but not hyperlinks, which would
    # leave each Source Link pointing at another row's page. Clear them all,
    # delete, then rebuild every link from its cell's text.
    for row in ws.iter_rows():
        for cell in row:
            if cell.hyperlink is not None:
                cell.hyperlink = None
    for row_number in sorted(rows_to_drop, reverse=True):
        ws.delete_rows(row_number, 1)
    link_col = SHAREPOINT_COLUMNS.index("Source Link") + 1
    for row in ws.iter_rows(min_row=header_row + 1, min_col=link_col, max_col=link_col):
        cell = row[0]
        if _cell_text(cell.value).lower().startswith(("http://", "https://")):
            cell.hyperlink = _cell_text(cell.value)
    # delete_rows leaves the old last rows' formatting behind as blank rows,
    # which would import as empty table rows.
    while ws.max_row > max(header_row, 1) and all(_cell_text(cell.value) == "" for cell in ws[ws.max_row]):
        ws.delete_rows(ws.max_row, 1)
    if header_row and ws.tables:
        last_row = max(ws.max_row, header_row + 1)
        last_col = get_column_letter(len(SHAREPOINT_COLUMNS))
        # ws.tables maps name -> Table, but .values()/.items() give ranges.
        for table_name in list(ws.tables):
            ws.tables[table_name].ref = f"A{header_row}:{last_col}{last_row}"
    wb.save(out_path)


def write_new_csv(source_csv: Path, out_path: Path, dropped_links: set[str]) -> str:
    """The province CSV (what goes to Copilot) without the programs already in
    the list, so only new programs get classified. Rows are matched to the
    XLSX by source link. Returns "" when there is no CSV next to the XLSX."""
    import csv

    if not source_csv.exists():
        return ""
    with open(source_csv, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        rows = list(reader)
    link_field = ""
    for candidate in ("source_url", "Source Link"):
        if candidate in fieldnames:
            link_field = candidate
            break
    if not link_field:
        return ""
    kept = [r for r in rows if url_key(r.get(link_field, "")) not in dropped_links]
    with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(kept)
    return str(out_path)


STATUS_FILLS = {
    STATUS_LINK: "D9D9D9",
    STATUS_NAME: "D9D9D9",
    STATUS_POSSIBLE: "FFE699",
    STATUS_NEW: "C6EFCE",
}
REPORT_COLUMNS = [
    "Result", "Note", "Scraped Name", "Scraped Source Link",
    "Existing Sheet", "Existing Row", "Existing Name", "Existing Year", "Existing Source Link",
]
REPORT_WIDTHS = [22, 26, 45, 50, 14, 12, 50, 12, 50]


def write_report(results: list[tuple[dict, str, dict | None, str]], out_path: Path) -> None:
    order = {STATUS_POSSIBLE: 0, STATUS_NEW: 1, STATUS_NAME: 2, STATUS_LINK: 3}
    wb = Workbook()
    ws = wb.active
    ws.title = "Cross-check"
    ws.append(REPORT_COLUMNS)
    for cell in ws[1]:
        cell.font = Font(name="Arial", bold=True)
    for scraped, status, existing, note in sorted(results, key=lambda r: (order[r[1]], r[0]["name"].lower())):
        existing_sheet, existing_row, existing_name, existing_link, existing_year = "", "", "", "", ""
        if existing is not None:
            existing_sheet = existing["sheet"]
            existing_row = existing["row"]
            existing_name = existing["name"]
            existing_link = existing["link"]
            existing_year = year_tag(existing["name"])
        ws.append([status, note, scraped["name"], scraped["link"],
                   existing_sheet, existing_row, existing_name, existing_year, existing_link])
        fill = PatternFill("solid", start_color=STATUS_FILLS[status])
        for cell in ws[ws.max_row]:
            cell.font = Font(name="Arial")
            cell.fill = fill
    for index, width in enumerate(REPORT_WIDTHS, start=1):
        ws.column_dimensions[get_column_letter(index)].width = width
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    wb.save(out_path)


# --- Main --------------------------------------------------------------------

def crosscheck(existing_path: str, scraped_path: str, out_dir: str | None = None, drop_possible: bool = False) -> dict:
    existing_rows = read_existing(existing_path)
    scraped_rows, header_row = read_scraped(scraped_path)

    by_link: dict[str, list[dict]] = {}
    for existing in existing_rows:
        key = url_key(existing["link"])
        if key:
            by_link.setdefault(key, []).append(existing)

    distinctive = distinctive_words(existing_rows)
    results = []
    rows_to_drop = []
    for scraped in scraped_rows:
        status, existing, note = match(scraped, existing_rows, by_link, distinctive)
        results.append((scraped, status, existing, note))
        if status in (STATUS_LINK, STATUS_NAME):
            rows_to_drop.append(scraped["row"])
        elif status == STATUS_POSSIBLE and drop_possible:
            rows_to_drop.append(scraped["row"])

    source = Path(scraped_path)
    target_dir = source.parent
    if out_dir:
        target_dir = Path(out_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
    import_path = target_dir / f"{source.stem}_new.xlsx"
    report_path = target_dir / f"{source.stem}_crosscheck.xlsx"
    write_import_file(scraped_path, import_path, rows_to_drop, header_row)
    write_report(results, report_path)
    dropped_links = {url_key(s["link"]) for s in scraped_rows if s["row"] in set(rows_to_drop)}
    csv_new_path = write_new_csv(source.with_suffix(".csv"), target_dir / f"{source.stem}_new.csv", dropped_links)

    counts = {status: 0 for status in (STATUS_NEW, STATUS_POSSIBLE, STATUS_NAME, STATUS_LINK)}
    for _, status, _, _ in results:
        counts[status] += 1
    return {
        "csv_new_path": csv_new_path,
        "existing_rows": len(existing_rows), "scraped_rows": len(scraped_rows),
        "counts": counts, "dropped": len(rows_to_drop),
        "import_path": str(import_path), "report_path": str(report_path),
        "possible": [(s["name"], e["name"], note) for s, status, e, note in results if status == STATUS_POSSIBLE],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Remove programs already in the SharePoint table from a scraped province file.")
    parser.add_argument("existing", help="Export of the SharePoint Programs workbook (.xlsx)")
    parser.add_argument("scraped", help="Our province file, e.g. output/ON/programs_ON.xlsx")
    parser.add_argument("--out-dir", help="Where to write the results (default: next to the scraped file)")
    parser.add_argument("--drop-possible", action="store_true",
                        help="Also leave POSSIBLE DUPLICATE rows out of the import file")
    args = parser.parse_args()

    summary = crosscheck(args.existing, args.scraped, args.out_dir, args.drop_possible)
    counts = summary["counts"]
    print(f"Existing table rows : {summary['existing_rows']}")
    print(f"Scraped rows        : {summary['scraped_rows']}")
    print(f"  NEW                : {counts[STATUS_NEW]}")
    print(f"  POSSIBLE DUPLICATE : {counts[STATUS_POSSIBLE]}  (kept in import file unless --drop-possible; check the report)")
    print(f"  DUPLICATE (name)   : {counts[STATUS_NAME]}  (removed)")
    print(f"  DUPLICATE (link)   : {counts[STATUS_LINK]}  (removed)")
    for scraped_name, existing_name, note in summary["possible"]:
        print(f"    ? {scraped_name}  ~  {existing_name}  ({note})")
    print(f"Import file : {summary['import_path']}")
    if summary["csv_new_path"]:
        print(f"For Copilot : {summary['csv_new_path']}")
    print(f"Report      : {summary['report_path']}")


if __name__ == "__main__":
    sys.exit(main())