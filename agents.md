# AGENTS.md — AgriScrape

> Context file for any LLM-based assistant (or human) picking up this project.
> Read this top to bottom before changing code. It explains not just *what*
> the system does but *why* it is built the way it is — the rationale is what
> keeps you from re-introducing bugs that were already fixed.

---

## 1. What this project is

AgriScrape discovers and extracts **Canadian provincial agricultural funding
program data** from provincial government websites, and turns it into clean,
structured records. Governments publish these programs with no shared format:
data lives in HTML pages and/or PDF guidelines, and every province's site is
different.

The end goal: a maintained, re-runnable dataset of agricultural programs
across **all ten provinces**, each program described by a fixed set of fields.

**Supported provinces:** Ontario (ON), Nova Scotia (NS),
British Columbia (BC). Alberta (AB), Saskatchewan (SK),
New Brunswick (NB), Newfoundland & Labrador (NL).
**To be added**: Manitoba (MB),  Quebec (QC), Prince Edward Island (PE)
**Explicitly excluded:** the three territories — Yukon (YT), Northwest
Territories (NT), Nunavut (NU). Do not add them.

---

## 2. Hard constraints

1. **The core pipeline is LLM-free.** Discovery and extraction use pure Python
   (`requests`, `BeautifulSoup`, `pdfplumber`, `re`). There is **no API budget**.
   A full run must cost nothing and be fully reproducible. An LLM may be added
   **only** as a gated local fallback (see §9) — never in the default path.
2. **Deterministic and reproducible.** Same input → same output, every run.
   This is what makes incremental re-runs and change detection correct.
3. **Config-driven, not province-specific code.** Adding a province should mean
   adding a JSON config file, not editing application logic. Keep province
   specifics in `config/provinces/<name>.json`.
4. **Fail loud and local.** A broken page should produce a flagged/low-confidence
   record or a logged skip — never a silent wrong value, and never a crash that
   stops the whole run. See §8.

---

## 3. Architecture — Three stages

```
  DISCOVERY                 EXTRACTION                 CLASSIFICATION
 (manifest_creation)        (agriScrape)               (separate stage)
        │                        │                            │
  crawl province           read manifest,               triage records,
  sites, score links,      pick best doc(s)             LLM fallback on
  filter dead/junk    ───▶  per program, pull    ───▶   deficient ones
        │                   fields                       (future)
        ▼                        ▼                            ▼
   manifest.json          programs.json / .csv        final dataset
```

- **Stages communicate only through files** (`manifest.json`, then
  `programs.json`). This separation is deliberate: each stage evolves and is
  tested independently.
- **Discovery and Extraction** are being merged into one orchestrated project
  (see §11) but remain logically distinct stages.
- **Classification** stays a *separate* stage the orchestrator calls, never code
  merged into extraction — it has a different dependency profile (LLM/API) and a
  different iteration rhythm. The `programs.json` file is the interface.

---

## 4. Repository layout (merged target)

```
agriScrape/
├── run.py                    # orchestrator: discovery → extraction → triage → archive
├── config/
│   └── provinces/            # ontario.json, nova_scotia.json, british_columbia.json, ...
├── common/                   # shared by BOTH phases — ONE canonical copy each
│   ├── models.py             #   ProgramSource, DiscoveredDocument, ALLOWED_DOCUMENT_TYPES,
│   │                         #   canonicalize_url, content_hash, generate_program_id,
│   │                         #   generate_document_id, utcnow_iso
│   ├── idgen.py              #   (if separate) canonicalize_url, generate_program_id
│   ├── crawler.py            #   fetch() + RawDocument
│   └── discovery_filters.py  #   domain_allowed, looks_like_dead_page
├── discovery/                # (formerly manifest_creation)
│   ├── main.py               #   run()/main(); discover_province, fetch_and_classify
│   ├── finder.py             #   link discovery + scoring + section scoping
│   ├── document_classifier.py#   classify a document's ROLE (guidelines/resource/...)
│   ├── validator.py          #   validate_programs + dead/junk doc pruning
│   ├── config_loader.py      #   loads province JSON → ProvinceConfig
│   ├── exporter.py           #   writes manifest.json
│   └── logging_config.py
├── extraction/               # (formerly agriScrape)
│   ├── main.py               #   run()/main(); process_program, build_record
│   ├── fetcher.py            #   fetch_document + FetchedDocument
│   ├── pdf_parser.py         #   extract_pdf_text (pdfplumber)
│   ├── section_extractor.py  #   HTML + PDF section splitting (structure-aware)
│   ├── field_extractor.py    #   the 6/7 fields + quality_flags QA layer
│   ├── subprogram_splitter.py#   umbrella/schedule + index/listing page splitting
│   ├── incremental.py        #   skip-unchanged logic (content_hash diff)
│   ├── validator.py          #   validate_record (confidence + issues)
│   └── output_writer.py      #   programs.json / programs.csv / run_log.json
├── triage/
│   └── triage.py             #   route records: clean / needs_fallback / non_grant_skip
├── fallback/                 # (future) local-LLM rescue for needs_fallback records
└── output/
    ├── manifest.json         # discovery output = extraction input
    ├── programs.json         # extraction output (the dataset)
    ├── programs.csv
    ├── run_log.json
    └── prev/                 # archived previous run, for incremental diffing
        ├── manifest.json
        └── programs.json
```

