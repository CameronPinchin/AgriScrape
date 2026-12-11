"""
field_extractor.py  (v2 -- structure-aware + QA)

Pure rule-based extraction of the target fields -- no LLM. Uses the v2
structure-aware section_extractor (numbered headings > known headings >
shape fallback) and adds:

  - a smarter title for PDFs (skips logo/running-header boilerplate),
  - exclusion-aware matching so "Eligible Expenses" isn't shadowed by
    "Ineligible Expenses",
  - empty-body absorption: if a matched heading's body is empty because
    the real content sits under an immediately-following sub-heading, pull
    that following section's body in,
  - a QA layer (quality_flags) that marks fields that look like GARBAGE
    (form boilerplate, bare numbers, header-without-body) instead of
    silently trusting them -- because the old confidence score counted
    filled fields without checking whether they were meaningful.
"""

from __future__ import annotations

import re

from bs4 import BeautifulSoup

from extraction.fetcher import FetchedDocument
from common.discovery_filters import looks_like_blocked_page, looks_like_dead_page
from extraction.section_extractor import (
    extract_html_intro,
    extract_html_sections,
    extract_pdf_intro,
    extract_pdf_sections,
    extract_pdf_title,
    pdf_preamble_lines,
    preamble_lead_in_block,
    preamble_objective,
    match_section,
    match_section_with_children,
    main_heading,
)

FIELD_KEYWORDS = {
    "eligibility_requirements": [
        "eligibility", "eligible applicant", "who can apply", "who is eligible",
        "applicant must", "eligible recipients", "who qualifies", "eligible participants",
        "program criteria", "applicant eligibility",
        # BC guides: "Eligible organizations" / "Eligible organisations"
        "eligible organization", "eligible organisation",
        # French (matched accent-insensitively)
        "admissibilite", "clientele admissible", "clientele visee", "beneficiaires admissibles",
        "demandeurs admissibles", "qui peut", "entreprises admissibles", "organismes admissibles",
    ],
    "financial_assistance": [
        "funding", "financial assistance", "cost-share", "cost share",
        "maximum funding", "funding amount", "how much funding", "funding available",
        "grant amount", "contribution", "financial support", "program funding",
        "aide financiere", "montant de l'aide", "taux d'aide", "financement", "aide maximale",
        # in-kind programs: "Equipment Booking and Rates"
        "and rates", "rental rates", "lease rates", "tarifs",
    ],
    "eligible_expenses": [
        "eligible expenses", "eligible costs", "eligible activities",
        "eligible items", "eligible project costs",
        "depenses admissibles", "couts admissibles", "frais admissibles", "projets admissibles",
        "activites admissibles",
    ],
}

# Headings that must NOT satisfy the positive fields above.
FIELD_EXCLUDE = {
    "eligible_expenses": ["ineligible", "non admissible", "inadmissible"],
    # Stacking limits cap government funding from ALL sources; they do not
    # say what this program pays (NL PAAP's "Stacking of Government Funding").
    "financial_assistance": ["stacking", "cumul"],
    # "Additional Expense Eligibility Requirements" contains the word
    # "eligibility" but describes which EXPENSES qualify (in NS it holds the
    # supplier/invoice rule), not who can apply.
    "eligibility_requirements": ["ineligible", "expense", "representation", "warrant",
                                 "non admissible", "inadmissible", "depense", "cout", "projet"],
}

# "$50,000" and the French "50 000 $" / "50 000,00 $" (spaces may be
# non-breaking).
MONEY_PATTERN = re.compile(
    r"(?:up to\s+)?\$[\d,]+(?:\.\d{2})?|\b\d{1,3}(?:[ \u00a0\u202f]\d{3})*(?:,\d{2})?[ \u00a0\u202f]?\$",
    re.IGNORECASE,
)
PERCENT_PATTERN = re.compile(r"\b\d{1,3}\s?%")
YEAR_RANGE_PATTERN = re.compile(r"\b20\d{2}\s*[-\u2013/]\s*(?:20)?\d{2}\b")
YEAR_SINGLE_PATTERN = re.compile(r"\b20\d{2}\b")
ONGOING_PATTERN = re.compile(r"\b(ongoing|continuous intake|no deadline|accepted year[- ]round|en continu|en tout temps)\b", re.IGNORECASE)

FIELDS = ["program_name", "description", "year", "eligibility_requirements", "financial_assistance", "eligible_expenses"]

GENERIC_TITLES = {
    "programs", "program", "home", "funding", "grants", "initiatives",
    "our programs", "funding opportunities", "programs and services",
    "sustainable canadian", "agricultural partnership",
    # Page-section titles from multi-page program sites (agricorp.com:
    # .../growing-future-opportunities-initiative/Pages/Overview.aspx).
    "overview", "program overview", "about", "about the program", "details",
    "program details", "introduction", "eligibility", "how to apply", "apply",
    "apercu", "aperçu", "accueil", "admissibilite", "admissibilité",
}

