"""
subprogram_splitter.py

Detects two page shapes that must NOT be extracted as a single program,
and finds the child links so each real program becomes its own record:

1. UMBRELLA / SCHEDULE PAGES -- e.g. Ontario's "Biosecurity Enhancement
   Initiative" guidelines page, which links to Schedule 1..7, each a
   distinct sub-program with its own eligibility/cost-share/cap. Detected
   by links whose text or URL matches a "Schedule N" pattern. Each
   schedule child page is fetched and extracted as its own record.

2. INDEX / LISTING PAGES -- e.g. adaptcouncil.org's program listing, which
   presents many programs in a row with status markers ("Accepting
   Applications", "Program Closed") and "Learn More" links. Extracting
   such a page as one program produces garbage (site heading as the name,
   all listings mashed into one field). Detected by counting distinct
   program-listing blocks; each "Learn More"-style child link is fetched
   and extracted as its own record.

Both detections are rule-based (no LLM), and both expansions are
strictly ONE hop -- a child page is never itself expanded, which bounds
the crawl and prevents loops.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

SCHEDULE_LINK_PATTERN = re.compile(r"schedule[\s_-]*\d+", re.IGNORECASE)

# Status markers commonly used on program listing/index pages. Two or more
# of these on one page is strong evidence it's an index, not a program.
LISTING_STATUS_MARKERS = [
    "accepting applications",
    "not accepting applications",
    "program closed",
    "applications closed",
    "intake closed",
    "coming soon",
    "now open",
]


CHILD_LINK_TEXTS = ("learn more", "read more", "view program", "more info", "details", "apply now")

MIN_LISTING_BLOCKS_FOR_INDEX = 2

def find_schedule_links(html_text: str, base_url: str) -> list[dict]:
    """Return [{'url', 'title'}] for links matching a Schedule-N pattern in
    either their visible text or their URL. Deduplicated by URL."""
    soup = BeautifulSoup(html_text, "html.parser")
    found: list[dict] = []
    seen: set[str] = set()

    for anchor in soup.find_all("a", href=True):
        link_text = anchor.get_text(" ", strip=True)
        href = anchor["href"]
        if SCHEDULE_LINK_PATTERN.search(link_text) or SCHEDULE_LINK_PATTERN.search(href):
            full_url = urljoin(base_url, href)
            if full_url in seen or full_url.split("#")[0] == base_url.split("#")[0]:
                continue
            seen.add(full_url)
            found.append({"url": full_url, "title": link_text or full_url})

    return found


def _count_status_markers(page_text_lower: str) -> int:
    return sum(page_text_lower.count(marker) for marker in LISTING_STATUS_MARKERS)


def is_index_page(html_text: str) -> bool:
    """A page listing multiple programs (rather than describing one) shows
    repeated status markers. Requires at least MIN_LISTING_BLOCKS_FOR_INDEX
    so a single 'Accepting Applications' badge on a normal program page
    doesn't trigger a false positive."""
    soup = BeautifulSoup(html_text, "html.parser")
    page_text_lower = soup.get_text(" ", strip=True).lower()
    return _count_status_markers(page_text_lower) >= MIN_LISTING_BLOCKS_FOR_INDEX


def find_index_child_links(html_text: str, base_url: str) -> list[dict]:
    """On a detected index page, return [{'url', 'title'}] of the child
    program links -- anchors whose text matches CHILD_LINK_TEXTS, plus a
    best-effort title pulled from the nearest preceding heading/strong text.

    Deduplicated by URL; same-page anchors and off-page fragments skipped.
    """
    soup = BeautifulSoup(html_text, "html.parser")
    base_netloc = urlparse(base_url).netloc

    found: list[dict] = []
    seen: set[str] = set()

    for anchor in soup.find_all("a", href=True):
        link_text = anchor.get_text(" ", strip=True).lower()
        if not any(t in link_text for t in CHILD_LINK_TEXTS):
            continue

        full_url = urljoin(base_url, anchor["href"]).split("#")[0]
        if full_url in seen or full_url == base_url.split("#")[0]:
            continue

        if urlparse(full_url).netloc != base_netloc:
            continue

        seen.add(full_url)

        title = ""
        for prev in anchor.find_all_previous(["h1", "h2", "h3", "h4", "strong", "b"]):
            candidate = prev.get_text(" ", strip=True)
            if candidate and len(candidate) < 120:
                title = candidate
                break

        found.append({"url": full_url, "title": title or full_url, "blurb": _card_blurb(anchor, title)})

    return found


def _is_child_anchor(anchor) -> bool:
    text = anchor.get_text(" ", strip=True).lower()
    return any(t in text for t in CHILD_LINK_TEXTS)