> **The `common/` package is load-bearing.** Discovery and extraction MUST
> compute identical `program_id`/`document_id`/`content_hash` values, or
> incremental change-detection silently breaks. Keep exactly one copy of the ID
> and hashing logic, imported by both. Historically these were duplicated across
> two projects and drifted — do not let that happen again.

---

## 5. Data contracts

### 5.1 `manifest.json` (discovery → extraction)

Program-centric, **not** page-centric: one entry per logical program, holding
every authoritative document for it.

```jsonc
{
  "manifest_version": "2.0",
  "generated_at": "<iso timestamp>",
  "program_count": 83,
  "programs": [
    {
      "program_id": "bc-d2e3b88bb8",          // province + sha1(canonical_url)[:10]
      "province": "BC",
      "program_name_hint": "Agri-Ecosystem Stewardship Initiative",
      "canonical_url": "https://.../agri-ecosystem-stewardship-initiative",
      "authority": "British Columbia Ministry of Agriculture and Food",
      "discovery_keywords_matched": ["initiative"],
      "discovery_score": 0.137,
      "status": "validated",
      "crawl_timestamp": "<iso>",
      "documents": [
        {
          "document_id": "bc-d2e3b88bb8-doc-d2e3b88b", // program_id + sha1(canonical)[:8]
          "url": "https://.../page/",
          "canonical_url": "https://.../page",
          "document_type": "guidelines",   // see ALLOWED_DOCUMENT_TYPES
          "content_type": "html",          // "html" | "pdf" | "unknown"
          "http_status": 200,
          "content_hash": "<sha256 of fetched bytes, or null on fetch failure>",
          "crawl_timestamp": "<iso>",
          "fetch_error": null
        }
      ]
    }
  ]
}
```

- **`content_hash` is the change-detection signal.** Present iff the fetch
  succeeded (HTTP 200). Null means 404/error. Incremental mode diffs the set of
  `(document_id, content_hash)` pairs between runs.
- **`document_type`** values (`ALLOWED_DOCUMENT_TYPES`): `landing_page`,
  `program_page`, `guidelines`, `application_form`, `resource`, `faq`,
  `news_release`, `unknown`. **`resource` must be in this set** or the validator
  rejects resource-classified docs (see §7, the classifier fix).

### 5.2 `programs.json` (extraction output = the dataset)

One record per program (umbrella/index pages expand to several — see §6).

```jsonc
{
  "province": "BC",
  "program_id": "bc-7ef85315d7",
  "source_url": "https://.../agri-business-planning-program",
  "program_name": "B.C. Agri-Business Planning Program",
  "description": "...",
  "year": "2026",                        // single year, range, or "Ongoing"
  "eligibility_requirements": "...",
  "financial_assistance": "...",         // FREE-TEXT string (decided, not structured)
  "eligible_expenses": "...",
  "extraction_confidence": 0.8,          // filled_core_fields / 5, halved if flagged
  "quality_flags": [],                   // list of content-quality problems; [] = clean
  "parent_program_id": "on-6cf8acda5b"   // present only on schedule/index children
}
```