# Signals that an extracted value is GARBAGE, not real content. Used by the
# QA layer to flag fields the old confidence score would have trusted.
FORM_BOILERPLATE = re.compile(
    r"(section \d+:|contact information|print or type|je préfère|"
    r"regional office|telephone:|toll free:|email:|mailing address|"
    r"claim form|application form\b)",
    re.IGNORECASE,
)

# The NS "associated supplier/service provider" invoice rule. It is a real
# program rule, but on its own it says nothing about who may apply.
SUPPLIER_RULE = re.compile(
    r"program funding will only be offered on transactions.*?reimbursement\.?",
    re.IGNORECASE | re.DOTALL,
)

# "see Appendix A", "Schedule B": a letter label, not the article "a".
LETTER_LABEL_END = re.compile(
    r"\b(appendix|appendices|schedule|annex|annexe|part|section|table|figure|stream|phase|option|tier)\s+[a-z]\s*$",
    re.IGNORECASE,
)


def _dangling(text: str) -> bool:
    """Ends in a function word, so it was cut off mid-sentence."""
    if LETTER_LABEL_END.search(text):
        return False
    return bool(DANGLING_END.search(text))


# A field ending in a function word was cut off mid-sentence.
DANGLING_END = re.compile(
    r"\b(of|to|the|a|an|and|or|for|with|in|by|be|as|at|from|that|which|is|are|"
    r"including|per|than|following|"
    # French
    r"de|du|des|la|le|les|et|ou|pour|à|aux|par|sur|avec|dont|que|qui|selon|suivants?|suivantes?)\s*$",
    re.IGNORECASE,
)


def _is_generic_title(name: str) -> bool:
    return name.strip().lower() in GENERIC_TITLES


# Fallback name for a page whose own title is generic ("Overview"): the
# program the opening text names ("...interest in the Growing Future
# Opportunities Initiative."), else the most specific URL path segment.
NAMED_PROGRAM_IN_TEXT = re.compile(
    r"\b((?:[A-Z][\w'’&-]*\s+){1,8}(?:Program|Programme|Initiative|Fund|Grant|Incentive))\b"
)
URL_GENERIC_SEGMENT = re.compile(
    r"^(pages?|overview|index|default|home|en|fr|en-ca|fr-ca|programs?|programmes?|services?|"
    r"funding|grants?|details?|eligibility|apply|about)$",
    re.IGNORECASE,
)


def name_for_generic_page(name: str, description: str, url: str) -> str:
    """Return a usable program name when `name` is empty or generic;
    otherwise return `name` unchanged."""
    if name and not _is_generic_title(name):
        return name
    match = NAMED_PROGRAM_IN_TEXT.search(description or "")
    if match:
        found = re.sub(r"^(The|This|Our|A|An)\s+", "", match.group(1).strip())
        if len(found.split()) >= 2:
            return found
    from urllib.parse import unquote, urlparse
    segments = [seg for seg in urlparse(url or "").path.split("/") if seg]
    for seg in reversed(segments):
        stem = unquote(seg).rsplit(".", 1)[0] if "." in seg else unquote(seg)
        if URL_GENERIC_SEGMENT.match(stem) or not re.search(r"[a-z]", stem, re.IGNORECASE):
            continue
        words = re.split(r"[-_\s]+", stem)
        if len(words) >= 2:
            return " ".join(w.capitalize() for w in words if w)
    return name


def fields_from_listing_card(title: str, blurb: str) -> dict:
    """Fields for a program known only from its card on a listing page:
    the card text is the description, and any funding sentence in it is
    the financial assistance. Eligibility and expenses stay empty."""
    blurb = " ".join(str(blurb or "").split())
    return {
        "program_name": clean_program_name(title),
        "description": blurb,
        "year": _year_fallback(blurb),
        "eligibility_requirements": "",
        "financial_assistance": _financial_fallback(blurb) if blurb else "",
        "eligible_expenses": "",
        "_source": "html",
    }


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen = set()
    out = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


