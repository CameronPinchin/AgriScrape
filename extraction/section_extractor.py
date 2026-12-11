"""
section_extractor.py  (v2 -- structure-aware PDF sectioning)

Rule-based section splitting -- no LLM. HTML pages are split by heading
elements (h1-h6). PDFs are split using, in priority order:

  1. NUMBERED HEADINGS  -- "1.", "2.", "4.1.", "4.2.1." etc. Government
     guideline PDFs (e.g. Ontario's OMAFA schedules) are almost always
     numbered this way, and it's far more reliable than guessing from
     capitalization. Detected by regex on a leading section number.

  2. KNOWN HEADINGS     -- a whitelist of the exact section titles we
     care about ("Eligible Applicants", "Financial Assistance", etc.).
     Nova Scotia guideline PDFs use clean Title-Case headings on their
     own lines with NO numbering, so the whitelist catches those.

  3. SHAPE HEURISTIC    -- the original fuzzy fallback (short, Title Case
     / ALL CAPS / ends in ":"), but now gated so it only fires on lines
     that ALSO look structurally like standalone headings, which stops it
     misfiring on ordinary body sentences (the main v1 bug).

The whole point of the priority order: use real document structure where
it exists, and only fall back to fuzzy shape-matching as a last resort.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter

from bs4 import BeautifulSoup

HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")
BODY_TAGS = ("p", "li", "td", "dd")

# "1.", "2.", "4.1.", "4.2.1." optionally followed by the title on the same
# line. Requires the title to start with a capital letter so we don't match
# list items like "1. the applicant must..." mid-sentence.
NUMBERED_HEADING = re.compile(r"^(\d+\.(?:\d+\.)*)\s*([A-Z][^.]*.*)$")
SECTION_WORD_HEADING = re.compile(r"^section\s+(\d+(?:\.\d+)*)\s*[-\u2013\u2014:]\s*([A-Z].*)$", re.IGNORECASE)

# Exact section titles we care about, for unnumbered PDFs (Nova Scotia).
# Matched case-insensitively against a whole line (after light cleanup).
def fold(text: str) -> str:
    """Lower-case, accent-free, straight-apostrophe form of text, for
    comparing headings and keywords. "ADMISSIBILITÉ", "Admissibilité" and
    "admissibilite" all fold to "admissibilite"; PDFs that store "é" as "e"
    plus a combining accent, or use ’ for ', compare equal too."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.replace("\u2019", "'").replace("\u2018", "'").lower()


KNOWN_HEADINGS = {
    "program objective", "program description", "objective", "overview", "about the program",
    "eligible applicants", "eligibility", "eligibility requirements", "eligibility criteria",
    "who can apply", "program criteria", "applicant eligibility",
    "financial assistance", "funding", "program funding", "funding available",
    "cost-share", "cost sharing", "financial support",
    "eligible expenses", "eligible costs", "eligible activities", "eligible items",
    "ineligible expenses", "ineligible costs", "ineligible activities",
    "additional expense eligibility requirements",
    # BC program guides
    "eligible organizations", "eligible organisations", "eligible recipients",
    "ineligible organizations", "ineligible organisations", "ineligible applicants",
    "program overview", "background", "program goal", "key dates",
    # French (Quebec, New Brunswick). Matched accent-insensitively via fold().
    "objectif", "objectifs", "objectif du programme", "but du programme", "presentation du programme",
    "admissibilite", "conditions d'admissibilite", "criteres d'admissibilite", "clientele admissible",
    "clientele visee", "beneficiaires admissibles", "demandeurs admissibles",
    "aide financiere", "montant de l'aide", "taux d'aide", "aide financiere accordee",
    "depenses admissibles", "depenses non admissibles", "couts admissibles", "projets admissibles",
    "activites admissibles", "frais admissibles",
}
KNOWN_HEADINGS_FOLDED = {fold(h) for h in KNOWN_HEADINGS}


# ---------- HTML ----------

def extract_html_sections(soup: BeautifulSoup) -> list[dict]:
    sections = []
    for heading in soup.find_all(HEADING_TAGS):
        level = int(heading.name[1])
        body_parts = []
        for element in heading.find_all_next():
            if element.name in HEADING_TAGS and int(element.name[1]) <= level:
                break
            if element.name in BODY_TAGS:
                text = element.get_text(" ", strip=True)
                if text:
                    body_parts.append(text)
        sections.append({"heading": heading.get_text(strip=True), "body": "\n".join(body_parts)})
    return sections


# Minimum length for a paragraph to count as real intro prose rather than a
# title echo / breadcrumb fragment. BC pages in particular repeat a short
# form of the title as the first <p>, which is what produced descriptions
# like "veterinary and veterinary technologist students working in B.C."
MIN_INTRO_PARAGRAPH_CHARS = 80


def _looks_like_breadcrumb(text: str) -> bool:
    """Breadcrumb trails ('Home/Farming.../Programs.../X') and nav strings
    are not descriptions. Detected by the tell-tale separator run or a
    leading 'Home' segment."""
    if text.count("/") >= 2:
        return True
    if re.match(r"^\s*home\s*/", text, re.IGNORECASE):
        return True
    if text.count(">") >= 2:  # 'Home > Programs > X'
        return True
    return False


