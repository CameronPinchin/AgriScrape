"""
config_loader.py

Loads per-province configuration files. Adding a new province should only
require adding a new JSON file to config/provinces/ -- no code changes.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class ProvinceConfig:
    province_name: str
    province_code: str
    authority: str
    entry_points: list[str]
    discovery_keywords: list[str]
    document_type_keywords: dict[str, list[str]] = field(default_factory=dict)
    allowed_domains: list[str] = field(default_factory=list)  # empty = no restriction
    # Restrict discovery to links under a heading matching one of these
    # strings (case-insensitive substring), e.g. ["Agriculture"] for a
    # multi-department page like novascotia.ca/programs/. Empty = whole page.
    section_filters: list[str] = field(default_factory=list)
    # Document types (see document_classifier.py) that should never appear
    # in the exported manifest, even though they're valid classifications.
    excluded_document_types: list[str] = field(default_factory=list)
    source_file: str = ""


REQUIRED_KEYS = ["province_name", "province_code", "authority", "entry_points", "discovery_keywords"]


def load_province_config(path: Path) -> ProvinceConfig:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)

    missing = [k for k in REQUIRED_KEYS if k not in data]
    if missing:
        raise ValueError(f"{path}: missing required config keys: {missing}")

    return ProvinceConfig(
        province_name=data["province_name"],
        province_code=data["province_code"],
        authority=data["authority"],
        entry_points=data["entry_points"],
        discovery_keywords=data["discovery_keywords"],
        document_type_keywords=data.get("document_type_keywords", {}),
        allowed_domains=data.get("allowed_domains", []),
        section_filters=data.get("section_filters", []),
        excluded_document_types=data.get("excluded_document_types", []),
        source_file=str(path),
    )


def load_all_province_configs(config_dir: str) -> list[ProvinceConfig]:
    config_path = Path(config_dir)
    if not config_path.is_dir():
        raise FileNotFoundError(f"Province config directory not found: {config_dir}")

    configs = []
    for file_path in sorted(config_path.glob("*.json")):
        configs.append(load_province_config(file_path))

    if not configs:
        raise ValueError(f"No province config files found in {config_dir}")

    return configs