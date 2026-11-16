"""
exporter.py

Serializes validated ProgramSource objects into the final manifest.json --
the sole interface handed off to the downstream extraction project.
"""

from __future__ import annotations

import json
from pathlib import Path

from common.models import ProgramSource, utcnow_iso

# 2.0: manifest now nests documents under programs and uses deterministic
# IDs, unlike the pilot's flat 1.0 manifest with one row per URL.
MANIFEST_VERSION = "2.0"


def export_manifest(programs: list[ProgramSource], path: str) -> dict:
    manifest = {
        "manifest_version": MANIFEST_VERSION,
        "generated_at": utcnow_iso(),
        "program_count": len(programs),
        "programs": [p.to_dict() for p in programs],
    }
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    return manifest