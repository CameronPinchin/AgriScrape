"""
finder.py

Responsible for ONE thing: given a province's entry point(s), find
candidate links and score them against the province's discovery keywords.

Deliberately over-discovers within scope -- a low but nonzero score is
enough to become a candidate. False positives are expected and get
filtered out later. Under-discovering silently loses programs;
over-discovering just costs a bit of extra crawling.

SECTION SCOPING
---------------
Some provincial pages (e.g. Nova Scotia's /programs/ page) list programs
from many unrelated departments as sibling sections on the same page --
keyword scoring alone can't reliably tell "Agriculture" links apart from
"Labour, Skills and Immigration" links sitting right next to them in the
same page. `section_filters` in a province's config restricts discovery to
only the links that fall under a heading matching one of the given
strings (case-insensitive substring match), so the config -- not
hardcoded logic -- controls what counts as in-scope.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from common.crawler import RawDocument
from common.discovery_filters import domain_allowed


def _resolve_href(base_url: str, href: str) -> str:
    """urljoin, but robust against the missing-trailing-slash trap.

    Nova Scotia program pages live at directory-style URLs
    (.../limestone-trucking-assistance) that the server serves without a
    trailing slash. Plain urljoin then treats the last path segment as a
    FILE and a relative href like "docs/x.pdf" replaces it, producing
    .../programs/docs/x.pdf (the program-slug directory is lost) -- a 404.

    The fix: when the base URL's path has no file extension on its last
    segment (i.e. it's a directory, not a file) and no trailing slash, add
    one before joining, so relative hrefs resolve UNDER the program page
    rather than as a sibling of it. Absolute hrefs are unaffected (urljoin
    ignores the base for them).
    """
    parsed = urlparse(base_url)
    path = parsed.path
    if path and not path.endswith("/"):
        last_segment = path.rsplit("/", 1)[-1]
        # A directory-style last segment has no "." file extension. Only
        # add a slash in that case -- if the base really is a file
        # (.../guidelines.pdf), leave it alone so a sibling href resolves
        # correctly against it.
        if "." not in last_segment:
            base_url = parsed._replace(path=path + "/").geturl()
    return urljoin(base_url, href)


# Extensions that mark a link as a document worth attaching to an already-
# identified program, regardless of keyword score -- being linked directly
# from a known program page is itself sufficient evidence of relevance.
RELATED_DOCUMENT_EXTENSIONS = (".pdf",)

# Stripped before any scoring/section-scoping so nav/footer links never
# leak into results and can never accidentally sit inside a matched section.
BOILERPLATE_TAGS = ("script", "style", "nav", "header", "footer", "noscript")

HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")


@dataclass
class CandidateLink:
    url: str
    link_text: str
    score: float
    matched_keywords: list[str]
    # Extra documents that belong to this program but are not linked from
    # its own page (e.g. a shared multi-program guide listed above a cluster
    # of application forms). discovery/main.py fetches these too.
    related_urls: list[str] = field(default_factory=list)


def _strip_boilerplate(soup: BeautifulSoup) -> None:
    for tag_name in BOILERPLATE_TAGS:
        for tag in soup.find_all(tag_name):
            tag.decompose()


def _score_text(text: str, keywords: list[str]) -> tuple[float, list[str]]:
    text_lower = text.lower()
    matched = [kw for kw in keywords if kw.lower() in text_lower]
    if not matched:
        return 0.0, []
    # Simple, transparent scoring: fraction of keyword vocabulary that hit,
    # plus a small flat bonus for any match at all. Easy to reason about
    # and tune per-province without touching code -- just edit the
    # province's discovery_keywords list.
    score = round(len(matched) / len(keywords) + 0.1, 3)
    return score, matched


def _anchors_within_sections(soup: BeautifulSoup, section_filters: list[str]) -> list:
    """Return only the <a> tags that fall within a section whose heading
    matches one of `section_filters`. A "section" spans from a matching
    heading up to (but not including) the next heading of equal-or-shallower
    level, which matches the common government-site pattern of a flat
    sequence of <h_N>...<ul>...<h_N>...<ul> blocks.

    If `section_filters` is empty, no restriction is applied -- every
    anchor on the page is returned (the pre-scoping behavior).
    """
    if not section_filters:
        return soup.find_all("a", href=True)

    matched_anchors = []
    seen_ids = set()

    for heading in soup.find_all(HEADING_TAGS):
        heading_text = heading.get_text(strip=True)
        if not any(f.lower() in heading_text.lower() for f in section_filters):
            continue

        level = int(heading.name[1])
        for element in heading.find_all_next():
            if element.name in HEADING_TAGS and int(element.name[1]) <= level:
                break
            if element.name == "a" and element.has_attr("href"):
                if id(element) not in seen_ids:
                    seen_ids.add(id(element))
                    matched_anchors.append(element)

    return matched_anchors


# --- PDF grouping on list pages ---------------------------------------------
# Some provinces (Newfoundland) list programs as a heading followed by a
# cluster of PDFs: guide, application forms, a French copy, years of annual
# reports. Scored one by one, every PDF became its own "program". Instead,
# PDF links are grouped under the heading they sit beneath:
#   * group has a guide  -> ONE candidate: the guide, named by the heading.
#   * no guide           -> each application form is its own candidate
#                           (one heading listing several programs' forms),
#                           named by its link text.
#   * reports, payment/contact lists and translations never become programs.
# Links to web pages are unaffected.

PDF_GUIDE_RE = re.compile(r"guide|guideline", re.IGNORECASE)
PDF_FORM_RE = re.compile(r"application|\bform\b|-form|_form|fillable|booking", re.IGNORECASE)
PDF_NOT_A_PROGRAM_RE = re.compile(
    r"report|payments?\b|contact[-_ ]?list|minutes|newsletter|"
    r"[-_]fr\b|[-_]fr[-_.]|french|fran[cç]ais|programme de|formulaire",
    re.IGNORECASE,
)
# Headings that describe a cluster rather than name a program; the name is
# taken from the nearest real heading above instead.
GENERIC_SECTION_HEADING_RE = re.compile(
    r"^(applications?( are (now )?(open|closed))?|program guides?|guides?|forms?|documents?|"
    r"resources?|payments?|downloads?|how to apply|apply|funding|more information)$",
    re.IGNORECASE,
)


# Link text that says nothing about where the link goes. Tiles on index
# pages (Manitoba's SCAP page) often link with "Learn more" or a bare image
# while the program name sits in a heading inside the tile.
GENERIC_LINK_TEXT_RE = re.compile(
    r"^(learn more|read more|more|more info(rmation)?|find out more|details|view( details)?|"
    r"visit|go|click here|here|apply( now)?|en savoir plus|plus)( about.*)?[\s.:!+>»›→\-]*$",
    re.IGNORECASE,
)
# How many levels up from a generic link to look for the tile's heading.
TILE_SEARCH_DEPTH = 3


def _anchor_text(anchor) -> str:
    """Visible text, or for an image-only link its alt text / aria-label / title."""
    text = anchor.get_text(separator=" ", strip=True)
    if text:
        return text
    for attribute in ("aria-label", "title"):
        value = (anchor.get(attribute) or "").strip()
        if value:
            return value
    for image in anchor.find_all("img"):
        alt = (image.get("alt") or "").strip()
        if alt:
            return alt
    return ""


def _is_generic_link_text(text: str) -> bool:
    if not text:
        return True
    return bool(GENERIC_LINK_TEXT_RE.match(text))


def _tile_heading(anchor) -> str:
    """Text of the heading in the same tile/card as the link. Walks up from
    the link; the first ancestor that holds a heading is the tile. If that
    ancestor holds several headings (the link sits in a wider block of
    tiles), the heading just before the link is the one that names it.
    "" if none."""
    current = anchor
    for _ in range(TILE_SEARCH_DEPTH):
        current = current.parent
        if current is None or current.name in ("body", "html"):
            return ""
        headings = [h for h in current.find_all(list(HEADING_TAGS)) if h.get_text(strip=True)]
        if not headings:
            continue
        if len(headings) == 1:
            return _heading_text(headings[0])
        earlier = {id(h) for h in anchor.find_all_previous(list(HEADING_TAGS))}
        before = [h for h in headings if id(h) in earlier]
        if before:
            return _heading_text(before[-1])
        return _heading_text(headings[0])
    return ""


def _heading_text(heading) -> str:
    return " ".join(heading.get_text(" ", strip=True).split())


def _is_pdf_url(url: str) -> bool:
    return url.lower().split("?")[0].endswith(".pdf")


def _section_heading(anchor):
    """Nearest heading above the link, or None."""
    return anchor.find_previous(list(HEADING_TAGS))


def _program_name_for(heading) -> str:
    """The heading's text, or -- if it is generic ("Applications are open")
    -- the text of the nearest non-generic heading above it."""
    current = heading
    while current is not None:
        text = current.get_text(" ", strip=True)
        if text and not GENERIC_SECTION_HEADING_RE.match(text):
            return text
        current = current.find_previous(list(HEADING_TAGS))
    return ""


def _group_pdf_candidates(pdf_links: list, discovery_keywords: list[str]) -> list["CandidateLink"]:
    """pdf_links: [(heading_or_None, url, link_text)] in page order."""
    groups: dict[int, list] = {}
    order: list[int] = []
    headings: dict[int, object] = {}
    for heading, url, text in pdf_links:
        key = id(heading)
        if key not in groups:
            groups[key] = []
            order.append(key)
            headings[key] = heading
        groups[key].append((url, text))

    candidates: list[CandidateLink] = []
    # The most recent guide seen on the page. Forms listed under a heading
    # with no guide of their own (Newfoundland's "Applications": six
    # programs, one form each) get it as a related document, because their
    # details live in that shared guide.
    last_guide_url = ""
    for key in order:
        members = [(u, t) for u, t in groups[key] if not PDF_NOT_A_PROGRAM_RE.search(f"{u} {t}")]
        if not members:
            continue
        heading = headings[key]
        guides = [(u, t) for u, t in members if PDF_GUIDE_RE.search(f"{u} {t}") and not PDF_FORM_RE.search(u)]
        if guides:
            last_guide_url = guides[0][0]
        if guides and heading is not None:
            url, text = guides[0]
            name = _program_name_for(heading) or text
            score, matched = _score_text(f"{name} {text} {url}", discovery_keywords)
            if score > 0:
                candidates.append(CandidateLink(url=url, link_text=name, score=score, matched_keywords=matched))
            continue
        for url, text in members:
            score, matched = _score_text(f"{text} {url}", discovery_keywords)
            if score > 0:
                related = []
                if last_guide_url and PDF_FORM_RE.search(f"{url} {text}"):
                    related = [last_guide_url]
                candidates.append(CandidateLink(url=url, link_text=text, score=score, matched_keywords=matched,
                                                related_urls=related))
    return candidates


def find_candidate_links(
    entry_doc: RawDocument,
    discovery_keywords: list[str],
    section_filters: list[str] | None = None,
    allowed_domains: list[str] | None = None,
) -> list[CandidateLink]:
    """Extract and score hyperlinks on a fetched entry-point page.

    Scores using BOTH the link text and the URL itself (a link's href
    often contains program-identifying words even when the visible link
    text is generic, e.g. "Learn more"). If `section_filters` is provided,
    only links within a matching heading's section are considered at all.

    If `allowed_domains` is provided (from the province config), links
    whose host is outside those domains are dropped -- this is what stops
    stale cross-domain links (e.g. an old agr.gc.ca / canada.ca link on a
    BC index page) from ever entering the manifest. Empty/None = no
    restriction, preserving behavior for provinces that don't set it.
    """
    if not entry_doc.ok or not entry_doc.text:
        return []

    soup = BeautifulSoup(entry_doc.text, "html.parser")
    _strip_boilerplate(soup)

    anchors = _anchors_within_sections(soup, section_filters or [])

    candidates: list[CandidateLink] = []
    seen_pdf_urls = set()
    pdf_links: list = []
    # A page is often linked more than once (an image link, then a named
    # link, in the same tile), so web-page links are gathered per URL and
    # scored once on everything said about them -- not on whichever link
    # came first.
    page_order: list[str] = []
    page_texts: dict[str, list[str]] = {}
    page_names: dict[str, str] = {}

    for anchor in anchors:
        href = anchor["href"].strip()
        if not href or href.startswith("#") or href.startswith("mailto:") or href.startswith("tel:"):
            continue

        full_url = _resolve_href(entry_doc.url, href)

        # Drop off-domain links per the province config's allowed_domains.
        if not domain_allowed(full_url, allowed_domains or []):
            continue

        link_text = _anchor_text(anchor)

        # PDFs are grouped by section heading after the loop (see above).
        if _is_pdf_url(full_url):
            if full_url in seen_pdf_urls:
                continue
            seen_pdf_urls.add(full_url)
            pdf_links.append((_section_heading(anchor), full_url, link_text))
            continue

        if full_url not in page_texts:
            page_order.append(full_url)
            page_texts[full_url] = []
            page_names[full_url] = ""
        texts = page_texts[full_url]
        if _is_generic_link_text(link_text):
            # "Learn more" / image link: the tile's heading names the program.
            name = _tile_heading(anchor)
        else:
            name = link_text
        for text in (link_text, name):
            if text and text not in texts:
                texts.append(text)
        if name and not page_names[full_url]:
            page_names[full_url] = name

    for full_url in page_order:
        combined_text = " ".join(page_texts[full_url] + [full_url])
        score, matched = _score_text(combined_text, discovery_keywords)
        if score > 0:
            link_text = page_names[full_url]
            if not link_text and page_texts[full_url]:
                link_text = page_texts[full_url][0]
            candidates.append(CandidateLink(url=full_url, link_text=link_text, score=score, matched_keywords=matched))

    candidates.extend(_group_pdf_candidates(pdf_links, discovery_keywords))
    return candidates


def find_related_document_urls(
    entry_doc: RawDocument,
    allowed_domains: list[str] | None = None,
) -> list[str]:
    """On an already-identified program landing page, find linked
    documents (PDF guidelines, application forms, etc.) that belong to
    the same program. No keyword threshold here -- being linked directly
    from a known program page is enough.

    `allowed_domains` (from the province config) drops off-domain document
    links; empty/None = no restriction.
    """
    if not entry_doc.ok or not entry_doc.text:
        return []

    soup = BeautifulSoup(entry_doc.text, "html.parser")
    _strip_boilerplate(soup)

    found = []
    seen = set()

    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        if not href:
            continue
        full_url = _resolve_href(entry_doc.url, href)
        if full_url in seen:
            continue
        if not domain_allowed(full_url, allowed_domains or []):
            continue
        if any(full_url.lower().split("?")[0].endswith(ext) for ext in RELATED_DOCUMENT_EXTENSIONS):
            seen.add(full_url)
            found.append(full_url)

    return found