def _looks_like_link_list(text: str) -> bool:
    """A sidebar/related-links block is a run of short proper-noun phrases
    separated by commas, with almost no connective prose. BC program pages
    render these as a <p> ('B.C. Agri-Business Planning Program, B.C. Land
    Matching Program, ...') right before the real description. Heuristic:
    many comma-separated fragments, few sentence-ending periods relative to
    commas, and a high proportion of Capitalized words."""
    commas = text.count(",")
    if commas < 2:
        return False
    # Sentence-ending periods (". " or end) -- prose has these; name-lists
    # mostly have periods only inside abbreviations like "B.C.".
    sentence_periods = len(re.findall(r"[a-z]\.(?:\s|$)", text))
    if sentence_periods >= 2:
        return False  # reads like real multi-sentence prose
    # Split on commas; if most fragments are short Title-Case phrases, it's
    # a list, not a sentence.
    fragments = [f.strip() for f in text.split(",") if f.strip()]
    if not fragments:
        return False
    titleish = sum(
        1 for f in fragments
        if f and len(f.split()) <= 8 and sum(w[:1].isupper() for w in f.split() if w) / max(len(f.split()), 1) >= 0.5
    )
    return titleish / len(fragments) >= 0.7


# Site-wide notices that sit above page content (maintenance windows,
# translation notes, cookie banners). saskatchewan.ca put a bilingual
# maintenance notice where four programs' descriptions should have been.
SITE_NOTICE = re.compile(
    r"scheduled maintenance|maintenance will take place|may be (temporarily|intermittently) unavailable|"
    r"entretien syst|professionally translated|have been translated|official translation|google\S* translate|"
    r"we use cookies|enable javascript|"
    # saskatchewan.ca machine-translation disclaimer
    r"software-based translation|translation should not be considered exact|"
    r"incorrect or offensive language|does not warrant the accuracy",
    re.IGNORECASE,
)


# Labelled metadata boxes from page templates (quebec.ca): "Secteurs
# d'activité : ...", "Types d'aide financière : ...", "Régions : ...".
PAGE_METADATA = re.compile(
    r"^(secteurs? d['’]activit|types? d['’]aide|r[ée]gions?\s*:|clienti?[eè]le\s*:|sectors?\s*:|regions?\s*:|types? of (aid|funding)\s*:)",
    re.IGNORECASE,
)


TITLE_ECHO_EXTRA_CHARS = 40


def _is_real_intro_paragraph(text: str, title: str) -> bool:
    """A real intro paragraph is reasonably long, isn't a breadcrumb, isn't
    a sidebar link-list, isn't a site-wide notice, and isn't just an echo of
    the page title."""
    if len(text) < MIN_INTRO_PARAGRAPH_CHARS:
        return False
    if SITE_NOTICE.search(text):
        return False
    if PAGE_METADATA.match(text):
        return False
    if CONTACT_PARAGRAPH.match(text) or HOW_TO_PARAGRAPH.search(text) or PROMO_PARAGRAPH.search(text):
        return False
    if DETAIL_LEAD_IN.match(text):
        return False
    if _looks_like_breadcrumb(text):
        return False
    if _looks_like_link_list(text):
        return False
    # Title echo: the paragraph is basically the title again (BC's bug).
    t_norm = re.sub(r"\s+", " ", text).strip().lower()
    title_norm = re.sub(r"\s+", " ", title).strip().lower()
    # A paragraph that names the program in a full sentence ("The Farm Water
    # Program helps producers...") is a real intro, not an echo.
    if title_norm and (t_norm == title_norm or t_norm in title_norm
                       or (title_norm in t_norm and len(t_norm) < len(title_norm) + TITLE_ECHO_EXTRA_CHARS)):
        return False
    # Needs a real sentence structure: a lowercase-word-then-period, i.e.
    # actual prose rather than a fragment list.
    if not re.search(r"[a-z]\.(?:\s|$)", text) and len(text.split()) < 12:
        return False
    return True


INTRO_LIST_MAX_ITEMS = 8


# Tags that end a paragraph's own text. html.parser nests everything after an
# unclosed <p> inside it (Manitoba's Food Safety page), so the "paragraph"
# held the whole page: every section, then the description again.
PARAGRAPH_STOP_TAGS = HEADING_TAGS + ("p", "div", "section", "ul", "ol", "table", "dl")


def _paragraph_text(paragraph) -> str:
    """The paragraph's text up to the first heading or block element nested
    inside it. For a well-formed <p> this is all of its text."""
    if paragraph.find(PARAGRAPH_STOP_TAGS) is None:
        return paragraph.get_text(" ", strip=True)
    parts: list[str] = []
    for child in paragraph.children:
        name = getattr(child, "name", None)
        if name in PARAGRAPH_STOP_TAGS:
            break
        if name is None:
            parts.append(str(child))
            continue
        if child.find(PARAGRAPH_STOP_TAGS) is not None:
            break
        parts.append(child.get_text(" ", strip=True))
    return " ".join(" ".join(parts).split())


def _with_following_list(paragraph, text: str) -> str:
    """A paragraph that introduces a list ("SARM will deliver the following
    programs to rural municipalities:") keeps the list's items, or the
    description ends on a colon with nothing after it."""
    if not text.rstrip().endswith(":"):
        return text
    nxt = paragraph.find_next_sibling()
    if nxt is None or nxt.name not in ("ul", "ol"):
        return text
    items = [li.get_text(" ", strip=True) for li in nxt.find_all("li", recursive=False)]
    items = [item for item in items if item][:INTRO_LIST_MAX_ITEMS]
    # Items often carry their own "; and" / "." endings.
    items = [re.sub(r"(;\s*(and|or|et|ou)?|[.,])\s*$", "", item, flags=re.IGNORECASE).strip() for item in items]
    items = [item for item in items if item]
    if not items:
        return text
    return text.rstrip() + " " + "; ".join(items) + "."


