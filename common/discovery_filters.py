"""
discovery_filters.py

Two discovery-stage filters that address BC's specific failure modes:

1. domain_allowed() -- enforces a province config's `allowed_domains`.
   This field already exists in the configs (e.g. british_columbia.json
   lists gov.bc.ca) but was never read by finder.py, so cross-domain dead
   links (e.g. a stale agr.gc.ca / canada.ca link on a BC index page) were
   never filtered. Enforcing it stops those links entering the manifest.

2. looks_like_dead_page() -- detects 404/"page not found" content so a
   dead page is never emitted as a real program. Used as a backstop at
   extraction time; discovery should also drop links whose fetch returns a
   4xx/5xx status (see integration notes).
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

DEAD_PAGE_PATTERNS = [
    r"page not found",
    r"page you.{0,3}re looking for (may have been|has been|was) (moved|deleted|removed)",
    r"404\b.*not found",
    r"we can.{0,3}t find the page",
    r"this page (does not|doesn.t) exist",
    r"the requested (page|url) (was not|could not be) found",
    r"error 404",
]
DEAD_PAGE_RE = re.compile("|".join(DEAD_PAGE_PATTERNS), re.IGNORECASE)

# Bot-protection / challenge pages. The site has refused automated access;
# the page is not the program. Kept separate from dead pages because the fix
# is different (use another source for the programs, never try to get past
# the block), so it is logged with its own reason.
BLOCKED_PAGE_PATTERNS = [
    r"made us think (that )?you are a bot",
    r"are you a robot",
    r"verify (that )?you are (a )?human",
    r"checking (if the site connection is secure|your browser before accessing)",
    r"verifying (that you are human|your browser before proceeding)",   # Radware (princeedwardisland.ca)
    r"<title>\s*radware page\s*</title>",
    r"enable javascript and cookies to continue",
    r"request (has been |was )?blocked by",
    r"automated (queries|requests|access) (are|is) not (allowed|permitted)",
]
BLOCKED_PAGE_RE = re.compile("|".join(BLOCKED_PAGE_PATTERNS), re.IGNORECASE)


def domain_allowed(url: str, allowed_domains: list[str]) -> bool:
    """True if `url`'s host ends with one of `allowed_domains`. Empty
    allowed_domains = no restriction (all domains allowed), preserving
    current behavior for provinces (ON/NS) that don't set it."""
    if not allowed_domains:
        return True
    host = (urlparse(url).netloc or "").lower()
    for allowed in allowed_domains:
        a = allowed.lower().strip()
        # match host or any subdomain of it
        if host == a or host.endswith("." + a) or host.endswith(a):
            return True
    return False


def looks_like_dead_page(program_name: str = "", description: str = "", full_text: str = "") -> bool:
    """True if content looks like a 404/error page rather than a real
    program. Conservative: matches explicit dead-page phrasing only, so a
    program that merely contains 'not found' in prose is not flagged."""
    blob = f"{program_name}\n{description}\n{full_text}".strip()
    return bool(DEAD_PAGE_RE.search(blob))


def looks_like_blocked_page(program_name: str = "", description: str = "", full_text: str = "") -> bool:
    """True if content is a bot-protection / challenge page ("your activity
    and behavior on this site made us think that you are a bot") instead of
    the requested page."""
    blob = f"{program_name}\n{description}\n{full_text}".strip()
    return bool(BLOCKED_PAGE_RE.search(blob))