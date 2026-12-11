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

from crosscheck import crosscheck
from discovery.main import run as run_discovery
from export_province import export as export_provinces
from extraction.main import run as run_extraction
from triage.triage import CLEAN, triage, report

OUT = Path("output")
PREV = OUT / "prev"
# Local copy of the team's SharePoint "Programs" table. For the automated
# flow, point this at the OneDrive-synced copy so it is always current.
DEFAULT_SHAREPOINT_LIST = Path("sharepoint") / "programs_list.xlsx"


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
    ap.add_argument("--no-triage", action="store_true", help="Skip the triage stage (and the cross-check, which needs it).")
    ap.add_argument("--no-crosscheck", action="store_true",
                    help="Skip exporting and cross-checking against the SharePoint list.")
    ap.add_argument("--sharepoint-list", default=str(DEFAULT_SHAREPOINT_LIST),
                    help=f"Copy of the SharePoint Programs table (default: {DEFAULT_SHAREPOINT_LIST}).")
    ap.add_argument("--drop-possible", action="store_true",
                    help="Leave POSSIBLE DUPLICATE rows out of the import files too.")
    args = ap.parse_args()

    OUT.mkdir(exist_ok=True)
    manifest_path = OUT / "manifest.json"
    programs_path = OUT / "programs.json"

    print("[1/4] discovery ...")
    disc = run_discovery(
        config_dir="config/provinces",
        out=str(manifest_path),
        log_file=str(OUT / "discovery.log"),
        provinces=args.provinces,
    )
    print(f"      discovered {disc['program_count']} program(s) across {disc['provinces']}")

    print("[2/4] extraction ...")
    extr = run_extraction(
        manifest=str(manifest_path),
        out_json=str(programs_path),
        out_csv=str(OUT / "programs.csv"),
        log=str(OUT / "run_log.json"),
    )
    print(f"      wrote {extr['records_written']} record(s)")

    if not args.no_triage:
        print("[3/4] triage ...")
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

    if args.no_triage or args.no_crosscheck:
        print("[4/4] cross-check skipped.")
    else:
        print("[4/4] export + cross-check against the SharePoint list ...")
        run_crosscheck(programs_path, Path(args.sharepoint_list), args.drop_possible)

    archive_prev()
    print("done.")


def run_crosscheck(programs_path: Path, sharepoint_list: Path, drop_possible: bool) -> None:
    """Export each province in this run (clean records, as export_province.py
    does) and remove programs already in the SharePoint list. A missing list
    is a warning, never a failed run: the exports are still written."""
    records = json.loads(programs_path.read_text(encoding="utf-8"))
    provinces = sorted({str(r.get("province", "")).upper() for r in records if r.get("province")})
    if not provinces:
        print("      no records to export.")
        return
    export_provinces(str(programs_path), provinces, [CLEAN], str(OUT))

    if not sharepoint_list.exists():
        print(f"      ! SharePoint list not found at {sharepoint_list}; exports written, cross-check skipped.")
        print("        Download the Programs table there, or pass --sharepoint-list PATH.")
        return

    print(f"\n      cross-checking against {sharepoint_list}")
    for prov in provinces:
        scraped = OUT / prov / f"programs_{prov}.xlsx"
        if not scraped.exists():
            continue
        summary = crosscheck(str(sharepoint_list), str(scraped), drop_possible=drop_possible)
        counts = summary["counts"]
        already = counts["DUPLICATE (link)"] + counts["DUPLICATE (name)"]
        print(f"      {prov}: {counts['NEW']} new, {already} already in the list, "
              f"{counts['POSSIBLE DUPLICATE']} to review -> {summary['import_path']}")
        for scraped_name, existing_name, note in summary["possible"]:
            print(f"          ? {scraped_name[:50]}  ~  {existing_name[:50]}  ({note})")


if __name__ == "__main__":
    main()