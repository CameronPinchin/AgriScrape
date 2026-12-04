"""
pdf_parser.py

Extracts plain text from PDF bytes using pdfplumber -- a pure-Python PDF
library. No LLM involved. Returns "" (not an exception) for image-only /
scanned PDFs with no extractable text layer -- that's a legitimate outcome
the rest of the pipeline needs to handle gracefully (low confidence,
flagged in the run log), not a crash.

Two-column pages (NB program guidelines, AB terms and conditions) are read
column by column: pdfplumber's plain extract_text() reads straight across
the page and interleaves the columns line by line. A page can mix layouts
(BMP guide: two-column eligibility above a full-width table), so each page
is cut into horizontal bands; only bands that are clearly two columns of
running text are split, and everything else is read exactly as before.
"""

from __future__ import annotations

import io
import statistics

import pdfplumber

# Set False to go back to plain left-to-right extraction everywhere.
COLUMN_AWARE = True

# Where to look for the gap between columns, as a share of page width.
# Kept near the centre: a wider search finds table column boundaries
# (BMP guide, x=386 of 612) instead of the gap between text columns.
GUTTER_SEARCH_FROM = 0.42
GUTTER_SEARCH_TO = 0.58
GUTTER_STEP_POINTS = 2
# Points of clear space needed on each side of the gutter. NB guides leave
# about 19 points between columns; a word space is about 3.
GUTTER_HALF_WIDTH = 5
# Words on the same line: tops within this many points.
LINE_TOLERANCE_POINTS = 3
# A two-column band needs at least this many lines of text on EACH side of
# the gutter...
MIN_SIDE_LINES = 4
# ...and look like running text, not a table: the longest left-column lines
# (this percentile) wrap to within this share of page width of the gutter,
LONG_LINE_PERCENTILE = 0.9
LEFT_WRAP_TOLERANCE = 0.08
# or fewer than this share of lines have text on both sides at the same
# height (table rows always do).
MAX_ALIGNED_SHARE = 0.5
# Median width of the right column's lines, as a share of page width.
RIGHT_MIN_LINE_SHARE = 0.2


def _lines(words: list[dict]) -> list[list[dict]]:
    """Words grouped into lines, top to bottom."""
    lines: list[list[dict]] = []
    for word in sorted(words, key=lambda w: (round(w["top"]), w["x0"])):
        if lines and abs(lines[-1][0]["top"] - word["top"]) <= LINE_TOLERANCE_POINTS:
            lines[-1].append(word)
        else:
            lines.append([word])
    return lines


def _crosses(line: list[dict], x: float) -> bool:
    """True if any word on the line comes within GUTTER_HALF_WIDTH of x. A
    real column gap is a clear channel; the space between two words (about
    3 points) is not, so a single-column line whose word gap happens to sit
    on x still counts as crossing (NL PAAP guide, page 11)."""
    return any(w["x0"] < x + GUTTER_HALF_WIDTH and w["x1"] > x - GUTTER_HALF_WIDTH for w in line)


def _find_gutter(lines: list[list[dict]], width: float) -> float | None:
    """The x position between the columns that the fewest lines cross."""
    best_x = None
    best_crossing = None
    x = width * GUTTER_SEARCH_FROM
    while x <= width * GUTTER_SEARCH_TO:
        crossing = sum(1 for line in lines if _crosses(line, x))
        if best_crossing is None or crossing < best_crossing:
            best_x, best_crossing = x, crossing
        x += GUTTER_STEP_POINTS
    return best_x


def _is_two_column(band: list[list[dict]], gutter: float, width: float) -> bool:
    """Two columns of running text, as opposed to a two-column table.

    Needs enough lines on each side of the gutter (counted per side: the
    two columns' baselines rarely line up), plus either sign of running
    text:
      - the longest left-column lines wrap close to the gutter, or
      - most lines do NOT have text on both sides at the same height.
    A table ("Expense Category | Types of Eligible Expense") has short left
    cells sitting on the same baseline as their right cells, so it fails
    both and keeps its row-by-row reading.
    """
    left_lines = 0
    right_lines = 0
    two_sided = 0
    left_reach = []
    for line in band:
        left = [w for w in line if w["x1"] <= gutter]
        right = [w for w in line if w["x0"] >= gutter]
        if left:
            left_lines += 1
            left_reach.append(max(w["x1"] for w in left))
        if right:
            right_lines += 1
        if left and right:
            two_sided += 1
    if left_lines < MIN_SIDE_LINES or right_lines < MIN_SIDE_LINES:
        return False
    # The right side must be running text too, not a column of amounts
    # ("$20,000 / $30,000 / ..." in NL PAAP's eligibility-levels table).
    right_widths = []
    for line in band:
        right = [w for w in line if w["x0"] >= gutter]
        if right:
            right_widths.append(max(w["x1"] for w in right) - min(w["x0"] for w in right))
    if statistics.median(right_widths) < width * RIGHT_MIN_LINE_SHARE:
        return False
    left_reach.sort()
    long_left = left_reach[int(len(left_reach) * LONG_LINE_PERCENTILE)]
    if long_left >= gutter - width * LEFT_WRAP_TOLERANCE:
        return True
    return two_sided / min(left_lines, right_lines) < MAX_ALIGNED_SHARE


def _bands(lines: list[list[dict]], gutter: float) -> list[tuple[bool, list[list[dict]]]]:
    """Consecutive lines grouped by whether any word crosses the gutter."""
    bands: list[tuple[bool, list[list[dict]]]] = []
    for line in lines:
        split = not _crosses(line, gutter)
        if bands and bands[-1][0] == split:
            bands[-1][1].append(line)
        else:
            bands.append((split, [line]))
    return bands


def _band_box(band: list[list[dict]]) -> tuple[float, float]:
    top = min(w["top"] for line in band for w in line)
    bottom = max(w["bottom"] for line in band for w in line)
    return top - 1, bottom + 1


def _page_text(page) -> str:
    """Page text, reading two-column bands column by column."""
    words = page.extract_words()
    if not words:
        return page.extract_text() or ""
    lines = _lines(words)
    gutter = _find_gutter(lines, page.width)
    if gutter is None:
        return page.extract_text() or ""

    bands = _bands(lines, gutter)
    if not any(split and _is_two_column(band, gutter, page.width) for split, band in bands):
        return page.extract_text() or ""

    parts: list[str] = []
    for split, band in bands:
        top, bottom = _band_box(band)
        top = max(top, 0)
        bottom = min(bottom, page.height)
        if split and _is_two_column(band, gutter, page.width):
            for x0, x1 in ((0, gutter), (gutter, page.width)):
                text = page.within_bbox((x0, top, x1, bottom)).extract_text() or ""
                if text.strip():
                    parts.append(text)
        else:
            text = page.within_bbox((0, top, page.width, bottom)).extract_text() or ""
            if text.strip():
                parts.append(text)
    return "\n".join(parts)


def extract_pdf_text(pdf_bytes: bytes) -> str:
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            pages_text = []
            for page in pdf.pages:
                if COLUMN_AWARE:
                    try:
                        pages_text.append(_page_text(page))
                    except Exception:
                        pages_text.append(page.extract_text() or "")
                else:
                    pages_text.append(page.extract_text() or "")
            return "\n".join(pages_text).strip()
    except Exception:
        return ""