# Words that make a sentence with a $/% amount about FUNDING, rather than
# e.g. a sign costing $300 or a framework worth $3.5 billion.
FUNDING_CUE = re.compile(
    r"\b(fund(s|ed|ing)?|maximum|up to|cost[- ]?share[d]?|of eligible|compensat\w*|grant|rebate|"
    r"subsid\w*|reimburs\w*|cover(s|ed|ing)?|receive|payment|paid|scholarships?|awards?|awarded|bursar(y|ies)|prizes?|"
    r"aide financi[eè]re|jusqu[’']?à|subventions?|rembours\w*|taux d[’']aide|financement|admissibles|"
    r"par (projet|entreprise|exploitation|année|demandeur)|"
    r"per (day|hour|week|applicant|"
    r"application|practice|student|project|farm|year)|contribut\w*|support of|"
    # In-kind programs state prices, not grants: "sold to eligible
    # applicants for $2.00 per tray", "Cost to farmers: $25/tonne".
    r"sold|cost to (farmers|producers|applicants|participants)|"
    r"per (tray|tonne|ton|acre|hectare|head|unit|plant|seedling|bag|bale|kg|lb)|"
    r"/\s?(tonne|ton|acre|hour|hr|day|head|tray|unit|ha)|"
    r"(rental|lease|leasing|hourly|daily) (rate|fee)s?|prix|tarifs?|frais)\b",
    re.IGNORECASE,
)
FRAMEWORK_SCALE = re.compile(r"\bbillion\b", re.IGNORECASE)
# Billions only: "up to $1 million per project" is real program funding.
SCALED_AMOUNT = re.compile(r"\$\s?[\d.,]+\s*[-\s]?\s*billion\b", re.IGNORECASE)
FALLBACK_MAX_SENTENCES = 3
FALLBACK_MAX_CHARS = 600


def _financial_fallback(text: str) -> str:
    """No funding section was found. Prefer the SENTENCES that state an
    amount in a funding context ("...to a maximum total funding amount of
    $25,000 per practice..."), which keep their meaning. Only if there are
    none, fall back to the bare amounts (flagged as such by quality_flags)."""
    # Remove framework-scale amounts first, even when a PDF line break
    # separates the number from its unit ("$1\nbillion" would otherwise
    # leave a bare "$1" that looks like program funding).
    text = SCALED_AMOUNT.sub(" ", text or "")
    # Rejoin lines that PDF text extraction wrapped mid-sentence (the next
    # line starts in lower case or with a digit), so a sentence is not cut
    # into fragments like "...pour les projets déposés par les".
    text = re.sub(r"(?<![.!?:;])\n(?=[a-zà-ÿ0-9(])", " ", text)
    sentences = re.split(r"(?<=[.!?;])\s+|\n+", text)
    picked: list[str] = []
    seen: set[str] = set()
    size = 0
    for sentence in sentences:
        sentence = " ".join(sentence.split())
        if not sentence or sentence.lower() in seen:
            continue
        has_amount = MONEY_PATTERN.search(sentence) or PERCENT_PATTERN.search(sentence)
        if not has_amount or not FUNDING_CUE.search(sentence):
            continue
        # "...a five-year, $3.5-billion investment by Canada's governments"
        # describes the framework, not what this program pays.
        if FRAMEWORK_SCALE.search(sentence):
            continue
        # A sentence ending in ":" introduces a list or table (often one the
        # text extraction could not capture), so it states no funding itself.
        if sentence.rstrip().endswith(":"):
            continue
        if size + len(sentence) > FALLBACK_MAX_CHARS and picked:
            break
        picked.append(sentence)
        seen.add(sentence.lower())
        size += len(sentence)
        if len(picked) >= FALLBACK_MAX_SENTENCES:
            break
    if picked:
        return " ".join(picked)
    # Bare amounts as a last resort -- but never from framework-scale
    # sentences ("$3.5-billion" would otherwise come back as "$3").
    program_text = " ".join(x for x in sentences if not FRAMEWORK_SCALE.search(x or ""))
    combined = _dedupe_preserve_order(MONEY_PATTERN.findall(program_text) + PERCENT_PATTERN.findall(program_text))
    return "; ".join(combined[:6])


def _year_fallback(text: str) -> str:
    if ONGOING_PATTERN.search(text):
        return "Ongoing"
    range_match = YEAR_RANGE_PATTERN.search(text)
    if range_match:
        return range_match.group(0)
    single_matches = YEAR_SINGLE_PATTERN.findall(text)
    if single_matches:
        counts: dict[str, int] = {}
        for y in single_matches:
            counts[y] = counts.get(y, 0) + 1
        best_year = max(counts.items(), key=lambda kv: (kv[1], -single_matches.index(kv[0])))[0]
        return best_year
    return ""


def _match_with_absorption(sections: list[dict], field: str) -> str:
    """match_section, but if a matched heading has an empty body (because
    the real content is under an immediately-following sub-heading), absorb
    the next section's body. Handles the NS pattern where 'Eligible
    Expenses' is followed by 'The following items are eligible...'."""
    keywords = FIELD_KEYWORDS[field]
    exclude = FIELD_EXCLUDE.get(field, [])

    direct = match_section(sections, keywords, exclude=exclude)
    if direct.strip():
        return direct

    # No non-empty body matched -- try absorbing the following section for
    # any heading that matched but had an empty body.
    for i, s in enumerate(sections):
        hl = s["heading"].lower()
        if any(kw.lower() in hl for kw in keywords) and not any(ex in hl for ex in exclude):
            absorbed = []
            for nxt in sections[i + 1 : i + 3]:
                if any(ex in nxt["heading"].lower() for ex in exclude):
                    break
                block = f"{nxt['heading']}\n{nxt['body']}".strip()
                if block:
                    absorbed.append(block)
            if absorbed:
                return "\n".join(absorbed)
    return ""