### 5.3 The six target fields + the schema rules

The dataset describes each program with six fields (a seventh, dates/`year`, is
soft):

1. **program_name** — REQUIRED (bare-minimum identification)
2. **province** — REQUIRED (given, not extracted)
3. **description** — REQUIRED (bare-minimum identification)
4. **year** / start-end date — OPTIONAL (hard to get; not a failure if missing)
5. **eligibility_requirements** — expected for grant programs; legitimately
   absent for non-grant programs (insurance, awards, registries)
6. **financial_assistance** — FREE-TEXT string. **Decision: kept free-text**
   (e.g. "up to 70%, $500–$2,000"), NOT structured. Structured extraction was
   considered and rejected as too failure-prone for a rule-based extractor.
7. **eligible_expenses** — expected for grant programs; legitimately absent for
   non-grant programs.

**Key distinction the whole system turns on:** a missing field because
*extraction failed* (fixable, worth an LLM fallback) vs. missing because *the
data legitimately isn't there* (a non-grant program — insurance/award/registry —
that has no eligibility/expenses section). Triage (§10) separates these. Do not
treat every empty field as a failure.

### 5.4 Deterministic IDs

- `program_id = "{province_code_lower}-{sha1(canonical_url)[:10]}"`
- `document_id = "{program_id}-doc-{sha1(canonical_url)[:8]}"`
- **Canonicalization** strips fragments, trailing slashes, tracking params, and
  Ontario's `redirect_id`/`redirect_year` query params. Stable canonical URL →
  stable ID across runs. This is the backbone of dedup and incremental skipping.

---

## 6. Special page shapes (extraction)

Two page shapes expand ONE manifest entry into MANY records. Both are strictly
**one hop** (a child is never itself expanded — bounds the crawl, prevents loops):

- **Umbrella / schedule pages** — a program page linking to "Schedule 1..N"
  child pages, each a distinct sub-program (e.g. Ontario's Biosecurity
  Enhancement Initiative → 7 schedules). Each schedule becomes its own record;
  the umbrella page itself is not emitted. Children carry `parent_program_id`.
- **Index / listing pages** — a page listing many programs with status markers
  ("Accepting Applications", "Program Closed") + "Learn More" links (e.g.
  adaptcouncil.org). Each child program becomes its own record; the listing page
  is not emitted.

Handled in `subprogram_splitter.py`; driven from `process_program()` in
extraction `main.py`.

---

## 7. Document selection — the single biggest quality lever

**The #1 source of bad records is selecting the WRONG document, not bad parsing.**
A program page links to guidelines, forms, sample logs, templates, translations,
etc. The parser usually works; it just gets pointed at the wrong file.

Two mechanisms keep the right document primary:

1. **Classifier (`document_classifier.py`)** assigns a ROLE. Critical history:
   it used to default *any* unlabeled PDF to `guidelines`, so sample logs and
   templates outranked the real program page (the infamous
   `"SAMPLE MEETING AND SERVICES PROVISION LOG"` record). Fixed by adding a
   **`resource`** type with URL patterns (sample / checklist / template /
   resource / translated / punjabi / example / guide / worksheet / tool /
   factsheet / case-study / presentation) checked **before** the
   pdf→guidelines fallback. Genuine guidelines (filename contains
   "guideline"/"program guide") still win.
2. **Ordering + hard cap (extraction `main.py`)** — `DOC_TYPE_PRIORITY` ranks
   docs: `guidelines=0, landing_page=1, unknown=2, resource=3,
   application_form=4, faq=5, news_release=6`. `order_and_cap_documents()` sorts
   then keeps only the top **`MAX_DOCUMENTS_PER_PROGRAM` (=3)**. This bounds
   worst-case fetches (a 17-PDF program → 3 fetches, ~43% fewer fetches across
   BC) and makes `documents[0]` — used for both the page-shape probe and primary
   extraction — reliably a real program document. The cap is safe *because* the
   classifier now sinks resource docs below real ones; if you weaken the
   classifier, revisit the cap.

---

