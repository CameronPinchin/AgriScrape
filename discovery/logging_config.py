"""
logging_config.py

Centralized logger setup used by every module. Discovery across thousands
of government pages needs to be fully traceable through log files, not
just stdout.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path


def setup_logging(log_file: str = "output/discovery.log", level: int = logging.INFO) -> logging.Logger:
    Path(log_file).parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("manifest_discovery")
    logger.setLevel(level)
    logger.handlers.clear()

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )

    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    return logger