# Trailing site name on a page title: "Water Program | Alberta.ca",
# "... - ontario.ca", "... | Government of Saskatchewan". Any domain, so a new
# province doesn't need its site added to a list.
SITE_NAME_SUFFIX = re.compile(
    r"\s*[|\u2013\u2014-]\s*(?:(?:www\.)?[\w-]+(?:\.[\w-]+)*\.(?:ca|com|org|net|gov)|government of [\w .'-]+|gouvernement du [\w .'-]+)\s*$",
    re.IGNORECASE,
)
# Document version stamp at the start of a cover title: "Ver. 26.3.31 ...",
# "ver.25.04.03 ...", "Version 3 ...".
VERSION_PREFIX = re.compile(r"^\s*ver(?:sion)?\.?\s*\d+(?:\.\d+)*\s*[-:\u2013]?\s*", re.IGNORECASE)
# Document-type words in front of the program's name on a PDF cover:
# "Request for Proposal (RFP) Guidance Resilient Agricultural Landscape
# Program", "Program Guidelines: ...", "Guide du programme ...". Only
# stripped when a program word is still left after it.
DOCUMENT_PREFIX = re.compile(
    r"^\s*(?:request for proposals?(?:\s*\(rfps?\))?(?:\s+guidance)?|"
    r"(?:program(?:me)?\s+)?guidelines?(?:\s+for(?:\s+the)?)?|"
    r"application\s+guide(?:\s+for(?:\s+the)?)?|guide\s+du\s+programme)\s*[:\u2013\u2014-]?\s+",
    re.IGNORECASE,
)
# "... Program Program Guide Newfoundland and Labrador": the document type
# (and anything after it) following the program's name on a cover.
DOCUMENT_SUFFIX = re.compile(
    r"\s+(?:program(?:me)?\s+guide(?:lines)?|guidelines|application\s+guide|guide\s+du\s+programme)\b.*$",
    re.IGNORECASE,
)
PROGRAM_DESCRIPTION_HEADING = re.compile(r"\s+Program\s+Description\s*/.*$", re.IGNORECASE)
NAME_PROGRAM_WORD = re.compile(r"\b(program|programme|initiative|fund|grant|incentive|volet|aide)\b", re.IGNORECASE)


def clean_program_name(name: str) -> str:
    """Remove site-name suffixes and version stamps from a program name."""
    text = " ".join(str(name or "").split())
    previous = None
    while previous != text:
        previous = text
        text = SITE_NAME_SUFFIX.sub("", text).strip()
        text = VERSION_PREFIX.sub("", text).strip()
        stripped = DOCUMENT_PREFIX.sub("", text).strip()
        if stripped != text and NAME_PROGRAM_WORD.search(stripped):
            text = stripped
        # NB guides: the cover title runs into the first heading,
        # "Program Description/Objectives" ("Beneficial Management Practices
        # Program Description/", "... Program Description/Objectives To ...").
        text = PROGRAM_DESCRIPTION_HEADING.sub(" Program", text).strip()
        stripped = DOCUMENT_SUFFIX.sub("", text).strip()
        if stripped != text and NAME_PROGRAM_WORD.search(stripped):
            text = stripped
        # After the suffix step, so "X Program Program Guide ..." still
        # loses "Program Guide ..." first.
        text = re.sub(r"\b(Program|Programme)\s+\1\b", r"\1", text)
    return _uncap_name(text)


NAME_SMALL_WORDS = {"of", "and", "for", "the", "in", "to", "on", "a", "an", "or", "with", "de", "du", "des", "la", "le", "les", "et", "pour"}


def _uncap_name(text: str) -> str:
    """An all-capitals cover title ("THE GROWING FUTURE OPPORTUNITIES
    INITIATIVE") in title case, without a leading "The". Acronyms in
    brackets ("(RALP)") stay in capitals."""
    letters = [c for c in text if c.isalpha()]
    if len(text.split()) < 2 or not letters or not all(c.isupper() for c in letters):
        return text
    words = []
    for i, word in enumerate(text.split()):
        if word.startswith("(") and word.endswith(")"):
            words.append(word)
        elif i > 0 and word.lower() in NAME_SMALL_WORDS:
            words.append(word.lower())
        else:
            words.append(word.capitalize())
    result = " ".join(words)
    return re.sub(r"^The\s+(?=\S+\s)", "", result)


# The other-language link at the top of a page ("Version française",
# "English version") is read as the first words of the intro.
LANGUAGE_TOGGLE_PREFIX = re.compile(
    r"^\s*(?:version\s+fran[cç]aise|version\s+anglaise|english\s+version|en\s+fran[cç]ais|in\s+english)\b[\s.:|-]*",
    re.IGNORECASE,
)


