"""
triage.py
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

CLEAN = "clean"
NEEDS_FALLBACK = "needs_fallback"
NON_GRANT_SKIP = "non_grant_skip"
NOT_A_PROGRAM = "not_a_program"

# Core fields whose emptiness signals a possible extraction failure.
CORE_FIELDS = ["eligibility_requirements", "financial_assistance", "eligible_expenses"]

# A record at/above this confidence with no flags is treated as clean.
CLEAN_CONFIDENCE = 0.8

# Signals that a program is NOT a standard cost-share/grant program, so
# missing eligibility/eligible-expenses is expected rather than a failure.
# Matched against program_name + description.
NON_GRANT_PATTERNS = [
    r"insurance\b", r"income protection", r"agristability", r"agri-?invest",
    r"production insurance", r"crop insurance",
    # BRM hub pages (AgriInsurance, AgriStability, AgriInvest, AgriRecovery)
    r"business risk management", r"gestion des risques de l['’]entreprise",
    r"\baward(s)?\b", r"recognition", r"century farm", r"hall of fame",
    r"premises id", r"traceability regist", r"\bregistry\b",  # registries, not grants
    # compensation for wildlife losses, delivered through crop insurance
    # (BC's Agriculture Wildlife Program is caught by its URL instead)
    r"wildlife (damage )?compensation",
    # French
    # (not bare "assurance": "Quality Assurance" programs are grants)
    r"^assurance\b", r"programme d['’]assurance", r"assurance[- ]r[ée]colte", r"assurance[- ]stabilisation",
    r"\bprix\b", r"\bregistre\b", r"agri-?qu[ée]bec",
]
NON_GRANT_RE = re.compile("|".join(NON_GRANT_PATTERNS), re.IGNORECASE)

# The page's URL often says what kind of program it is even when its name
# doesn't (BC files compensation programs like the Agriculture Wildlife
# Program under ".../agriculture-insurance-and-income-protection-programs/").
NON_GRANT_URL_RE = re.compile(r"insurance|income-protection", re.IGNORECASE)

# Pages that say outright they give no money (referral/navigation services).
NO_DIRECT_FUNDING_RE = re.compile(
    r"(does not|doesn't|will not) (offer|provide|give) (any )?(direct )?(funding|financial)", re.IGNORECASE
)

# Pages that are not programs at all: framework explainers, program
# directories. Matched on the NAME only. These are excluded from exports.
NOT_A_PROGRAM_PATTERNS = [
    r"policy frameworks?$",
    r"^(agricultur(e|al) )?programs and services$",
    # the funding framework itself (its landing page or overall guide)
    r"^sustainable canadian agricultural partnership( \(sustainable cap\))?( program guide)?$",
    # a department's home page: "Agriculture, Aquaculture and Fisheries -
    # New Brunswick", "Department of Agriculture and Agri-Food"
    r"^(department of |ministry of )?agriculture,? aquaculture,? and fisheries( [-–] [a-z .]+)?$",
    r"^(department of |ministry of )?agriculture and agri-food( [-–] [a-z .]+)?$",
    # a list of other agencies' incentives (NB "Solar Energy Project
    # Incentives and Programs": NB Power, Canada Greener Homes)
    r"project incentives and programs$",
]
NOT_A_PROGRAM_RE = re.compile("|".join(NOT_A_PROGRAM_PATTERNS), re.IGNORECASE)

# Topic/hub pages ("Animals", "Plants", "Land", "Food Safety & Quality",
# a department home page): a short name with no program word, and no
# eligibility or eligible expenses. Checked AFTER the non-grant patterns, so
# "AgriStability" or "Premises ID" stay non-grant.
PROGRAM_WORD_RE = re.compile(
    r"program|initiative|fund|grant|rebate|assistance|incentive|subsid|insurance|scholarship|bursar|"
    r"award|loan|stream|partnership|strategy|service|support|recovery|research|development|"
    r"aide|volet|appui|prime|soutien|relance|subvention|"
    # AgriStability, AgriInsurance... but not plain "agriculture"/"agricultural"
    r"\bagri(?!cultur)[a-z]+",
    re.IGNORECASE,
)
TOPIC_PAGE_MAX_WORDS = 4
TOPIC_DESCRIPTION_PROGRAM_RE = re.compile(
    r"\b(program|programme|initiative|funding|funds?|grants?|rebates?|cost-share|aide financi[eè]re|subventions?|financement)\b",
    re.IGNORECASE,
)


def _looks_like_topic_page(record: dict) -> bool:
    name = str(record.get("program_name", "") or "").strip()
    if not name or len(name.split()) > TOPIC_PAGE_MAX_WORDS or PROGRAM_WORD_RE.search(name):
        return False
    # Topic pages are web pages; a PDF is a document about a program.
    if str(record.get("source_url", "") or "").lower().split("?")[0].endswith(".pdf"):
        return False
    # A page whose description speaks of a program or its funding is a
    # program page with thin details, not a topic hub.
    if TOPIC_DESCRIPTION_PROGRAM_RE.search(str(record.get("description", "") or "")):
        return False
    if str(record.get("eligibility_requirements", "") or "").strip():
        return False
    return not str(record.get("eligible_expenses", "") or "").strip()


MONEY_OR_PERCENT_RE = re.compile(r"\$\s?\d|\d[\s\u00a0\u202f]?%|\d[\s\u00a0\u202f]?\$")
# Funding described in words, without an amount ("provides cost-share
# funding support"): still a grant, so not "no funding mentioned".
FUNDING_WORDS_RE = re.compile(
    r"\b(cost[- ]shared?\s+(funding|basis)|provides?\s+cost[- ]share|funding support|financial (support|assistance|incentives?)|"
    r"provides? (funding|grants?)|grants? (of|up to)|aide financi[eè]re|subventions?)\b",
    re.IGNORECASE,
)
# Set by extraction on a program known only from its card on a listing
# page: missing funding there means the card was short, not that the
# program pays nothing.
LISTING_CARD_MARKER = "from its listing card only"
NO_FUNDING_FLAG = "triage: no funding amount or funding section found anywhere -- treated as a non-funding service; verify"

# Flags that indicate content is WRONG (not merely thin) -- these keep a
# record in NEEDS_FALLBACK even if it looks otherwise filled.
CONTENT_WRONG_MARKERS = (
    "bare numbers only", "form/contact boilerplate", "404/error page",
    "captured a section header but not its list items",
    "only the generic supplier/invoice rule",
    "ends mid-sentence",
    "contains cover-page/boilerplate text",
    "shared with",
)


def flag_shared_content(records: list[dict], min_len: int = 80) -> None:
    """Cross-record check. A description or program name that is identical
    across several DIFFERENT programs is page furniture (a site banner, or a
    splitter handing every child the parent's text), not program content.
    Each record looks fine on its own, so only a cross-record pass sees it.
    Appends a quality flag in place."""
    from collections import defaultdict

    # Grouped per province: the same national program name (e.g. Resilient
    # Agricultural Landscape Program) legitimately appears in several
    # provinces, and must not be read as one site's banner.
    def _province(r: dict) -> str:
        prov = r.get("province")
        if prov:
            return str(prov).upper()
        return str(r.get("program_id") or "").split("-", 1)[0].upper()

    for field, min_chars in (("description", min_len), ("program_name", 10)):
        groups = defaultdict(set)
        for r in records:
            v = " ".join(str(r.get(field) or "").split()).lower()
            if len(v) >= min_chars:
                groups[(_province(r), v)].add(r.get("program_id"))
        for r in records:
            v = " ".join(str(r.get(field) or "").split()).lower()
            n = len(groups.get((_province(r), v), ()))
            if n >= 2:
                msg = f"{field}: shared with {n - 1} other program(s) (site banner or splitter reuse?)"
                flags = r.setdefault("quality_flags", [])
                if msg not in flags:
                    flags.append(msg)


@dataclass
class TriageResult:
    clean: list[dict] = field(default_factory=list)
    needs_fallback: list[dict] = field(default_factory=list)
    non_grant_skip: list[dict] = field(default_factory=list)
    not_a_program: list[dict] = field(default_factory=list)

    def counts(self) -> dict:
        total = len(self.clean) + len(self.needs_fallback) + len(self.non_grant_skip) + len(self.not_a_program)
        return {
            "clean": len(self.clean),
            "needs_fallback": len(self.needs_fallback),
            "non_grant_skip": len(self.non_grant_skip),
            "not_a_program": len(self.not_a_program),
            "total": total,
        }


def _looks_non_grant(record: dict) -> bool:
    name = record.get("program_name", "") or ""
    if NON_GRANT_RE.search(name):
        return True
    if NON_GRANT_URL_RE.search(record.get("source_url", "") or ""):
        return True
    all_text = " ".join(str(record.get(f, "") or "") for f in ("description", "financial_assistance", "eligibility_requirements"))
    if NO_DIRECT_FUNDING_RE.search(all_text):
        return True
    desc_head = (record.get("description", "") or "")[:120]
    strong = re.compile(r"\b(is|provides) (an? )?(insurance|recognition|award)", re.IGNORECASE)
    return bool(strong.search(desc_head))


def _has_content_wrong_flag(record: dict) -> bool:
    return any(
        any(m in f for m in CONTENT_WRONG_MARKERS)
        for f in (record.get("quality_flags") or [])
    )


def _mentions_no_funding(record: dict) -> bool:
    """No funding section, no eligible expenses, and no $ or % anywhere in
    the description: a service or policy page (land matching, right-to-farm
    guidance), not a grant whose extraction failed."""
    if str(record.get("financial_assistance", "") or "").strip():
        return False
    if str(record.get("eligible_expenses", "") or "").strip():
        return False
    if any(LISTING_CARD_MARKER in f for f in (record.get("quality_flags") or [])):
        return False
    description = str(record.get("description", "") or "")
    if FUNDING_WORDS_RE.search(description):
        return False
    return not MONEY_OR_PERCENT_RE.search(description)


def _empty_core_count(record: dict) -> int:
    return sum(1 for f in CORE_FIELDS if not str(record.get(f, "")).strip())


def classify_record(record: dict) -> tuple[str, str]:
    """Return (route, reason)."""
    confidence = record.get("extraction_confidence", 0.0) or 0.0
    flags = record.get("quality_flags") or []
    empty_core = _empty_core_count(record)

    # 0. Not a program at all (framework explainer, program directory).
    if NOT_A_PROGRAM_RE.search(str(record.get("program_name", "") or "").strip()):
        return NOT_A_PROGRAM, "page describes a framework or lists programs; it is not a program itself"

    # 1. Clearly clean: high confidence, no flags, nothing critical missing.
    if confidence >= CLEAN_CONFIDENCE and not flags and empty_core == 0:
        return CLEAN, "high confidence, no flags, core fields present"

    # 2. Content-wrong flag (bare numbers / boilerplate / 404 / header-only)
    #    always warrants a fallback attempt UNLESS it's a non-grant page.
    content_wrong = _has_content_wrong_flag(record)

    # 3. Decide non-grant BEFORE calling it a failure. A low score on an
    #    insurance/award/registry page is expected, not fixable by an LLM.
    if _looks_non_grant(record) and (confidence < CLEAN_CONFIDENCE or empty_core > 0):
        return NON_GRANT_SKIP, "matches non-grant pattern (insurance/award/registry/policy); missing grant fields are expected"

    # 3a. Topic/hub page rather than a program.
    if _looks_like_topic_page(record):
        return NOT_A_PROGRAM, "topic/hub page: short name with no program word, and no eligibility or expenses"

    # 3b. No funding mentioned anywhere: a service/policy page. Routed to
    #     non-grant, but flagged so a reviewer confirms it (a grant whose
    #     funding extraction failed completely would look the same).
    if not content_wrong and _mentions_no_funding(record):
        if NO_FUNDING_FLAG not in flags:
            record.setdefault("quality_flags", []).append(NO_FUNDING_FLAG)
        return NON_GRANT_SKIP, "no funding mentioned anywhere (service/policy page); flagged for review"

    # 4. Genuine extraction shortfall on a grant page -> fallback candidate.
    if content_wrong:
        return NEEDS_FALLBACK, f"content-wrong flag: {'; '.join(flags)}"
    if empty_core >= 2:
        return NEEDS_FALLBACK, f"{empty_core}/{len(CORE_FIELDS)} core fields empty"
    if confidence < CLEAN_CONFIDENCE and empty_core >= 1:
        return NEEDS_FALLBACK, f"low confidence ({confidence}) with {empty_core} core field(s) empty"

    # 5. Middling but not clearly broken: keep as clean (don't spend an LLM
    #    call on a record that's probably fine, e.g. a grant with no eligible
    #    -expenses concept but everything else present).
    return CLEAN, "acceptable: no content-wrong flag, <=1 core field missing"


def triage(records: list[dict]) -> TriageResult:
    result = TriageResult()
    flag_shared_content(records)
    for record in records:
        route, reason = classify_record(record)
        record["_triage"] = {"route": route, "reason": reason}
        getattr(result, route).append(record)
    return result


def report(result: TriageResult, by_province: bool = True) -> str:
    lines = []
    c = result.counts()
    total = c["total"] or 1
    lines.append("=" * 64)
    lines.append(f"TRIAGE REPORT  --  {c['total']} records")
    lines.append("=" * 64)
    lines.append(f"  CLEAN           : {c['clean']:3}  ({100*c['clean']//total}%)  -> straight to classification")
    lines.append(f"  NEEDS_FALLBACK  : {c['needs_fallback']:3}  ({100*c['needs_fallback']//total}%)  -> LLM candidates (the expensive path)")
    lines.append(f"  NON_GRANT_SKIP  : {c['non_grant_skip']:3}  ({100*c['non_grant_skip']//total}%)  -> low score is EXPECTED; do NOT send to LLM")
    lines.append(f"  NOT_A_PROGRAM   : {c['not_a_program']:3}  ({100*c['not_a_program']//total}%)  -> framework/directory pages; excluded")

    if by_province:
        provs = {}
        for route in ("clean", "needs_fallback", "non_grant_skip", "not_a_program"):
            for r in getattr(result, route):
                provs.setdefault(r.get("province", "??"), {"clean": 0, "needs_fallback": 0, "non_grant_skip": 0, "not_a_program": 0})
                provs[r.get("province", "??")][route] += 1
        lines.append("\n  by province:")
        for pv in sorted(provs):
            d = provs[pv]
            lines.append(f"    {pv}: clean={d['clean']} fallback={d['needs_fallback']} non_grant={d['non_grant_skip']} not_program={d['not_a_program']}")

    if result.needs_fallback:
        lines.append("\n  NEEDS_FALLBACK detail (the actual LLM workload):")
        for r in result.needs_fallback:
            lines.append(f"    - {r.get('program_name','?')[:48]:48} | {r['_triage']['reason'][:50]}")
    if result.non_grant_skip:
        lines.append("\n  NON_GRANT_SKIP detail (correctly withheld from LLM):")
        for r in result.non_grant_skip:
            lines.append(f"    - {r.get('program_name','?')[:48]:48} | {r['_triage']['reason'][:50]}")
    if result.not_a_program:
        lines.append("\n  NOT_A_PROGRAM detail (excluded):")
        for r in result.not_a_program:
            lines.append(f"    - {r.get('program_name','?')[:48]:48}")
    lines.append("=" * 64)
    return "\n".join(lines)


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description="Triage extracted programs.json into clean/fallback/non-grant.")
    ap.add_argument("programs_json")
    ap.add_argument("--out", default=None, help="Write routed records (with _triage) to this JSON.")
    args = ap.parse_args()

    with open(args.programs_json, "r", encoding="utf-8") as f:
        records = json.load(f)

    result = triage(records)
    print(report(result))

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump({
                "clean": result.clean,
                "needs_fallback": result.needs_fallback,
                "non_grant_skip": result.non_grant_skip,
                "not_a_program": result.not_a_program,
            }, f, indent=2, ensure_ascii=False)
        print(f"\nRouted records written to {args.out}")


if __name__ == "__main__":
    main()