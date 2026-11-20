"""
manifest_reader.py

Reads manifest.json (produced by the separate Manifest Discovery project)
and hands back plain dicts. Deliberately does NOT import the discovery
project's models.py -- these are two independent projects connected only
by the manifest.json file format.
"""

from __future__ import annotations

import json


def load_manifest(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    if "programs" not in manifest:
        raise ValueError(f"{path} does not look like a manifest.json (missing 'programs' key)")

    return manifest


def get_programs(manifest: dict) -> list[dict]:
    return manifest.get("programs", [])