META_DESCRIPTION_MIN_CHARS = 40


def _meta_description(soup: BeautifulSoup) -> str:
    """The page's own summary (<meta name="description">), used only when no
    intro paragraph was found. NB services pages carry a full sentence there
    ("DAAF provides financial assistance for the transportation of ...")."""
    for attrs in ({"name": "description"}, {"property": "og:description"}, {"name": "dcterms.description"}):
        tag = soup.find("meta", attrs=attrs)
        if tag is None:
            continue
        text = " ".join(str(tag.get("content") or "").split())
        if len(text) >= META_DESCRIPTION_MIN_CHARS:
            return text
    return ""


def _extract_from_html(html_text: str) -> dict:
    soup = BeautifulSoup(html_text, "html.parser")
    # Site footers (links, copyright, feedback forms) are never program
    # content, but run on from the last section when left in.
    for footer in soup.find_all("footer"):
        footer.decompose()

    title_tag = main_heading(soup)
    if title_tag is None:
        title_tag = soup.find("title")
    program_name = ""
    if title_tag is not None:
        # As a browser shows it: "Agri<span>Stability</span>" stays one word,
        # line breaks inside the heading become single spaces.
        program_name = " ".join(title_tag.get_text().split())
    program_name = clean_program_name(program_name)

    description = LANGUAGE_TOGGLE_PREFIX.sub("", extract_html_intro(soup)).strip()
    if not description:
        description = _meta_description(soup)
    sections = extract_html_sections(soup)
    full_text = soup.get_text(" ", strip=True)

    return _dedupe_fields({
        "program_name": program_name,
        "description": description,
        "year": _year_fallback(full_text),
        "eligibility_requirements": match_section(sections, FIELD_KEYWORDS["eligibility_requirements"], exclude=FIELD_EXCLUDE["eligibility_requirements"]),
        "financial_assistance": match_section(sections, FIELD_KEYWORDS["financial_assistance"], exclude=FIELD_EXCLUDE["financial_assistance"]) or _financial_fallback(full_text),
        "eligible_expenses": _match_with_absorption(sections, "eligible_expenses"),
    })


DEDUPE_MIN_LINE_CHARS = 25
FLATTENED_BLOCK_MIN_CHARS = 300
FLATTENED_BLOCK_COVERAGE = 0.85
DEDUPE_ORDER = ("eligibility_requirements", "financial_assistance", "eligible_expenses")


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9$%]+", text.lower())


# Site footer/contact block lines that page section matching can sweep up
# at the end of the last section (saskatchewan.ca "Contact" block).
SITE_FOOTER_LINE = re.compile(
    r"we need your feedback|help us improve|^toll[- ]free number|^mailing address|^(phone|fax|telephone)\b|"
    r"^[\d\s()-]{10,}$|\b[A-Z]\d[A-Z]\s?\d[A-Z]\d\b",
    re.IGNORECASE,
)
SITE_FOOTER_MAX_CHARS = 250


def _is_footer_line(line: str) -> bool:
    text = line.strip()
    return bool(text) and len(text) <= SITE_FOOTER_MAX_CHARS and bool(SITE_FOOTER_LINE.search(text))


def _dedupe_fields(fields: dict) -> dict:
    """Remove repeated text from page-derived fields.

    Some pages (alberta.ca) carry the same content twice: once in tabs or
    accordions and once as a flattened "expand all"/print block. Section
    matching then picks up both, so a field repeats itself or carries
    another section's text run together into one long line. Two passes:
    drop exact repeat lines, then drop long flattened lines whose words are
    almost all already present in text kept so far (this field or an
    earlier one in DEDUPE_ORDER).
    """
    kept_words: set[str] = set()
    kept_lines: set[str] = set()
    for field_name in DEDUPE_ORDER:
        text = fields.get(field_name) or ""
        if not text:
            continue
        out_lines: list[str] = []
        seen: set[str] = set()
        for line in text.split("\n"):
            key = " ".join(line.split()).lower()
            if _is_footer_line(line):
                continue
            # Repeated within this field, or already kept in an earlier field.
            if len(key) >= DEDUPE_MIN_LINE_CHARS and (key in seen or key in kept_lines):
                continue
            seen.add(key)
            out_lines.append(line)
        final: list[str] = []
        for i, line in enumerate(out_lines):
            if len(line) >= FLATTENED_BLOCK_MIN_CHARS:
                words = _words(line)
                others = set(kept_words)
                for j, other in enumerate(out_lines):
                    if j != i and len(other) < FLATTENED_BLOCK_MIN_CHARS:
                        others.update(_words(other))
                if words and sum(1 for w in words if w in others) / len(words) >= FLATTENED_BLOCK_COVERAGE:
                    continue
            final.append(line)
        # A heading left dangling at the end ("...Stream projects:") once its
        # repeated items were removed carries no content.
        while final and final[-1].rstrip().endswith(":") and len(final) > 1:
            final.pop()
        fields[field_name] = "\n".join(final).strip()
        kept_words.update(_words(fields[field_name]))
        kept_lines.update(" ".join(l.split()).lower() for l in final)
    return fields


