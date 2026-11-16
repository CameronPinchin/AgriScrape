"""
export_province.py -- build a per-province deliverable from a pipeline run.

Reads output/programs.json, runs triage (the same deterministic routing as
the pipeline), and writes, for each requested province:

    output/<PROV>/programs_<PROV>.xlsx   SharePoint layout, only the chosen routes
    output/<PROV>/programs_<PROV>.csv    same records, extraction schema (give to Copilot)

Why not just filter output/programs.xlsx by hand? That file is written during
extraction, BEFORE triage, so problems triage finds across records (e.g. five
programs sharing one description) are not shaded there. This export uses the
triage result, so only records triage passed get in.

Usage (from the AgriScrape folder):
    python3 export_province.py ON
    python3 export_province.py ON BC NS
    python3 export_province.py ON --include clean non_grant_skip
    python3 export_province.py ON --programs output/programs.json --out-dir output

Then, after Copilot classifies programs_ON.csv:
    python3 -m classification.merge output/ON/programs_ON.xlsx reply.csv
"""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path

from extraction.output_writer import write_csv, write_xlsx
from triage.triage import CLEAN, NEEDS_FALLBACK, NON_GRANT_SKIP, triage

ROUTES = (CLEAN, NON_GRANT_SKIP, NEEDS_FALLBACK)


def export(programs_path: str, provinces: list[str], include: list[str], out_dir: str) -> None:
    records = json.loads(Path(programs_path).read_text(encoding="utf-8"))
    # Triage runs over ALL provinces together so the cross-record "shared
    # text" check sees everything, then results are split per province.
    records = copy.deepcopy(records)
    triage(records)

    for prov in provinces:
        prov = prov.upper()
        mine = [r for r in records if str(r.get("province", "")).upper() == prov]
        if not mine:
            print(f"{prov}: no records in {programs_path} -- skipped")
            continue

        keep = [r for r in mine if r["_triage"]["route"] in include]
        left_out = [r for r in mine if r["_triage"]["route"] not in include]

        target_dir = Path(out_dir) / prov
        xlsx = write_xlsx(keep, str(target_dir / f"programs_{prov}.xlsx"))
        csv_path = write_csv(keep, str(target_dir / f"programs_{prov}.csv"))

        print(f"\n{prov}: {len(keep)} of {len(mine)} record(s) exported ({', '.join(include)})")
        print(f"  {xlsx}")
        print(f"  {csv_path}")
        if left_out:
            print(f"  Left out ({len(left_out)}):")
            for r in left_out:
                name = str(r.get("program_name", "?"))[:55]
                reason = r["_triage"]["reason"][:70]
                print(f"    - [{r['_triage']['route']}] {name} | {reason}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Export triaged records for one or more provinces.")
    ap.add_argument("provinces", nargs="+", help="province codes, e.g. ON BC NS")
    ap.add_argument("--include", nargs="+", default=[CLEAN], choices=ROUTES,
                    help="triage routes to export (default: clean)")
    ap.add_argument("--programs", default="output/programs.json")
    ap.add_argument("--out-dir", default="output")
    args = ap.parse_args()
    export(args.programs, args.provinces, args.include, args.out_dir)


if __name__ == "__main__":
    main()
