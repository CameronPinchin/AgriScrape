"""
idgen.py

Deterministic program IDs for child records created by splitting umbrella/
index pages. Mirrors the discovery project's scheme (province code +
sha1 of canonical URL) so a child program discovered here gets the SAME
id it would get if a future discovery run found it directly -- keeping
manifest diffs and CSV joins stable across the whole pipeline.

Deliberately a copy, not an import: the two projects stay decoupled,
connected only by the manifest.json format and this shared ID convention.
"""

from __future__ import annotations

import hashlib
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

NON_IDENTIFYING_QUERY_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "mc_cid", "mc_eid",
    "redirect_id", "redirect_year",
}


def canonicalize_url(url: str) -> str:
    parsed = urlparse(url.strip())
    scheme = "https"
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/") or "/"

    kept_params = [
        (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in NON_IDENTIFYING_QUERY_PARAMS
    ]
    kept_params.sort()
    query = urlencode(kept_params)

    return urlunparse((scheme, netloc, path, "", query, ""))


def generate_program_id(province_code: str, url: str) -> str:
    canonical = canonicalize_url(url)
    digest = hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:10]
    return f"{province_code.lower()}-{digest}"
