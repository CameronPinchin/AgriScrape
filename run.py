"""
run.py -- agriScrape pipeline controller.

Orchestration ONLY. Calls each phase's run() in sequence and manages the
handoff paths between them.

"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

from discovery.main import run as run_discovery
from extraction.main import run as run_extraction
from triage.triage import triage, report

OUT = Path("output")
PREV = OUT / "prev"


def archive_prev() -> None:
    PREV.mkdir(parents=True, exist_ok=True)
    for name in ("manifest.json", "programs.json"):
        src = OUT / name
        if src.exists():
            shutil.copy2(src, PREV / name)


def main() -> None:
    ap = argparse.ArgumentParser(description="agriScrape end-to-end pipeline")
    ap.add_argument("--provinces", nargs="*", default=None,
                    help="Restrict discovery to these province codes (e.g. --provinces BC).")
    ap.add_argument("--no-triage", action="store_true", help="Skip the triage stage.")
    args = ap.parse_args()

    OUT.mkdir(exist_ok=True)
    manifest_path = OUT / "manifest.json"
    programs_path = OUT / "programs.json"

    print("[1/3] discovery ...")
    disc = run_discovery(
        config_dir="config/provinces",
        out=str(manifest_path),
        log_file=str(OUT / "discovery.log"),
        provinces=args.provinces,
    )
    print(f"      discovered {disc['program_count']} program(s) across {disc['provinces']}")

    print("[2/3] extraction ...")
    extr = run_extraction(
        manifest=str(manifest_path),
        out_json=str(programs_path),
        out_csv=str(OUT / "programs.csv"),
        log=str(OUT / "run_log.json"),
    )
    print(f"      wrote {extr['records_written']} record(s)")

    if not args.no_triage:
        print("[3/3] triage ...")
        records = json.loads(programs_path.read_text(encoding="utf-8"))
        result = triage(records)
        print(report(result))
        (OUT / "triaged.json").write_text(
            json.dumps({
                "clean": result.clean,
                "needs_fallback": result.needs_fallback,
                "non_grant_skip": result.non_grant_skip,
            }, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    archive_prev()
    print("done.")


if __name__ == "__main__":
    main()