# Intake status at the top of quebec.ca program pages, and the English
# equivalents. True and worth keeping, but it does not describe the program.
INTAKE_NOTICE = re.compile(
    r"\b(d[ée]p[oô]ts? (des|de) (projets|demandes)|p[ée]riode d['’]inscription|date limite pour d[ée]poser|(projets|demandes) peuvent [eê]tre d[ée]pos[ée]s|"
    r"appel de projets|enveloppe budg[ée]taire .{0,80}[ée]puis[ée]e|aucune nouvelle demande|"
    r"[ée]puisement des cr[ée]dits|applications? (are|is) (now )?(open|closed|being accepted)|"
    r"intake (is|has) (now )?(open|closed)|intake for this (program|stream|funding stream) is (now )?(open|closed)|"
    r"accepting applications (until|through)|(budget|funding) (has been|is) (fully )?(exhausted|allocated|committed)|"
    r"no (new|further) applications|(is )?(now )?closed to (new )?applications|"
    r"(applications|funding) (are|is) no longer (being )?accepted|no longer accepting applications)\b",
    re.IGNORECASE,
)
MAX_INTAKE_NOTICES = 2
# Paragraphs that open the eligibility or expense details ("To be eligible,
# you must be a: farm ...") belong to those fields, not the description.
DETAIL_LEAD_IN = re.compile(
    r"^\s*(to be eligible|eligible (applicants|expenses|costs|activities)|applicants must|"
    r"the following (items|costs|expenses|activities) are eligible|"
    r"pour [eê]tre admissibles?|sont admissibles|les d[ée]penses admissibles)\b",
    re.IGNORECASE,
)
# Instructions for using the site or the application portal ("Download and
# review the Fund Terms and Conditions...", "For the best experience, please
# fill out the application on a laptop...").
HOW_TO_PARAGRAPH = re.compile(
    r"^\s*(download|click|watch|log ?in|sign ?in|go to)\b|\bfor the best experience\b",
    re.IGNORECASE,
)
# Site promotion that closes many program pages ("For the most up-to-date
# information ... subscribe to the Growing Manitoba Ag newsletter ... and
# follow us on X"). Never part of the description.
PROMO_PARAGRAPH = re.compile(
    r"\bsubscribe to (the|our)\b.{0,80}\bnewsletter\b|\bfollow us on (x|twitter|facebook|instagram|linkedin)\b|"
    r"\bplease ensure that you are checking back\b",
    re.IGNORECASE,
)
# Headings that open the other fields; the description never runs past one.
FIELD_SECTION_HEADING = re.compile(
    r"^(who (is|can be) eligible|eligib|eligible (applicants|expenses|costs|activities|projects)|"
    r"(cost[- ]share|program) funding|funding (available|amount|levels?)|financial assistance|"
    r"how (much|to apply)|admissibilit|d[ée]penses admissibles|aide financi[eè]re)",
    re.IGNORECASE,
)
# A paragraph that only says whom to contact.
CONTACT_PARAGRAPH = re.compile(
    r"^\s*(pour (toute question|toutes questions|plus d['’]information|obtenir de l['’]aide)|"
    r"for (more information|further information|questions|assistance)|if you have (any )?questions)\b",
    re.IGNORECASE,
)
# "(PDF 216 Ko)", "(PDF, 1.2 MB)": link annotations read as prose.
# quebec.ca footnote links: "Lire le contenu de la note numéro 1".
FOOTNOTE_LINK = re.compile(r"\s*lire le contenu de la note num[ée]ro\s*\d+", re.IGNORECASE)
FILE_SIZE_NOTE = re.compile(r"\s*\((pdf|docx?|xlsx?)[,\s\u00a0]+[\d.,\s\u00a0\u202f]+\s*(k[ob]|m[ob]|go|gb)\)", re.IGNORECASE)


# Separators between parts of a page <title>: "Province of Manitoba | Building Sector ..."
TITLE_PART_SPLIT_RE = re.compile(r"\s+[|\u2013\u2014-]\s+")
# Headings that are page furniture, never a program's name.
UTILITY_HEADING_RE = re.compile(
    r"^(apply( now| online)?|how to apply|contact( us)?|menu|search|news|related (links|programs)|"
    r"on this page|share( this page)?|sign in|log ?in)$",
    re.IGNORECASE,
)


def _normalized(text: str) -> str:
    return " ".join(text.split()).lower()


def main_heading(soup: BeautifulSoup):
    """The page's main heading: its <h1>, or None.

    Some sites put the site section in an <h1> above the program's own
    <h1> (Manitoba's SCAP pages: "Building Sector Capacity, Growth and
    Competitiveness", then "Capital Infrastructure and Investments"). That
    section heading is one part of the page <title> ("Province of Manitoba |
    Building Sector ..."), so an <h1> that is exactly a title part is skipped
    for the next <h1> that is not -- unless that one is page furniture
    ("Apply now"). Pages with one <h1> are unaffected."""
    h1s = [h for h in soup.find_all("h1") if h.get_text(strip=True)]
    if not h1s:
        return None
    if len(h1s) == 1 or soup.title is None:
        return h1s[0]
    parts = TITLE_PART_SPLIT_RE.split(soup.title.get_text(" ", strip=True))
    if len(parts) < 2:
        return h1s[0]
    title_parts = {_normalized(part) for part in parts}
    if _normalized(h1s[0].get_text(" ", strip=True)) not in title_parts:
        return h1s[0]
    for heading in h1s[1:]:
        text = _normalized(heading.get_text(" ", strip=True))
        if text in title_parts or UTILITY_HEADING_RE.match(text):
            continue
        return heading
    return h1s[0]