## 8. Fault tolerance & maintainability (design posture)

This project **will not be maintained by its author forever.** The guiding
requirement: a stranger should be able to diagnose a break and add/fix a
province in under an hour, using the docs, without understanding the whole
system. Concretely:

- **Don't couple to deep page structure.** Match on semantic signals (headings,
  keywords, URL shape), not fragile CSS/XPath paths. Government sites get
  redesigned; assume the structure will change.
- **Every failure is traceable to a specific province / page / rule** via the
  run log. Large runs must be fully auditable through logs.
- **Confidence + quality_flags on every record.** The system must *know* when a
  field is untrustworthy, not silently emit it. `quality_flags` inspects field
  *content* (form boilerplate, bare-number financial values,
  header-without-list, generic names, 404/dead-page text); when any fire,
  confidence is halved so bad records sort to the bottom for review.
- **Conservative pruning.** The discovery validator drops dead/junk docs only
  when a live sibling remains; a dead doc that is a program's only source is
  KEPT and flagged, so the problem is visible rather than the program vanishing.
- **The three flavors of "fault tolerance against page changes"** — be clear
  which one a task means: (a) *detect* change (have it, via `content_hash`),
  (b) *don't crash* on structural change (graceful degradation + flags), (c)
  *self-heal* selectors (hard; this is the natural job of the LLM fallback, not
  the rule core).

---

## 9. The LLM fallback (planned, not built)

A **gated local fallback**, never the default path. Architecture:

```
scraper → programs.json → triage → clean records ──────────────▶ output
                                  └ needs_fallback → LLM → re-validate → output
                                  └ non_grant_skip ─────────────▶ output (as-is)
```

Rules, verified by experiment and non-negotiable for whoever builds this:

- **Runs only on triage `needs_fallback` records** — the messy tail, never the
  clean majority. Keeps the expensive stage small.
- **Feed it the RAW document text** (the best document discovery already
  identified), not the scraper's already-degraded output — otherwise it inherits
  the same handicap.