def _year_from_url(url: str) -> str:
    """Government PDF URLs often encode the year the on-page text omits,
    e.g. '.../2026-01/omafa-...-2026-01-14.pdf'. Prefer a range if present."""
    if not url:
        return ""
    range_match = YEAR_RANGE_PATTERN.search(url)
    if range_match:
        return range_match.group(0)
    single = YEAR_SINGLE_PATTERN.findall(url)
    return single[0] if single else ""


PREAMBLE_MIN_CHARS = 800
PREAMBLE_ELIGIBILITY_LEAD_IN = re.compile(
    r"\b(to be eligible|eligible applicants?|applicants? must|eligibility requirements?|"
    r"pour [eê]tre admissible|demandeurs? admissibles?)\b",
    re.IGNORECASE,
)
# A section whose first line is a run of amounts is a table row picked up
# under a "funding" column label, not a statement of what the program pays.
TABLE_ROW_AMOUNTS = 3


def _starts_with_table_row(text: str) -> bool:
    first = (text or "").strip().split("\n", 1)[0]
    return len(MONEY_PATTERN.findall(first)) >= TABLE_ROW_AMOUNTS


REPEATED_LINE_MIN_CHARS = 12


def _drop_repeated_lines(fields: dict) -> dict:
    """Guides with several program elements repeat the same list under each
    ("Eligible Applicants" for Element 1, 2 and 3 of NB's EARI guide), and
    section matching joins them. Keep each line once per field. Unlike
    _dedupe_fields (web pages), nothing is removed across fields."""
    out = dict(fields)
    for field in ("eligibility_requirements", "financial_assistance", "eligible_expenses"):
        text = out.get(field) or ""
        if not text:
            continue
        seen: set[str] = set()
        kept: list[str] = []
        for line in text.split("\n"):
            key = " ".join(line.split()).lower().rstrip(".,;")
            if len(key) >= REPEATED_LINE_MIN_CHARS and key in seen:
                continue
            seen.add(key)
            kept.append(line)
        out[field] = "\n".join(kept)
    return out


def _extract_from_pdf(pdf_text: str, source_url: str = "") -> dict:
    sections = extract_pdf_sections(pdf_text)
    description = extract_pdf_intro(pdf_text)
    eligibility = match_section(sections, FIELD_KEYWORDS["eligibility_requirements"], exclude=FIELD_EXCLUDE["eligibility_requirements"])
    financial = match_section_with_children(sections, FIELD_KEYWORDS["financial_assistance"], exclude=FIELD_EXCLUDE["financial_assistance"])

    # Single-program guides that state the program's purpose, funding and
    # eligibility in running text before their first heading.
    preamble = pdf_preamble_lines(pdf_text)
    preamble_text = "\n".join(preamble)
    if len(preamble_text) >= PREAMBLE_MIN_CHARS:
        objective = preamble_objective(preamble)
        if objective:
            description = objective
        if not eligibility:
            eligibility = preamble_lead_in_block(preamble, PREAMBLE_ELIGIBILITY_LEAD_IN)
        if not financial or _starts_with_table_row(financial):
            financial = _financial_fallback(preamble_text) or financial

    return _drop_repeated_lines({
        "program_name": clean_program_name(extract_pdf_title(pdf_text)),
        "description": description,
        "year": _year_fallback(pdf_text) or _year_from_url(source_url),
        "eligibility_requirements": eligibility,
        "financial_assistance": financial or _financial_fallback(pdf_text),
        "eligible_expenses": (
            match_section_with_children(sections, FIELD_KEYWORDS["eligible_expenses"], exclude=FIELD_EXCLUDE["eligible_expenses"])
            or _match_with_absorption(sections, "eligible_expenses")
        ),
    })


# pdfminer writes glyphs it cannot map as "(cid:131)" -- in Quebec guides,
# the Wingdings bullet. At the start of a line it is a bullet; elsewhere it
# is dropped.
CID_GLYPH_AT_START = re.compile(r"^(\s*)\(cid:\d+\)\s*", re.MULTILINE)
CID_GLYPH = re.compile(r"\(cid:\d+\)")


def _replace_cid_glyphs(text: str) -> str:
    return CID_GLYPH.sub("", CID_GLYPH_AT_START.sub(r"\1• ", text))


def extract_fields_from_document(doc: FetchedDocument, pdf_text: str | None = None) -> dict:
    if doc.content_type == "html" and doc.text:
        result = _extract_from_html(doc.text)
        result["_source"] = "html"
        return result
    if doc.content_type == "pdf" and pdf_text:
        result = _extract_from_pdf(_replace_cid_glyphs(pdf_text), source_url=doc.url or "")
        result["_source"] = "pdf"
        return result
    return {field: "" for field in FIELDS}