def extract_html_intro(soup: BeautifulSoup, max_paragraphs: int = 3) -> str:
    """First substantial descriptive paragraph(s) on the page.

    Skips breadcrumbs, nav strings, and paragraphs that merely echo the
    page title (the BC failure mode). Searches the whole page, not just the
    run immediately after the first heading, because BC program pages put a
    sidebar/breadcrumb block between the H1 and the real description.
    """
    headings = soup.find_all(HEADING_TAGS)
    # Start at the page's main heading (h1) when it has one: site-wide
    # notices, translation disclaimers and header blocks sit above it.
    page_heading = main_heading(soup)
    if page_heading is None and headings:
        page_heading = headings[0]
    title = ""
    if page_heading is not None:
        title = " ".join(page_heading.get_text(" ", strip=True).split())

    # First choice: substantial paragraphs after the main heading. Intake
    # notices ("Le dépôt des projets se fait en continu jusqu'au...", "The
    # budget is exhausted") are kept, but after the paragraphs that say what
    # the program is, and do not use up the paragraph allowance.
    candidates: list[str] = []
    notices: list[str] = []
    start = page_heading
    iterator = start.find_all_next() if start is not None else soup.find_all(True)
    for element in iterator:
        # Once the description has started, a heading that opens another
        # field ("Eligible Applicants", "Cost Share Funding") ends it.
        if candidates and element.name in HEADING_TAGS and element is not page_heading:
            if FIELD_SECTION_HEADING.search(" ".join(element.get_text(" ", strip=True).split())):
                break
        if element.name == "p":
            # Judge a lead-in ("FRWIP is designed to:") together with its
            # list: on its own it is too short to count as an intro.
            text = _with_following_list(element, " ".join(_paragraph_text(element).split()))
            text = FOOTNOTE_LINK.sub("", FILE_SIZE_NOTE.sub("", text)).strip()
            if _is_real_intro_paragraph(text, title):
                if INTAKE_NOTICE.search(text):
                    if len(notices) < MAX_INTAKE_NOTICES:
                        notices.append(text)
                    continue
                candidates.append(text)
                if len(candidates) >= max_paragraphs:
                    break
    if candidates:
        candidates += notices
    else:
        candidates = notices

    # Fallback: scan ALL paragraphs on the page (covers pages where the
    # description sits before/around the heading structure).
    if not candidates:
        for p in soup.find_all("p"):
            text = p.get_text(" ", strip=True)
            if _is_real_intro_paragraph(text, title):
                candidates.append(text)
                if len(candidates) >= max_paragraphs:
                    break

    return " ".join(candidates)


# ---------- PDF ----------

# A line that starts with a bullet glyph is a list item, never a heading.
BULLET_PREFIX = re.compile(r"^[•\-\*▪◦●○■□➢►–]\s*")
# Lines that are only a stray bullet glyph (pdfplumber often emits the "o"
# sub-bullet on its own line).
STRAY_BULLET = re.compile(r"^(o|•|▪|◦|●|○|■|□|-|–)$")
# Page numbers / "Page 3 of 7" footers.
PAGE_NUMBER = re.compile(r"^(page\s+)?\d{1,3}(\s+of\s+\d{1,3})?$", re.IGNORECASE)
# Table-of-contents entries: "Eligible Costs ........ 7" (dot leaders, or
# spaced dots, ending in a page number) and the "Table of Contents" heading.
# Left in, they become fake section headings and fake field text (BC guides).
# The page number may be split by a space ("..........1 0").
TOC_LINE = re.compile(r"(\.{4,}|\u2026{2,}|(\s\.){4,})\s*\d(\s?\d){0,2}\s*$")
TOC_HEADING = re.compile(r"^(table of )?contents$", re.IGNORECASE)
# Running footer that carries a page count: "Program Guide 2026-2027 - Page 3 of 20".
PAGE_FOOTER = re.compile(r"\bpage\s+\d{1,3}\s+of\s+\d{1,3}\s*$", re.IGNORECASE)
PAGE_FOOTER_MAX_CHARS = 150
# Spaced-out page labels used by some Alberta PDFs: "OFEP ver 25.04 | P a g e 3".
SPACED_PAGE_FOOTER = re.compile(r"\bp\s?a\s?g\s?e\s+\d{1,3}\s*$", re.IGNORECASE)
# Manitoba guides number pages before the label, with stray spaces inside
# it, sometimes after a version stamp: "3 | P a ge", "MD v04.0 6 | P age".
# pdfplumber can glue the label to the next line's text, so it is removed
# wherever it appears, not only as a whole line.
PIPE_PAGE_LABEL = re.compile(
    r"(?:\b[A-Z]{1,8}\s+v(?:er(?:sion)?)?\.?\s*\d+(?:\.\d+)+\s+)?\b\d{1,3}\s*\|\s*P\s?a\s?g\s?e\b",
    re.IGNORECASE,
)
# A line that is only a document version stamp, optionally with a short
# acronym: "Ver. 26.3.31", "ver.25.04.03", "Ver 2025.12", "OFEP ver 25.04".
VERSION_LINE = re.compile(r"^([A-Z]{2,8}\s+)?(ver(sion)?\.?|v)\s*\d+(\.\d+)+$", re.IGNORECASE)
# The same stamp glued to the end of a content line ("...systems ver.25.04.03").
TRAILING_VERSION = re.compile(r"\s+ver(sion)?\.?\s*\d+(\.\d+)+\s*$", re.IGNORECASE)
TERMINAL_PUNCT = (".", ",", ";", ":", "?", "!")


def _clean(line: str) -> str:
    # NFC: PDFs sometimes store accented letters as letter + combining mark.
    line = unicodedata.normalize("NFC", line)
    if "|" in line:
        line = " ".join(PIPE_PAGE_LABEL.sub(" ", line).split())
    return line.strip()