- **LLM output MUST re-pass `validate_record` + `quality_flags`.** A small model
  can fail *silently and confidently* — a local test (Qwen 0.8B on the NS "Get
  Growing" page) had one run return `financial: null` when the real answer was
  `$30,000`. If LLM output bypasses the gate, you've replaced a *flagged* failure
  with a *silent* one, which is worse. The LLM is a candidate-improver, not an
  authority; if its output still fails, the record stays quarantined.
- **Constrain output to the schema** (Ollama JSON-schema / grammar-constrained
  generation) to kill structural drift.
- **Cache LLM results keyed on document `content_hash`** so unchanged pages
  aren't re-sent every run (cost + determinism).
- Local model feasibility confirmed: a sub-1B quantized model (Qwen 0.8B via
  Ollama, `num_ctx 16384 temp 0.0`) extracted the 6 fields well from raw HTML.
  Hardware target: runs on CPU or ~4GB VRAM for 3B; ~8GB for 7B.

**Before building the fallback, shrink its workload upstream.** Every record
that discovery/extraction fixes is one the LLM never touches. Use triage as a
measurement loop: fix something, re-run, watch `needs_fallback` drop.

---

## 10. Triage (`triage/triage.py`)

Routes each `programs.json` record into exactly one of:

- **CLEAN** — confidence ≥ 0.8, no flags, core fields present → straight through.
- **NEEDS_FALLBACK** — genuine extraction shortfall on a grant page
  (content-wrong flag, or ≥2 core fields empty) → LLM candidate.
- **NON_GRANT_SKIP** — low score is *expected* (insurance / award / registry /
  AgriStability / Premises ID). Missing grant fields are correct here; do NOT
  send to the LLM.

**Tuning caveat:** non-grant detection must anchor on the program **name**, not
the description. An earlier version matched descriptions and false-positived
real grants (ABPP, Land Matching, Tree Fruit) that merely *mention* insurance.
`NON_GRANT_PATTERNS` and the confidence/field thresholds are tuning surfaces —
expect to refine them as new provinces flow through. Latest BC run:
4 clean / 14 needs_fallback / 5 non_grant_skip (the 60% fallback rate is a
signal that extraction still has upstream headroom, not a target).

---

## 11. Incremental re-runs (`incremental.py`)

`--incremental` mode skips re-extraction of unchanged programs:

- Classifies each program NEW / CHANGED / UNCHANGED by diffing the
  `(document_id, content_hash)` set between the previous and current manifest.
- Only NEW + CHANGED are extracted; UNCHANGED reuse their prior record from the
  previous `programs.json`.
- Cold start (no previous files) = extract everything (safe default).
- Edge cases handled: doc 404 in both runs = stable UNCHANGED (not re-extracted
  forever); 404↔fetched transition = CHANGED; UNCHANGED with no prior record =
  forced re-extract.
- **Archive ordering matters:** `output/prev/` must hold the *previous* run
  during extraction, and be overwritten only *after* a successful run. `run.py`
  archives at the END. Archiving at the start makes incremental diff against
  itself.

---

## 12. Per-province config

`config/provinces/<name>.json`:

```jsonc
{
  "province_name": "British Columbia",
  "province_code": "BC",
  "authority": "British Columbia Ministry of Agriculture and Food",
  "entry_points": ["https://.../agriculture-seafood/programs"],
  "discovery_keywords": ["program","funding","grant","cost-share",...],
  "document_type_keywords": {
    "guidelines": ["guideline","guidelines","program-guide"],
    "application_form": ["application","apply","intake"],
    "faq": ["faq"], "news_release": ["news-release","news"]
  },
  "section_filters": ["Agriculture","Programs and Services"],
  "excluded_document_types": ["faq","news_release"],
  "allowed_domains": ["gov.bc.ca","www2.gov.bc.ca"]
}
```

- **`section_filters`** restricts discovery to links under a matching heading —
  essential on pages (e.g. NS `/programs/`) that list many departments' programs
  side by side. Empty = whole page.
- **`allowed_domains`** drops off-domain links (stale `agr.gc.ca` / `canada.ca`
  links on a BC index page). Empty = no restriction. **Must be enforced in
  `finder.py`** — it was dead config for a while; confirm `domain_allowed` is
  actually called.
- **`excluded_document_types`** — a province declares which doc types are out of
  scope for the manifest entirely.

---

## 13. Add-a-province runbook (the path to all ten)

Adding a province should be config + verification, not code:

1. Create `config/provinces/<name>.json` (copy an existing one). Set
   `province_code`, `authority`, `entry_points` (the ministry's programs page).
2. Seed `discovery_keywords` from the pilot set; add province-specific terms.
3. Run discovery for just that province; inspect the manifest with
   `analyze_manifest.py` (reports dead %, junk-URL %, off-domain, doc-type mix).
4. Fix the config against what the report shows: set `section_filters` if the
   programs page mixes departments; set `allowed_domains` if off-domain links
   leak; add `document_type_keywords` for that province's URL conventions.
5. Run extraction; run triage. Read the `needs_fallback` list — if it's large,
   the problem is usually the config (keywords/filters) or a page shape the
   splitter doesn't recognize, not the extractor.
6. Spot-check a handful of records against the live pages before accepting.

QC (Quebec) will be the hardest: French-language pages. The keyword lists and
section filters need French terms; the structure-aware parsing should otherwise
transfer.

---

## 14. Gotchas & hard-won lessons

- **VERSION DRIFT is the recurring failure mode.** Patches were repeatedly
  delivered but not deployed, so the running code lagged the fixes (old
  `section_extractor.py` without the description fix; missing `quality_flags`;
  missing numbered-heading logic). **After any change, verify the running file
  is the patched one.** Quick greps:
  `grep -c "quality_flags" extraction/field_extractor.py` (≥1),
  `grep -c "NUMBERED_HEADING\|_numbered_heading" extraction/section_extractor.py` (≥1),
  `grep -c "allowed_domains" discovery/finder.py` (≥2),
  `grep -c "resource" common/models.py` (≥1, in ALLOWED_DOCUMENT_TYPES).
- **NS malformed PDF URLs = a `urljoin` trailing-slash bug, NOT dead links.**
  Program pages served without a trailing slash (`.../limestone-trucking-assistance`)
  caused `urljoin(base, "docs/x.pdf")` to drop the program-slug segment →
  `.../programs/docs/x.pdf` (404). Real file is
  `.../limestone-trucking-assistance/docs/x.pdf`. Fixed with `_resolve_href()` in
  `finder.py` which adds a trailing slash to directory-style bases before
  joining. Fixing the URL also fixed the "PDF misidentified as HTML" symptom (the
  404 returned an HTML error page). The discovery validator flags this pattern
  (`kept_flagged_truncated_pdf_url`) as a regression canary — if it reappears,
  URL resolution regressed.
- **PDF section parsing is priority-ordered:** numbered headings (`1.`, `4.2.1.`)
  > known-heading whitelist > fuzzy shape heuristic. The fuzzy heuristic is
  disabled on documents that have numbered headings (it only produces false
  positives there). ON PDFs are numbered; NS PDFs use clean Title-Case headings.
- **PDF title extraction** skips logo/running-header boilerplate ("Sustainable
  Canadian Agricultural Partnership") and collapses NS's repeated cover title.
- **`financial_assistance` bare-numbers** ("$50,000; 35%") means the regex
  fallback fired because no section heading matched — it's flagged, not trusted.
- **`eligible_expenses` vs `ineligible_expenses`** — matching must *exclude*
  "ineligible" or the negative section shadows the positive one (substring trap).
- **BC descriptions** need breadcrumb/sidebar-list/title-echo skipping
  (`extract_html_intro` in `section_extractor.py`), or they come back as title
  fragments. BC pages put nav between the H1 and the real intro.
- **`record_gate.py`** (a quarantine layer) exists in history but was never
  deployed; it overlaps functionally with triage. Left OUT of the merged tree by
  decision. Don't resurrect it without reconciling against triage first.
- **`window.print()`, file downloads, and device APIs do not matter here** — this
  is a backend data pipeline, not a web app. Ignore any UI-framework instinct.

---

## 15. How to run

```bash
# Full pipeline (merged project)
python run.py                              # all configured provinces
python run.py --provinces BC               # one province
python run.py --incremental                # skip unchanged programs
python run.py --no-triage                  # stop after extraction

# Stages standalone (each still has its own main())
python -m discovery.main  --config-dir config/provinces --out output/manifest.json
python -m extraction.main --manifest output/manifest.json --out-json output/programs.json
python triage/triage.py output/programs.json

# Health check on a manifest
python analyze_manifest.py output/manifest.json
```

Each phase exposes a `run(...)` function (explicit params, returns a summary
dict) plus a thin `main()` CLI wrapper. `run.py` imports and calls the `run()`
functions.

---

## 16. Operating envelope for an autonomous agent

If an agent is run against this project autonomously:

- **Confine it to its own working copy** of the project directory.
- It may add files and code, and modify configs — but **not delete** configs.
- **Config changes must be validated before they're kept:** the config must
  still parse and still produce ≥1 candidate on a test discovery run. Prefer
  editing a *copy* of a config and promoting it only after its check passes — a
  badly narrowed keyword list that silently finds nothing is as destructive as a
  deletion.
- **Never overwrite the last-known-good `programs.json`** in place; write a new
  one and let a check decide if it's an improvement (compare triage counts
  against the prior baseline).
- The agent's progress loop: make a change → run the pipeline on a fixed test
  set → compute metrics (triage counts, mean confidence, flag counts) → compare
  to baseline → keep or revert. That loop is what makes it *agentic* rather than
  a blind to-do executor.

---

## 17. Current status (as of 2026-10)

- Working end-to-end: ON, NS, BC.
- Discovery + extraction merged under one parent with a `common/` package and a
  `run.py` orchestrator (`run()`/`main()` split done on both phases).
- Incremental re-runs, quality flags, confidence scoring, triage: built.
- Latest BC run: 23 programs, ~43% high-confidence, mean confidence 0.64,
  100% have name/province/description.
- Next priorities, in order: (1) deploy any un-deployed extraction fixes and
  re-measure; (2) push remaining BC `needs_fallback` down via config +
  section-parsing; (3) add provinces 4–10 via the §13 runbook; (4) build the
  gated local-LLM fallback (§9) once the fallback workload is small.