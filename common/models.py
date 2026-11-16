"""
models.py

Core data model for the Manifest Discovery System, plus the deterministic
ID scheme that makes manifests comparable across runs over time.

ID STABILITY DESIGN
--------------------
Program and document IDs are derived from (province code + canonicalized
URL) using a stable hash -- NOT random UUIDs. This means:

  - Re-running discovery against an unchanged page produces the SAME
    program_id and document_id every time.
  - A program only gets a NEW id if its canonical URL genuinely changes
    (e.g. a province migrates a page to a new path) -- which is itself
    useful signal, not noise, for change tracking.
  - Two successive manifest.json snapshots can be diffed directly on
    these ids (see compare_manifests.py) to detect: newly added programs
    (new id), removed programs (id present in old manifest, absent in
    new), and changed content (same id, different content_hash on one or
    more documents).

Canonicalization strips things that vary between crawls but don't change
*what resource is being pointed at*: URL fragments, trailing slashes, and
known non-identifying query parameters (tracking params, plus Ontario's
own redirect_id/redirect_year params observed during pilot testing).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

# Query params that don't change resource identity -- stripped before
# hashing so the same logical page always yields the same ID regardless
# of how we arrived at it (redirect chains, campaign tracking, etc).
NON_IDENTIFYING_QUERY_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "mc_cid", "mc_eid",
    "redirect_id", "redirect_year",  # observed on ontario.ca redirect links
}

ALLOWED_DOCUMENT_TYPES = {
    "landing_page",
    "guidelines",       # role only -- may be HTML or PDF; see content_type for actual format
    "application_form",
    "faq",               # kept as a valid classification so it CAN be detected...
    "news_release",      # ...but provinces exclude these via excluded_document_types in config
    "unknown",
}


def canonicalize_url(url: str) -> str:
    """Normalize a URL so equivalent-in-practice URLs hash identically."""
    parsed = urlparse(url.strip())
    scheme = "https"  # normalize http -> https; provincial sites all support it
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/") or "/"

    kept_params = [
        (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in NON_IDENTIFYING_QUERY_PARAMS
    ]
    kept_params.sort()
    query = urlencode(kept_params)

    return urlunparse((scheme, netloc, path, "", query, ""))  # fragment always dropped


def generate_program_id(province_code: str, canonical_url: str) -> str:
    digest = hashlib.sha1(canonical_url.encode("utf-8")).hexdigest()[:10]
    return f"{province_code.lower()}-{digest}"


def generate_document_id(program_id: str, canonical_url: str) -> str:
    digest = hashlib.sha1(canonical_url.encode("utf-8")).hexdigest()[:8]
    return f"{program_id}-doc-{digest}"


def content_hash(content_bytes: bytes) -> str:
    """Hash of a document's actual content, for change detection between
    successive crawls of the SAME document_id."""
    return hashlib.sha256(content_bytes).hexdigest()


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class DiscoveredDocument:
    document_id: str
    url: str
    canonical_url: str
    document_type: str          # one of ALLOWED_DOCUMENT_TYPES
    content_type: str           # "html" | "pdf" | "unknown"
    http_status: int | None
    content_hash: str | None
    crawl_timestamp: str
    fetch_error: str | None = None

    def to_dict(self) -> dict:
        return {
            "document_id": self.document_id,
            "url": self.url,
            "canonical_url": self.canonical_url,
            "document_type": self.document_type,
            "content_type": self.content_type,
            "http_status": self.http_status,
            "content_hash": self.content_hash,
            "crawl_timestamp": self.crawl_timestamp,
            "fetch_error": self.fetch_error,
        }


@dataclass
class ProgramSource:
    program_id: str
    province: str
    program_name_hint: str
    canonical_url: str
    authority: str
    documents: list[DiscoveredDocument] = field(default_factory=list)
    discovery_keywords_matched: list[str] = field(default_factory=list)
    discovery_score: float = 0.0
    status: str = "candidate"   # "candidate" | "validated"
    crawl_timestamp: str = field(default_factory=utcnow_iso)

    def to_dict(self) -> dict:
        return {
            "program_id": self.program_id,
            "province": self.province,
            "program_name_hint": self.program_name_hint,
            "canonical_url": self.canonical_url,
            "authority": self.authority,
            "discovery_keywords_matched": self.discovery_keywords_matched,
            "discovery_score": self.discovery_score,
            "status": self.status,
            "crawl_timestamp": self.crawl_timestamp,
            "documents": [d.to_dict() for d in self.documents],
        }