"""
pdf_parser.py

Extracts plain text from PDF bytes using pdfplumber -- a pure-Python PDF
library. No LLM involved. Returns "" (not an exception) for image-only /
scanned PDFs with no extractable text layer -- that's a legitimate outcome
the rest of the pipeline needs to handle gracefully (low confidence,
flagged in the run log), not a crash.
"""

from __future__ import annotations

import io

import pdfplumber


def extract_pdf_text(pdf_bytes: bytes) -> str:
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            pages_text = [page.extract_text() or "" for page in pdf.pages]
            return "\n".join(pages_text).strip()
    except Exception:
        return ""