def _is_running_header_candidate(line: str) -> bool:
    """Running headers/footers are short title lines (the program name, the
    department name) repeated at the top or bottom of every page. Candidates
    are short, mostly letters, start with a capital, carry no terminal
    punctuation, no '$', and are not bullets or real section headings --
    so repeated table rows ("$30,000-$99,999 $5,000") are never stripped."""
    s = line.strip()
    if not s or len(s) > 80 or "$" in s:
        return False
    if BULLET_PREFIX.match(s) or s.endswith(TERMINAL_PUNCT):
        return False
    if _numbered_heading(s) or _known_heading(s):
        return False
    if len(s.split()) > 10 or not s[0].isupper():
        return False
    nonspace = sum(not c.isspace() for c in s)
    letters = sum(c.isalpha() for c in s)
    return nonspace > 0 and letters / nonspace >= 0.7


def _is_toc_or_page_mark(line: str) -> bool:
    """Table-of-contents line, TOC heading, page number, or a short running
    footer ending in "Page N of M"."""
    s = line.strip()
    if TOC_LINE.search(s) or TOC_HEADING.match(s) or PAGE_NUMBER.match(s) or VERSION_LINE.match(s):
        return True
    if len(s) <= PAGE_FOOTER_MAX_CHARS and SPACED_PAGE_FOOTER.search(s):
        return True
    if len(s) <= PAGE_FOOTER_MAX_CHARS and PAGE_FOOTER.search(s):
        return True
    return False


def strip_page_furniture(lines: list[str]) -> list[str]:
    """Remove page numbers, stray bullet glyphs and running headers before
    sectioning. Without this, a running header that falls mid-section is read
    as a new heading and silently truncates the section at the page break --
    the cause of fields ending mid-sentence ("...must be directly related to
    the execution of")."""
    counts = Counter(l.strip() for l in lines if _is_running_header_candidate(l))
    repeated = {l for l, c in counts.items() if c >= 2}
    out = []
    for l in lines:
        s = l.strip()
        if _is_toc_or_page_mark(s) or STRAY_BULLET.match(s) or s in repeated:
            continue
        out.append(TRAILING_VERSION.sub("", l))
    return out


def _append_body_line(body: list[str], line: str) -> None:
    """Rejoin lines that PDF text extraction wrapped mid-sentence: if the
    next line starts in lowercase and the previous line didn't finish a
    sentence, it's a continuation, not a new item."""
    if body and line[:1].islower() and not body[-1].rstrip().endswith((".", ":", ";", "!", "?")):
        body[-1] = body[-1].rstrip() + " " + line.strip()
    else:
        body.append(line)


NUMBERED_SENTENCE_LOWER_WORDS = 3


def _numbered_heading(line: str) -> str | None:
    """Return the normalized heading text if `line` is a numbered heading,
    else None."""
    m = NUMBERED_HEADING.match(line.strip())
    if m:
        number, title = m.group(1), m.group(2).strip()
    else:
        # Manitoba guides: "Section 3 - Cost Share Funding".
        m = SECTION_WORD_HEADING.match(line.strip())
        if not m:
            return None
        number, title = m.group(1) + ".", m.group(2).strip()
    # A real heading title is short and doesn't read like a sentence.
    if len(title.split()) > 12:
        return None
    if title.endswith((".", ",", ";")):
        return None
    # Several lower-case content words make it a numbered sentence ("2. To
    # access funding under the On-Farm Energy Efficiency"), not a heading
    # ("4.1.1. Eligible Activities", "3. Enhanced Pasture and Grassland
    # Health").
    lower_words = [w for w in re.findall(r"[^\W\d_][\w'’-]*", title)
                   if w[0].islower() and w.lower() not in HEADING_JOINING_WORDS]
    if len(lower_words) >= NUMBERED_SENTENCE_LOWER_WORDS:
        return None
    return f"{number} {title}"


def _known_heading(line: str) -> str | None:
    """Return the line if it exactly matches a known section title
    (case-insensitive, ignoring a trailing colon), else None."""
    normalized = fold(line.strip().rstrip(":").strip())
    if normalized in KNOWN_HEADINGS_FOLDED:
        return line.strip().rstrip(":")
    return None


HEADING_JOINING_WORDS = {"and", "of", "the", "for", "to", "in", "on", "or", "a", "an", "&",
                         "de", "du", "des", "et", "la", "le", "les", "pour", "aux"}


def _shape_heading(line: str) -> str | None:
    """Fuzzy fallback -- but stricter than v1. Only treats a line as a
    heading if it's short AND (ALL CAPS, or ends with ':', or is fully
    Title Case with <=6 words). Crucially, a line that ends without any
    heading-like shape is rejected, which stops ordinary sentences like
    'The following costs are eligible...' from being read as headings."""
    line = line.strip()
    if not line or len(line) > 70:
        return None
    # A bulleted line is a list item. Treating "• Registered Farms" as a
    # heading orphaned the real "Eligible Applicants" list in NS PDFs.
    if BULLET_PREFIX.match(line):
        return None
    if line.endswith((".", ",", ";", ")")):
        return None
    words = line.split()
    if not words or len(words) > 8:
        return None
    if line.isupper() and len(words) <= 8:
        return line
    # Fully Title Case, short: every alphabetic word capitalized. A trailing
    # colon is allowed on a Title Case heading, but a lowercase lead-in such
    # as "Farms must:" is body text, not a heading (it used to empty out the
    # "Program Criteria" section).
    core = line.rstrip(":").strip()
    alpha_words = [w for w in core.split() if w[:1].isalpha()]
    # Short joining words may stay lower case ("Eligibility and Program
    # Objectives", "Funding and Project Scope"), as long as the heading
    # starts with a capital and has at least two capitalised words.
    content = [w for w in alpha_words if w.lower() not in HEADING_JOINING_WORDS]
    if (alpha_words and alpha_words[0][:1].isupper() and len(content) >= 2
            and all(w[:1].isupper() for w in content) and len(alpha_words) <= 6):
        return core
    if alpha_words and all(w[:1].isupper() for w in alpha_words) and len(alpha_words) <= 6:
        return core
    return None


