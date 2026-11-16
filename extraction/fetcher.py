"""
fetcher.py

Retrieves a document's actual content. Does NOT trust the manifest's
cached content_type -- re-verifies at fetch time using three signals
(Content-Type header, Content-Disposition header, magic bytes), since the
manifest may be stale by the time extraction runs.

No LLM involved anywhere in this project -- this module only retrieves
bytes/text; section_extractor.py and field_extractor.py do the actual
rule-based parsing.
"""

from __future__ import annotations

from dataclasses import dataclass

import requests
from bs4 import BeautifulSoup

USER_AGENT = "AgriProgramExtractor/0.2 (pilot project - rule-based provincial ag program extraction)"
TIMEOUT_SECONDS = 20
BOILERPLATE_TAGS = ("script", "style", "nav", "header", "footer", "noscript")


@dataclass
class FetchedDocument:
    url: str
    content_type: str        # opts: "html" | "pdf" | "unknown"
    text: str | None        
    pdf_bytes: bytes | None
    http_status: int | None
    error: str | None = None


def _is_pdf(content_type_header: str | None, content_disposition_header: str | None, content_bytes: bytes | None) -> bool:
    if content_type_header and "application/pdf" in content_type_header.lower():
        return True
    if content_disposition_header and ".pdf" in content_disposition_header.lower():
        return True
    return bool(content_bytes and content_bytes[:4] == b"%PDF")


def fetch_document(url: str) -> FetchedDocument:
    try:
        response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT_SECONDS)
        response.raise_for_status()
    except requests.RequestException as e:
        return FetchedDocument(url=url, content_type="unknown", text=None, pdf_bytes=None, http_status=None, error=str(e))

    content_type_header = response.headers.get("Content-Type")
    content_disposition_header = response.headers.get("Content-Disposition")

    if _is_pdf(content_type_header, content_disposition_header, response.content):
        return FetchedDocument(url=url, content_type="pdf", text=None, pdf_bytes=response.content, http_status=response.status_code)

    try:
        soup = BeautifulSoup(response.text, "html.parser")
        for tag_name in BOILERPLATE_TAGS:
            for tag in soup.find_all(tag_name):
                tag.decompose()
        # Keep the boilerplate-stripped HTML itself (not just get_text()) so
        # field_extractor.py can still use heading tags for section-splitting.
        return FetchedDocument(url=url, content_type="html", text=str(soup), pdf_bytes=None, http_status=response.status_code)
    except Exception as e:
        return FetchedDocument(url=url, content_type="unknown", text=None, pdf_bytes=None, http_status=response.status_code, error=str(e))