def _card_blurb(anchor, title: str) -> str:
    """The listing card's own text for one child link: the largest element
    around the link that holds no other child link, minus its title, link
    text and status badge. Used when the child page itself turns out to
    serve the whole listing again (adaptcouncil.org)."""
    card = anchor
    node = anchor.parent
    while node is not None and node.name not in ("body", "html", "[document]"):
        if sum(1 for a in node.find_all("a", href=True) if _is_child_anchor(a)) > 1:
            break
        card = node
        node = node.parent
    if card is anchor:
        return ""
    text = card.get_text("\n", strip=True)
    drop = {title.strip().lower(), anchor.get_text(" ", strip=True).lower()}
    lines = []
    for line in text.split("\n"):
        low = line.strip().lower()
        if not low or low in drop or low in LISTING_STATUS_MARKERS:
            continue
        lines.append(line.strip())
    return " ".join(lines)


# ---------------------------------------------------------------------------
# 3. OVERVIEW PAGES WITH SUB-PAGES -- e.g. Saskatchewan's Farm and Ranch Water
#    Infrastructure Program: the program page is a short overview, and the
#    eligibility/funding/expense details sit on pages directly beneath its
#    URL (.../farm-and-ranch-water-infrastructure-program/small-dams).
#    Unlike schedules and listings, these are parts of ONE program, so the
#    caller merges them into a single record instead of splitting.
# ---------------------------------------------------------------------------

def find_subpage_links(html_text: str, base_url: str) -> list[dict]:
    """Return [{'url', 'title'}] for links to pages exactly one path level
    below base_url (same host). Deduplicated; files (.pdf etc.) skipped."""
    soup = BeautifulSoup(html_text, "html.parser")
    base = urlparse(base_url)
    base_path = base.path.rstrip("/")
    found: list[dict] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        full_url = urljoin(base_url, anchor["href"]).split("#")[0].split("?")[0]
        parsed = urlparse(full_url)
        if parsed.netloc != base.netloc:
            continue
        path = parsed.path.rstrip("/")
        if not path.startswith(base_path + "/"):
            continue
        rest = path[len(base_path) + 1:]
        if not rest or "/" in rest or "." in rest:
            continue
        if path in seen:
            continue
        seen.add(path)
        title = anchor.get_text(" ", strip=True) or rest.replace("-", " ").title()
        found.append({"url": full_url, "title": title})
    return found


# ---------------------------------------------------------------------------
# 4. POINTER PAGES -- the province's page for a program delivered by a
#    partner only says so and links out: "administered by the Food Centre.
#    For more information and to apply, please visit the Food Centre Product
#    Development Program web page." The program's details are on that page.
# ---------------------------------------------------------------------------

PARTNER_POINTER_RE = re.compile(
    r"\b(administered|delivered|managed|offered) (by|through)\b|"
    r"\b(will|to) (deliver|administer)\b|\badministers\b|"
    r"\bvisit (the|their|our)\b.{0,120}\b(web ?page|website|web site|site|page)\b|"
    r"\bfor more information\b.{0,80}\b(visit|see|go to)\b|"
    r"\b(administr[ée]|offert|g[ée]r[ée]) par\b|\bconsultez (le|la) (site|page)\b",
    re.IGNORECASE,
)
PARTNER_LINK_SKIP_RE = re.compile(
    r"^(mailto:|tel:|javascript:)|facebook\.com|twitter\.com|//x\.com|linkedin\.com|youtube\.com|instagram\.com",
    re.IGNORECASE,
)


def find_partner_link(html_text: str, base_url: str) -> str | None:
    """The link a pointer page sends readers to: an anchor inside a
    paragraph or list item that says the program is administered/delivered
    by someone else, or tells the reader to visit another page. Returns the
    first such link that is not this page, a social site or a mail link."""
    soup = BeautifulSoup(html_text, "html.parser")
    base = base_url.split("#")[0].rstrip("/")
    for block in soup.find_all(["p", "li"]):
        text = block.get_text(" ", strip=True)
        if not PARTNER_POINTER_RE.search(text):
            continue
        for anchor in block.find_all("a", href=True):
            href = anchor["href"].strip()
            if not href or href.startswith("#") or PARTNER_LINK_SKIP_RE.search(href):
                continue
            full_url = urljoin(base_url, href).split("#")[0]
            if full_url.rstrip("/") == base:
                continue
            # A partner's home page (saskagmatters.ca/) is never the
            # program's page; its stray figures become bare-number funding.
            if urlparse(full_url).path.strip("/") == "":
                continue
            return full_url
    return None