def _detect_heading(line: str, allow_shape: bool) -> str | None:
    """Unified detector, priority: numbered > known > (optional) shape."""
    return (
        _numbered_heading(line)
        or _known_heading(line)
        or (_shape_heading(line) if allow_shape else None)
    )


def _document_is_numbered(lines: list[str]) -> bool:
    """If a doc has several numbered headings, it's a numbered doc and we
    should NOT let the fuzzy shape heuristic fire (it only causes false
    positives in that case). NS docs have zero numbered headings, so they
    fall back to known+shape detection."""
    return sum(1 for l in lines if _numbered_heading(l)) >= 3


# A list item on the next line ("a) be a Processor", "ii. the applicant")
# starts in lower case too, but follows a real heading.
LIST_ITEM_START = re.compile(r"^\(?([a-z]|[ivx]+)[).]\s")


def _continues_as_sentence(lines: list[str], index: int) -> bool:
    """A numbered line whose next line carries on in lower case is a
    numbered sentence, not a heading: "2. To access funding under the
    On-Farm Energy Efficiency" / "Upgrades BMP the applicant must have..."
    is fine, but "1. Have an approved ... Plan" / "completed in the 4th
    edition ..." is the wrapped first line of a numbered condition."""
    if index + 1 >= len(lines):
        return False
    nxt = lines[index + 1].strip()
    if not nxt or LIST_ITEM_START.match(nxt):
        return False
    return nxt[0].islower()


def extract_pdf_sections(text: str) -> list[dict]:
    lines = strip_page_furniture([c for c in (_clean(l) for l in text.splitlines()) if c])
    allow_shape = not _document_is_numbered(lines)

    sections = []
    current_heading = None
    current_major = True
    current_body: list[str] = []

    for index, line in enumerate(lines):
        heading = _detect_heading(line, allow_shape=allow_shape)
        if heading and _numbered_heading(line) and _continues_as_sentence(lines, index):
            heading = None
        if heading is not None:
            if current_heading is not None:
                sections.append({"heading": current_heading, "body": "\n".join(current_body), "major": current_major})
            current_heading = heading
            # "major" = a numbered or known heading. Shape-only headings are
            # often sub-headings (expense categories like "Feeding"), which
            # match_section_with_children folds back into their parent.
            current_major = bool(_numbered_heading(line) or _known_heading(line))
            current_body = []
        else:
            _append_body_line(current_body, line)

    if current_heading is not None:
        sections.append({"heading": current_heading, "body": "\n".join(current_body), "major": current_major})

    return sections


BOILERPLATE_TITLE = re.compile(
    r"^(sustainable canadian|agricultural partnership|competitive\b|ontario\b|canada\b|"
    r"nova scotia\b|new brunswick|british columbia|prince edward|page \d+|\d{4}[-\u2013]\d{2,4}$|"
    # cover-page security markings and revision lines (NS Drought Initiative)
    r"unclassified|non classifi|protected [ab]\b|version \d|"
    # ministry name lines on BC guide covers ("B.C. MINISTRY OF AGRICULTURE AND FOOD")
    r"(b\.\s?c\.\s+)?ministry of\b|"
    # department masthead lines on NL covers (English and French)
    r"government of\b|gouvernement d|department of\b|minist[eè]re d)",
    re.IGNORECASE,
)

# Trailing cover-page words that are not part of the program's name. Case-
# sensitive on purpose: "PROGRAM GUIDELINES" is cover noise, but the word
# "Program" in "...Nova Scotia Program Guidelines" belongs to the name.
TITLE_SUFFIX_NOISE = re.compile(
    r"(\s+PROGRAM GUIDELINES|\s+GUIDELINES|\s+Guidelines|\s+\d{4}\s*[-\u2013]\s*\d{2,4})+\s*$"
)
MONTH_YEAR_LINE = re.compile(
    r"^(january|february|march|april|may|june|july|august|september|october|november|december)\s+\d{4}\b",
    re.IGNORECASE,
)
TITLE_END_HEADING = re.compile(
    r"^(program\s+)?(overview|purpose|background|introduction|objectives?|key dates|"
    r"program goal|description|about( the program)?|summary)$",
    re.IGNORECASE,
)
PROGRAM_GUIDE_SUFFIX = re.compile(r"\bProgram\s+Guide(book)?$", re.IGNORECASE)
# A cover line that is only "Guidelines" ends the title block.
GUIDELINES_LINE = re.compile(r"^(program\s+)?guidelines$", re.IGNORECASE)


def _is_title_stop(line: str) -> bool:
    """A line that signals the title block has ended: a numbered heading, a
    known heading, an interpretation/see-section note, or a sentence."""
    if _numbered_heading(line) or _known_heading(line):
        return True
    if re.match(r"^(for interpretation|see section|for more)", line, re.IGNORECASE):
        return True
    if line.endswith((".", ":")) and len(line.split()) > 6:
        return True
    # A long prose line (e.g. "The Sustainable Canadian Agricultural
    # Partnership is a 5-year, $3.5-billion investment...") is body text,
    # not a title, even when it wraps without a closing period.
    if len(line.split()) > 12:
        return True
    return False