# Name and description come from the program's own web page when it has
# them: its heading and opening paragraph are written to describe the
# program, while an attached PDF may be a funding list or terms-and-
# conditions document whose cover title and first paragraph are not
# (Alberta: "Ver. 26.3.31 On-Farm Value-Added Program Funding List").
# The detail fields keep document priority order, where guidelines win.
PAGE_PREFERRED_FIELDS = ("program_name", "description")
MIN_PAGE_DESCRIPTION_CHARS = 80


def _usable_page_value(field: str, value: str) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    if field == "program_name":
        return not _is_generic_title(text)
    if field == "description":
        if len(text) < MIN_PAGE_DESCRIPTION_CHARS:
            return False
        return not text.endswith(":")
    return True


BARE_AMOUNTS_RE = re.compile(r"[\s;%$0-9.,\u00a0\u202f]+")


def _is_bare_amounts(value: str) -> bool:
    value = str(value or "").strip()
    return bool(value) and bool(BARE_AMOUNTS_RE.fullmatch(value))


def merge_field_results(per_document_results: list[dict], program_name_hint: str) -> dict:
    merged = {field: "" for field in FIELDS}
    for field in PAGE_PREFERRED_FIELDS:
        for result in per_document_results:
            if result.get("_source") == "html" and _usable_page_value(field, result.get(field)):
                merged[field] = result[field]
                break
    for result in per_document_results:
        for field in FIELDS:
            if not merged[field] and result.get(field):
                merged[field] = result[field]
    # Bare amounts ("$150.00") from a higher-priority document lose to a
    # funding sentence any other document found ("Cost to farmers: $25/tonne
    # ..." on the program page).
    if _is_bare_amounts(merged["financial_assistance"]):
        for result in per_document_results:
            value = result.get("financial_assistance") or ""
            if value and not _is_bare_amounts(value):
                merged["financial_assistance"] = value
                break

    if program_name_hint and (not merged["program_name"] or _is_generic_title(merged["program_name"])):
        merged["program_name"] = program_name_hint
    elif _prefer_hint_over_pdf_name(merged["program_name"], program_name_hint, per_document_results):
        merged["program_name"] = program_name_hint
    merged["description"] = _drop_dangling_lead_in(merged["description"], DESCRIPTION_KEEP_MIN_CHARS, by_sentence=True)
    for field in ("eligibility_requirements", "financial_assistance", "eligible_expenses"):
        merged[field] = _drop_dangling_lead_in(merged[field], DETAIL_KEEP_MIN_CHARS, by_sentence=False)
    return merged


# A name taken from a PDF cover that is really the DOCUMENT's title
# ("Agriculture Research Program Application Newfoundland and Labrador",
# "Government of Newfoundland and Labrador Department of ...") loses to the
# name discovery found for the program (its heading or link text).
PDF_DOCUMENT_NAME_RE = re.compile(
    r"\bapplication\b|\bform\b|\bguide\b|guidelines|\breport\b|funding list|terms and conditions|"
    r"formulaire|texte int[eé]gral|"
    r"government of|gouvernement|department of|minist[eè]re|^\d{4}",
    re.IGNORECASE,
)
GENERIC_HINT_RE = re.compile(r"^(here|click here|learn more|read more|more|details|link|download|pdf|voir plus|en savoir plus|ici)$", re.IGNORECASE)


def _prefer_hint_over_pdf_name(name: str, hint: str, per_document_results: list[dict]) -> bool:
    hint = (hint or "").strip()
    if not hint or GENERIC_HINT_RE.match(hint) or len(hint.split()) < 2:
        return False
    if any(r.get("_source") == "html" and r.get("program_name") == name for r in per_document_results):
        return False
    if PDF_DOCUMENT_NAME_RE.search(name or ""):
        return True
    # "<program name> Agriculture Production and Research Division": the
    # cover added the issuing unit after the name discovery already found.
    lowered = (name or "").lower()
    if lowered.startswith(hint.lower()) and len(name) > len(hint):
        return bool(ISSUING_UNIT_RE.search(name[len(hint):]))
    return False


ISSUING_UNIT_RE = re.compile(r"\b(division|branch|department|ministry|directorate|secretariat|section|unit)\b", re.IGNORECASE)


# A field that ENDS by introducing something the extractor could not capture
# ("For more information, see:", "...shared ... as follows:" before a table).
# When enough real content precedes it, the dangling lead-in is dropped.
# When not, it stays, and quality_flags still reports the field as cut off.
DESCRIPTION_KEEP_MIN_CHARS = 80
DETAIL_KEEP_MIN_CHARS = 200


