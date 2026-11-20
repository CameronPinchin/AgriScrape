"""
crawler.py

Responsible for ONE thing: retrieving a URL's raw content and HTTP
metadata. Does NOT interpret content -- that's document_classifier's job.
Failures are captured and returned, never raised, so one bad URL doesn't
halt discovery across an entire province.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

import requests

USER_AGENT = "AgriProgramManifestDiscovery/0.1 (pilot project - provincial ag program discovery)"
TIMEOUT_SECONDS = 20


@dataclass
class RawDocument:
    url: str
    http_status: int | None
    content_type_header: str | None
    content_disposition_header: str | None
    content_bytes: bytes | None
    text: str | None            # populated for HTML; None for PDF/binary/failed fetch
    fetched_at: str
    error: str | None = None

    @property
    def is_pdf(self) -> bool:
        """Checks three independent signals, in order of reliability:
        1. Content-Type header (most reliable when servers set it correctly)
        2. Content-Disposition header (catches download endpoints that
           serve PDFs as application/octet-stream with a .pdf filename --
           common on government "download guidelines" links)
        3. Magic bytes (catches everything else, including mislabeled or
           missing headers entirely)
        A page that explicitly declares itself text/html and has none of
        these other signals is trusted as HTML, even if its URL happens
        to contain "pdf" somewhere.
        """
        if self.content_bytes is None:
            return False
        if self.content_type_header and "application/pdf" in self.content_type_header.lower():
            return True
        if self.content_disposition_header and ".pdf" in self.content_disposition_header.lower():
            return True
        return self.content_bytes[:4] == b"%PDF"

    @property
    def ok(self) -> bool:
        return self.error is None and self.http_status is not None and 200 <= self.http_status < 400


def fetch(url: str) -> RawDocument:
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT_SECONDS)
    except requests.RequestException as e:
        return RawDocument(
            url=url, http_status=None, content_type_header=None, content_disposition_header=None,
            content_bytes=None, text=None, fetched_at=fetched_at, error=str(e),
        )

    content_type_header = response.headers.get("Content-Type")
    content_disposition_header = response.headers.get("Content-Disposition")

    is_pdf = bool(content_type_header and "application/pdf" in content_type_header.lower())
    is_pdf = is_pdf or bool(content_disposition_header and ".pdf" in content_disposition_header.lower())
    is_pdf = is_pdf or response.content[:4] == b"%PDF"

    text = None
    if not is_pdf:
        try:
            text = response.text
        except Exception:
            text = None

    return RawDocument(
        url=url,
        http_status=response.status_code,
        content_type_header=content_type_header,
        content_disposition_header=content_disposition_header,
        content_bytes=response.content,
        text=text,
        fetched_at=fetched_at,
        error=None if response.ok else f"HTTP {response.status_code}",
    )