def extract_pdf_title(text: str) -> str:
    """Find the real program title, skipping running-header/logo boilerplate
    ('Sustainable Canadian Agricultural Partnership', province name, tag
    lines, year ranges). Stitches title lines that wrap, but stops at the
    first heading/sentence/see-section marker."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    # Drop TOC entries and page marks only. Repeated lines are NOT removed
    # here: the program title is often repeated as a running header.
    lines = [l for l in lines if not _is_toc_or_page_mark(l)]

    # Case 1: a SCHEDULE title (Ontario). Stitch consecutive SCHEDULE lines
    # until a stop marker.
    title_parts = []
    for line in lines[:14]:
        if line.upper().startswith("SCHEDULE") or title_parts:
            if _is_title_stop(line):
                break
            title_parts.append(line)
    if title_parts:
        return " ".join(title_parts).strip()

    # Case 2: a plain title block (Nova Scotia). Stitch the leading
    # non-boilerplate lines until we hit the first real heading/sentence.
    # NS PDFs repeat the program name on the cover then again as a running
    # header; take the longest stitched run from the top.
    for line in lines[:10]:
        if BOILERPLATE_TITLE.match(line):
            continue
        if _is_title_stop(line):
            break
        # NS covers print "<Title>" then "Guidelines" then the running
        # header; stopping here avoids stitching in a reworded repeat.
        if title_parts and GUIDELINES_LINE.match(line):
            break
        # A wrapped prose sentence ("The Sustainable Canadian Agricultural
        # Partnership is a 5-year...") arrives as short lines, so the word-
        # count stop misses it; a title never continues with "The ...".
        if title_parts and re.match(r"^the\b", line, re.IGNORECASE):
            break
        # A cover date ("April 2026") or a dated subtitle ("2026-27 Program
        # Guide") ends the title block.
        if title_parts and (MONTH_YEAR_LINE.match(line) or re.match(r"^\d{4}\s*[-\u2013]\s*\d{2,4}\b", line)):
            break
        # A first body heading ("Program Overview", "Key Dates") ends it too.
        if title_parts and TITLE_END_HEADING.match(line):
            break
        title_parts.append(line)
        # "<Name> Program Guidelines" on one line ends the title; anything
        # after it is a reworded repeat or the framework paragraph.
        if re.search(r"\bguidelines$", line, re.IGNORECASE):
            break
        # Stop as soon as we have a plausible multi-word title and the next
        # line looks like a heading or repeats the program name.
    if title_parts:
        stitched = " ".join(title_parts).strip()
        # NS cover pages repeat the program name (cover title + "Guidelines"
        # + running header). Detect the repeated program-name span and keep
        # one clean copy, preferring the form WITHOUT a trailing "Guidelines".
        stitched = _collapse_repeated_title(stitched)
        # Drop trailing "Guidelines" / "PROGRAM GUIDELINES" / "2025-2026".
        stitched = TITLE_SUFFIX_NOISE.sub("", stitched).strip()
        # "<Name> Program Guide" is the document, "<Name> Program" the program.
        stitched = PROGRAM_GUIDE_SUFFIX.sub("Program", stitched).strip()
        return stitched

    return lines[0] if lines else ""


def _collapse_repeated_title(stitched: str) -> str:
    """'Limestone Trucking Assistance Program Guidelines Limestone Trucking
    Assistance Program' -> 'Limestone Trucking Assistance Program'."""
    words = stitched.split()
    n = len(words)
    # Find the longest prefix that recurs later in the string.
    for size in range(n // 2, 1, -1):
        prefix = " ".join(words[:size]).lower().rstrip(" guidelines").strip()
        rest = " ".join(words[size:]).lower()
        if prefix and prefix in rest:
            return " ".join(words[:size]).strip().removesuffix(" Guidelines").strip()
    # No repeat; just drop a trailing "Guidelines" for cleanliness.
    return stitched.removesuffix(" Guidelines").strip()


def _trim_to_sentence(text: str, max_chars: int) -> str:
    """Cut at the last sentence end before max_chars instead of mid-word.
    The old hard slice produced descriptions ending "...as well as"."""
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    end = max(cut.rfind(". "), cut.rfind(".\n"))
    return cut[: end + 1] if end > 0 else cut.rsplit(" ", 1)[0]


def pdf_preamble_lines(text: str) -> list[str]:
    """The body lines before the PDF's first heading. Single-program guides
    (NL's RALP) put the program's objective, funding rule and eligibility
    there, ahead of numbered sections that each cover one practice."""
    lines = strip_page_furniture([c for c in (_clean(l) for l in text.splitlines()) if c])
    allow_shape = not _document_is_numbered(lines)
    out = []
    for line in lines:
        if _detect_heading(line, allow_shape=allow_shape) is not None:
            break
        out.append(line)
    return out


# "The objective of the Resilient Agricultural Landscape Program (RALP) is
# to ...": the sentence a guide uses to say what the program is for.
OBJECTIVE_SENTENCE = re.compile(
    r"\b(the\s+)?(objective|purpose|goal|aim|intent)\s+of\s+(the\s+)?[^.]{0,120}?"
    r"\b(program|programme|initiative|fund)\b[^.]{0,40}?\s+(is|are)\s+to\b|"
    r"\b(l['’]objectif|le but)\s+d[eu]\s+[^.]{0,120}?\bprogramme\b",
    re.IGNORECASE,
)
LEAD_IN_BULLET = re.compile(r"^[^\w\s$(\"'“]\s*")


def preamble_objective(lines: list[str], max_chars: int = 600) -> str:
    joined = re.sub(r"\s+", " ", " ".join(lines))
    match = OBJECTIVE_SENTENCE.search(joined)
    if not match:
        return ""
    return _trim_to_sentence(joined[match.start():], max_chars)


def preamble_lead_in_block(lines: list[str], lead_in: re.Pattern, max_items: int = 8) -> str:
    """A lead-in line matching `lead_in` and ending in ":" ("In order to be
    eligible, BMP activities must be:"), with the bullet items after it.
    Wrapped item lines are joined to their item."""
    for i, line in enumerate(lines):
        if not (lead_in.search(line) and line.rstrip().endswith(":")):
            continue
        items: list[str] = []
        for nxt in lines[i + 1:]:
            if LEAD_IN_BULLET.match(nxt):
                items.append(LEAD_IN_BULLET.sub("", nxt).strip())
                if len(items) > max_items:
                    break
            elif items and nxt[:1].islower():
                items[-1] += " " + nxt.strip()
            else:
                break
        if items:
            return line.strip() + "\n" + "\n".join(items[:max_items])
    return ""


def extract_pdf_intro(text: str, max_chars: int = 500) -> str:
    """First real body paragraph -- the text under the first content
    heading (Purpose/Objective/Overview), or failing that, the first
    substantive non-heading line after the title block."""
    sections = extract_pdf_sections(text)
    for s in sections:
        h = s["heading"].lower()
        if any(k in fold(h) for k in ("purpose", "objective", "overview", "description", "about",
                                      "background", "introduction", "program goal", "summary",
                                      "objectif", "but du programme", "presentation")):
            if s["body"]:
                return _trim_to_sentence(s["body"], max_chars)

    # Fallback: first body block of the first section that has one.
    for s in sections:
        if s["body"] and len(s["body"]) > 60:
            return _trim_to_sentence(s["body"], max_chars)
    return ""


# ---------- shared ----------

def match_section(
    sections: list[dict],
    keywords: list[str],
    exclude: list[str] | None = None,
    include_heading: bool = False,
) -> str:
    """Concatenate the body of every section whose heading matches any
    `keywords` (case-insensitive substring) and matches NONE of `exclude`.

    `exclude` is what lets "Eligible Expenses" match while "Ineligible
    Expenses" / "Ineligible Costs" do not, even though the latter contain
    the former as substrings.

    `include_heading` prepends the heading text to each body -- useful when
    the heading itself carries meaning (e.g. an all-caps 'ELIGIBLE
    ACTIVITIES' whose list items are the real content) or when a section
    body is empty because the list was captured as a sub-heading run.
    """
    exclude = [fold(e) for e in (exclude or [])]
    out = []
    for s in sections:
        heading_lower = fold(s["heading"])
        if not any(fold(kw) in heading_lower for kw in keywords):
            continue
        if any(ex in heading_lower for ex in exclude):
            continue
        if not s["body"]:
            continue
        out.append(f"{s['heading']}\n{s['body']}" if include_heading else s["body"])
    return "\n".join(out)


# Shape-detected headings containing these words are top-level sections
# (not sub-categories), so child absorption stops at them.
MAJOR_HEADING_HINTS = (
    "application", "approval", "claim", "authority", "contact", "intake",
    "deadline", "reporting", "requirement", "priorit", "stacking", "ineligible", "objective",
    "overview", "criteria", "eligibility", "eligible applicant", "funding",
    "financial", "expense", "appendix", "definitions", "important dates",
    # closing sections of NB guides, absorbed into expenses otherwise
    "administrative guideline", "how to apply", "other requirements", "regional collaboration",
    # French
    "admissib", "demande", "depot", "aide financ", "depense", "objectif", "contact",
    "renseignement", "annexe", "versement", "reddition",
)
MAX_CHILD_SECTIONS = 15
MAX_CHILD_CHARS = 5000


def match_section_with_children(
    sections: list[dict],
    keywords: list[str],
    exclude: list[str] | None = None,
) -> str:
    """Like match_section, but a matched section also absorbs the shape-only
    sub-headings that follow it ("Feeding", "Hive Relocation", "Level 1")
    together with their bodies, up to the next major heading.

    Without this, a list such as "The following items are eligible:" followed
    by category labels is cut at the first label, leaving only the lead-in.
    HTML sections carry no "major" key and are treated as major, so the HTML
    path is unaffected."""
    exclude = [fold(e) for e in (exclude or [])]
    kws = [fold(k) for k in keywords]
    out = []
    for i, s in enumerate(sections):
        hl = fold(s["heading"])
        if not any(k in hl for k in kws) or any(ex in hl for ex in exclude):
            continue
        parts = [s["body"]] if s["body"] else []
        size = len(s["body"])
        # A body that is only a lead-in ("The following items are eligible
        # ...:") continues into the next block even when that block's label
        # repeats a keyword -- a table's column header such as "Expense
        # Category Types of Eligible Expense" (NS Research and Innovation).
        lead_in = s["body"].rstrip().endswith(":")
        for n, nxt in enumerate(sections[i + 1 : i + 1 + MAX_CHILD_SECTIONS]):
            nl = fold(nxt["heading"])
            continues_lead_in = lead_in and n == 0
            if nxt.get("major", True):
                break
            if any(h in nl for h in MAJOR_HEADING_HINTS) and not continues_lead_in:
                break
            if any(ex in nl for ex in exclude):
                break
            if any(k in nl for k in kws) and not continues_lead_in:
                break
            block = f"{nxt['heading']}\n{nxt['body']}".strip()
            if size + len(block) > MAX_CHILD_CHARS:
                break
            parts.append(block)
            size += len(block)
        if parts:
            out.append("\n".join(parts))
    return "\n".join(out)