def _drop_dangling_lead_in(text: str, keep_min_chars: int, by_sentence: bool) -> str:
    value = str(text or "").rstrip()
    if not value.endswith(":"):
        return value
    if by_sentence:
        parts = re.split(r"(?<=[.!?])\s+", value)
        if len(parts) < 2:
            return value
        rest = " ".join(parts[:-1]).rstrip()
    else:
        lines = value.split("\n")
        if len(lines) < 2:
            return value
        last = lines[-1]
        # The lead-in can be a whole sentence inside the last line.
        pieces = re.split(r"(?<=[.!?])\s+", last)
        if len(pieces) > 1:
            rest = "\n".join(lines[:-1] + [" ".join(pieces[:-1])]).rstrip()
        else:
            rest = "\n".join(lines[:-1]).rstrip()
    if len(rest) >= keep_min_chars:
        return rest
    return value


# ---------- QA layer ----------

def quality_flags(record: dict) -> list[str]:
    """Inspect a merged record and return a list of quality problems. This
    is the fix for confidence-blindness: a field can be FILLED but WRONG,
    and the old score couldn't tell. These flags let the downstream
    classifier (and a human) distrust specific fields."""
    flags = []

    fa = record.get("financial_assistance", "")
    elig = record.get("eligibility_requirements", "")
    exp = record.get("eligible_expenses", "")
    name = record.get("program_name", "")
    desc = record.get("description", "")

    # 0. Dead page reached extraction anyway (belt-and-suspenders: discovery
    #    should have dropped it, but a soft-404 can slip through). Flag it
    #    first -- if this fires, the other field checks are moot.
    if looks_like_dead_page(name, desc):
        flags.append("page appears to be a 404/error page, not a real program")
    if looks_like_blocked_page(name, desc):
        flags.append("page is a bot-protection page (site blocked the scraper), not the program")

    # 1. Form boilerplate anywhere in a substantive field = wrong document
    #    was scraped (application form instead of guidelines).
    for fname, val in (("financial_assistance", fa), ("eligibility_requirements", elig), ("eligible_expenses", exp)):
        # One stray phrase ("contact your regional office" inside a real
        # bullet) is not a form. Real form text stacks several markers
        # (telephone:, email:, mailing address...) or is short and nothing else.
        hits = {m.group(0).lower() for m in FORM_BOILERPLATE.finditer(val or "")}
        if len(hits) >= 2 or (hits and len(val) < 300):
            flags.append(f"{fname}: looks like form/contact boilerplate (wrong document scraped?)")

    # 2. financial_assistance that is ONLY bare numbers = regex fallback
    #    fired; we have amounts but no context.
    if _is_bare_amounts(fa):
        flags.append("financial_assistance: bare numbers only (no context -- regex fallback, not a real section)")

    # 3. A field that is just a section header with no list/body under it.
    header_only = set()
    for fname, val in (("eligible_expenses", exp), ("eligibility_requirements", elig)):
        if val and re.search(r"the following (activities|costs|items|expenses)[^:\n]*:?\s*$", val.strip(), re.IGNORECASE):
            flags.append(f"{fname}: captured a section header but not its list items")
            header_only.add(fname)

    # 3b. Eligibility that is only the generic supplier/invoice rule: the
    #     applicant criteria were missed. This record used to score 1.0.
    if elig and SUPPLIER_RULE.search(elig):
        # Ignore page furniture left around the rule (a page number, a
        # running header repeating the program title): neither is a criterion.
        remainder = [
            l.strip() for l in SUPPLIER_RULE.sub("", elig).splitlines()
            if l.strip()
            and not re.fullmatch(r"[•\s\d]+", l.strip())
            and not (len(l.split()) <= 10 and not l.strip().endswith((".", ":", ";")) and not l.strip().startswith("•"))
        ]
        if not remainder:
            flags.append("eligibility_requirements: only the generic supplier/invoice rule, no applicant criteria")

    # 3c. A field cut off mid-sentence (ends in a function word or a
    #     lead-in colon) -- usually a page break or a lost continuation.
    for fname, val in (("description", desc), ("eligibility_requirements", elig),
                       ("financial_assistance", fa), ("eligible_expenses", exp)):
        v = val.strip()
        if v and fname not in header_only and (_dangling(v) or v.endswith(":")):
            flags.append(f"{fname}: ends mid-sentence (truncated)")

    # 4. Program name that's a known boilerplate fragment.
    if name.strip().lower() in GENERIC_TITLES:
        flags.append("program_name: generic/boilerplate title (fell back but still generic)")

    # 4b. Program name that swallowed cover-page text (classification
    #     markers, version lines, a funding-framework paragraph).
    if len(name) > 200 or re.search(r"funding list|terms and conditions|\bver(sion)?\.?\s*\d", name, re.IGNORECASE) or re.search(r"unclassified|non classifi|version \d|is a \d+-year|\$[\d.]+-billion", name, re.IGNORECASE):
        flags.append("program_name: contains cover-page/boilerplate text")

    # 5. Description missing.
    if not desc.strip():
        flags.append("description: empty")

    return flags