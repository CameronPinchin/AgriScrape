# AGENTS.md — AgriScrape

> Context file for any LLM-based assistant (or human) picking up this project.
> Read this top to bottom before changing code. It explains not just *what*
> the system does but *why* it is built the way it is — the rationale is what
> keeps you from re-introducing bugs that were already fixed.
>
> Last updated: 2026-12-09.

---

## 1. What this project is

AgriScrape discovers and extracts **Canadian provincial agricultural funding
program data** from provincial government websites, and turns it into clean,
structured records for the IPRESMA team (Strategic Policy Branch, AAFC). The
records end up in a **SharePoint Excel table** ("Programs"), classified by the
team's methodology.

Governments publish these programs with no shared format: data lives in HTML
pages and/or PDF guidelines, every province's site is different, and Quebec's
is in French.

**Scope:** all ten provinces. **Explicitly excluded:** the three territories
(YT, NT, NU). Do not add them.

| Province | Code | Config | State (2026-12) |
|---|---|---|---|
| Nova Scotia | NS | `nova_scotia.json` | 21/21 clean |
| Ontario | ON | `ontario.json` | 21 clean, 7 fallback (5 are adaptcouncil card-only) |
| Quebec | QC | `quebec.json` | 21 clean, 3 fallback |
| Newfoundland & Labrador | NL | `newfoundland.json` | 14 clean, 0 fallback |
| Saskatchewan | SK | `saskatchewan.json` | 11 clean, 0 fallback; streams not yet split |
| Alberta | AB | `alberta.json` | 9/9 clean |
| British Columbia | BC | `british_columbia.json` | 6 clean, 2 fallback, 9 non-grant |
| New Brunswick | NB | `newbrunswick.json` | 12 clean, 4 fallback |
| Prince Edward Island | PE | `pei.json` (draft) | not yet run |
| Manitoba | MB | `manitoba.json` (draft) | not yet run |

Counts are triage routes (§10) from the latest per-province runs.

---

## 2. Hard constraints

1. **The core pipeline is LLM-free.** Discovery, extraction and triage are pure
   Python (`requests`, `BeautifulSoup`, `pdfplumber`, `re`). No API budget; a
   full run costs nothing and is reproducible. An LLM is used only in the
   *classification* step (currently Copilot, by hand) and possibly later as a
   gated fallback (§11) — never in the default extraction path.
2. **Deterministic and reproducible.** Same input → same output, every run.
3. **Config-driven, not province-specific code.** Adding a province means adding
   a JSON config. When a province needs new handling, write it as a general
   rule keyed on page *shape* (e.g. "a page whose content is loaded from a
   fragment URL"), not on the province, and test it against every province
   (§14.1).
4. **Fail loud and local.** A broken page produces a flagged / low-confidence
   record or a logged skip — never a silent wrong value, never a crash that
   stops the run.
5. **Name and Description end up in English.** French is translated at the
   classification/merge step, not during extraction (§12).

---

## 3. Architecture

```
 DISCOVERY        EXTRACTION         TRIAGE           EXPORT              CLASSIFICATION        INTEGRATION
 discovery/  ──▶  extraction/  ──▶   triage/   ──▶    export_province.py ──▶ Copilot + merge.py ──▶ SharePoint
 manifest.json    programs.json       routes per       output/<PROV>/        classified XLSX       (planned, §13)
                  programs.xlsx       record           programs_<PROV>.xlsx
                  run_log.json                         programs_<PROV>.csv
```

- **Stages communicate only through files** (`manifest.json`, `programs.json`,
  the per-province XLSX/CSV). Each stage is tested independently.
- `run.py` runs discovery → extraction → triage. Export, classification and
  merge are run by hand per province (§16).
- Classification is a separate stage with a different dependency profile (an
  LLM). It never moves into extraction.

---

## 4. Repository layout

```
AgriScrape/
├── run.py                     # discovery → extraction → triage; archives output/ to output/prev/
├── export_province.py         # per-province deliverable: triage + XLSX/CSV of chosen routes
├── config/provinces/          # one JSON per province (§15). Configs not being run live in tmp/
├── common/                    # shared by discovery AND extraction — one canonical copy
│   ├── models.py              #   ProgramSource, ALLOWED_DOCUMENT_TYPES, canonicalize_url, hashes
│   ├── idgen.py               #   canonicalize_url, generate_program_id
│   ├── crawler.py             #   fetch() + RawDocument (discovery)
│   └── discovery_filters.py   #   domain_allowed, looks_like_dead_page
├── discovery/
│   ├── main.py                #   discover_province; fetches each candidate's related_urls
│   ├── finder.py              #   link scoring, section scoping, PDF grouping (§7.1)
│   ├── document_classifier.py #   document ROLE (guidelines / resource / form / ...)
│   ├── validator.py           #   dead/junk document pruning
│   ├── config_loader.py, exporter.py, logging_config.py
├── extraction/
│   ├── main.py                #   process_program and the page-shape handlers (§6)
│   ├── fetcher.py             #   fetch_document: strips script/style/nav/header/footer/noscript
│   ├── pdf_parser.py          #   extract_pdf_text: column-aware pdfplumber reading (§8.1)
│   ├── section_extractor.py   #   HTML + PDF section splitting, intro/title extraction (§8)
│   ├── field_extractor.py     #   fields, fallbacks, name cleaning, merge, quality_flags (§9)
│   ├── shared_guide.py        #   one PDF guide covering several programs (§6.6)
│   ├── subprogram_splitter.py #   schedule/index/sub-page/partner-link detection (§6)
│   ├── validator.py           #   validate_record: confidence + issues
│   ├── output_writer.py       #   programs.json / CSV / SharePoint-layout XLSX (§5.3)
│   ├── incremental.py         #   NOT WIRED IN — see §17
│   └── manifest_reader.py
├── triage/triage.py           # routes: CLEAN / NEEDS_FALLBACK / NON_GRANT_SKIP / NOT_A_PROGRAM
├── classification/
│   ├── merge.py               #   puts Copilot's classifications (and translations) into the XLSX
│   └── copilot/               #   saved Copilot replies
└── output/                    # manifest.json, programs.json/.csv/.xlsx, run_log.json, <PROV>/, prev/
```

> **The `common/` package is load-bearing.** Discovery and extraction MUST
> compute identical `program_id`/`document_id`/`content_hash`, or change
> detection silently breaks. Keep exactly one copy of the ID/hash logic.

---

## 5. Data contracts

### 5.1 `manifest.json` (discovery → extraction)

Program-centric: one entry per logical program, holding every document for it.

```jsonc
{
  "program_id": "bc-d2e3b88bb8",          // province + sha1(canonical_url)[:10]
  "province": "BC",
  "program_name_hint": "Agri-Ecosystem Stewardship Initiative",  // the link text
  "canonical_url": "https://.../agri-ecosystem-stewardship-initiative",
  "documents": [
    {
      "document_id": "bc-d2e3b88bb8-doc-d2e3b88b",
      "url": "...", "canonical_url": "...",
      "document_type": "guidelines",       // ALLOWED_DOCUMENT_TYPES
      "content_type": "html",              // html | pdf | unknown
      "http_status": 200,
      "content_hash": "<sha256 or null>"
    }
  ]
}
```

`document_type` values: `landing_page`, `program_page`, `guidelines`,
`application_form`, `resource`, `faq`, `news_release`, `unknown`.

### 5.2 `programs.json` (extraction output)

```jsonc
{
  "province": "NB",
  "program_id": "nb-9706c11b57",
  "source_url": "https://.../aafp-program-guidelines.pdf",
  "program_name": "Advancing Agri-Food Processing Program",
  "description": "...",
  "year": "Ongoing",                   // single year, range, or "Ongoing"
  "eligibility_requirements": "...",
  "financial_assistance": "...",       // free text, by decision (not structured)
  "eligible_expenses": "...",
  "extraction_confidence": 1.0,        // filled core fields / 5, halved when flagged
  "quality_flags": [],                 // content problems (§9.4); [] = no problem found
  "parent_program_id": "..."           // only on records split from another (§6)
}
```

### 5.3 The SharePoint XLSX layout (`output_writer.py`)

Exactly 20 columns, the team's table:

`NEW, Status, GEID, Location, Release Type, Name, Program Start Date, Program
End Date, GE Category, GE Type, Framework, GE Sector, OECD Type, OECD
Classification, WTO, WTO Classification, Direct Payment, Source Link,
Description, Comments`

- Extraction fills Location (full province name), Name, Source Link,
  Description, and dates where found. Most other columns are **left empty on
  purpose** — they are filled by classification (§12) or by the team.
- `XLSX_INCLUDE_HEADER`: `False` writes data rows only (paste into the table);
  `True` writes a header row and a named Excel table (`XLSX_TABLE_NAME`, must be
  a valid Excel name — no spaces), which a Power Automate flow needs.
- Rows triage would send for review get an amber fill and an
  "AgriScrape: needs review - …" note in Comments.
- `_save_with_fallback` writes to a temp file and swaps it in; if the target is
  open in Excel (locked), it writes a timestamped copy instead of failing.
- JSON is written before CSV/XLSX, so an XLSX error never loses the run.

### 5.4 Deterministic IDs

- `program_id = "{province_lower}-{sha1(canonical_url)[:10]}"`
- `document_id = "{program_id}-doc-{sha1(canonical_url)[:8]}"`
- Canonicalization strips fragments, trailing slashes, tracking params and
  Ontario's `redirect_id`/`redirect_year`.

---

## 6. Page shapes (extraction `main.py` + `subprogram_splitter.py`)

Most programs are "one page (+ up to 2 PDFs) → one record". These shapes are
handled specially. All expansion is strictly **one hop**: a child is never
itself expanded.

### 6.1 Schedule / umbrella pages → one record per schedule
A program page linking to "Schedule 1..N" child pages (Ontario's Biosecurity
Enhancement Initiative → 7 schedules). The umbrella is not emitted; children
carry `parent_program_id`. Run log: `umbrella_split`.

### 6.2 Index / listing pages → one record per listed program
A page listing programs with status markers + "Learn More" links
(adaptcouncil.org). Run log: `index_split`.
**Listing-card fallback:** if the child pages all return the same text (the
site serves the listing again at each child URL), each child is rebuilt from
its own card on the listing (`_card_blurb` → `fields_from_listing_card`). Those
records carry the flag "description: from its listing card only … verify
details" and log `from_listing_card: true`. Triage never routes them non-grant
just because the card names no amount.

### 6.3 Overview pages with detail sub-pages → one merged record
An overview page whose eligibility/funding/expenses are on sub-pages
(Saskatchewan, NL). Only when the program has no PDF; at most
`MAX_SUBPAGES_PER_PROGRAM` (6) sub-pages are merged. Run log:
`subpages_found/merged`.

### 6.4 Pointer pages → follow the partner's page
A province page that only says a partner delivers the program and links out
("administered by the Food Centre … visit the Food Centre Product Development
Program web page"). When the result is thin (≥2 detail fields empty) and a
paragraph matching `PARTNER_POINTER_RE` holds a link, that page is fetched
(one hop, any domain) and merged; the pointer sentence gives way to the
partner's description. A link to a site's **home page** is never followed
(its stray figures become bare-number funding). Run log: `partner_page`.

### 6.5 Script-loaded content → fetch the fragment
NB "services_renderer" pages ship an empty `<div id="dynamic_include_filter_div_N">`
and load their content with `jQuery.get(".../serviceinfo.N.Name.ttl.html")`.
`fetcher.py` strips `<script>`, so the URL is usually gone; `main.py`'s
`fetch_document` wrapper rebuilds it from the page URL
(`_services_fragment_url`) and splices the fragment in. If the fragment cannot
be loaded, the description falls back to `<meta name="description">`.

### 6.6 One guide covering several programs (`shared_guide.py`)
NL's Sustainable CAP guide has a section per program, marked by a running
header. For a PDF with ≥2 such sections, the program's section is found by its
name hint; eligibility comes from the overview table row, funding from the
shared "funding levels" section, the description from the objective sentence
naming the program. Returns `None` for ordinary guides.

### 6.7 Streams / sub-programs — NOT YET HANDLED
The team wants **one row per stream** (Saskatchewan programs with several
streams, PEI's numbered sub-programs such as 4.1.3–4.1.5, Manitoba's SAM
streams with their own guides). Not implemented yet; see §17.

---

## 7. Document selection — the biggest quality lever

**The #1 source of bad records is the wrong document, not bad parsing.**

### 7.1 Discovery (`finder.py`)
- PDF links on a program page are **grouped by section heading**: a group with a
  guide becomes one candidate named by its heading; without a guide, each form
  becomes its own candidate, with `related_urls` pointing at the nearest guide
  above it. Reports, translations, payment lists and contact lists are dropped.
- `discovery/main.py` fetches each candidate's `related_urls` too.

### 7.2 Classification of documents (`document_classifier.py`)
A `resource` type (sample, checklist, template, translated, worksheet, …) is
checked **before** the "PDF → guidelines" fallback, so templates and sample
logs never outrank the program page.

### 7.3 Ordering and cap (extraction `main.py`)
`DOC_TYPE_PRIORITY`: guidelines 0, landing/program page 1, unknown 2,
resource 3, application_form 4, faq 5, news_release 6. Keep the top
`MAX_DOCUMENTS_PER_PROGRAM` (3) — **but the program's own page is always
kept** (`_is_program_page`).

### 7.4 Merging fields across documents (`merge_field_results`)
- **Name and description come from the HTML page first** (`PAGE_PREFERRED_FIELDS`),
  when it has a usable value; detail fields take the highest-priority document
  that has them.
- The discovery link text (name hint) beats a PDF title that looks like a
  document title ("Program Guide", an issuing unit).
- A **bare-amounts** funding value ("$150.00") from a higher-priority document
  loses to a real funding sentence from any other document.

---

## 8. Reading pages (`section_extractor.py`, `pdf_parser.py`)

### 8.1 PDF text — column-aware (`pdf_parser.py`)
pdfplumber's `extract_text()` reads straight across the page and interleaves
two-column layouts (NB guidelines, some AB terms). Each page is cut into
horizontal bands; a band is read column by column **only** if it is clearly two
columns of running text:
- a clear gutter near the page centre (`GUTTER_SEARCH_FROM/TO` 0.42–0.58)
  with ≥5 points of white space each side (`GUTTER_HALF_WIDTH`) — a word space
  sitting on the centre line must not count (NL PAAP p.11);
- ≥4 lines on each side, a right side of real text lines
  (`RIGHT_MIN_LINE_SHARE`), and either long left lines or mostly unaligned
  baselines — tables have aligned rows and short cells and stay row-by-row.
Everything else is read exactly as before. `COLUMN_AWARE = False` turns it off.
**Known gap:** a heading right under a two-column block can be read before the
right column (NB BMP expenses).

### 8.2 PDF sections
- Heading priority: numbered (`1.`, `4.2.1.`) > `KNOWN_HEADINGS` > shape
  heuristic. Shape headings allow lower-case joining words ("Eligibility and
  Program Objectives").
- A numbered line is **not** a heading when it is a numbered sentence: ≥3
  lower-case content words ("2. To access funding under the …"), or the next line
  continues in lower case (unless the next line starts a sub-list like "a)").
- Page furniture is stripped: page numbers, running headers, TOC lines
  (including spaced "1 0"), "Page X of Y", "P a g e N", version stamps,
  `(cid:N)` glyphs (bullets become "•").
- `match_section_with_children` absorbs shape sub-headings under a matched
  section, stopping at `MAJOR_HEADING_HINTS` (eligibility, funding, application,
  administrative guidelines, …). A section whose body is only a lead-in ending
  in ":" always takes the next block, even when that block's label repeats a
  keyword (a table header "Expense Category Types of Eligible Expense").
- **Guide preamble:** when a guide has a long opening before its first heading
  (NL RALP), the objective sentence, an eligibility lead-in list and funding
  sentences are read from that opening.
- Matching is accent-insensitive (`fold()`); French headings and keywords are
  included throughout.

### 8.3 HTML intro (description)
`extract_html_intro` starts at the `<h1>` and keeps up to 3 real paragraphs. It
skips: breadcrumbs, title echoes (only *short* echoes — a sentence naming the
program is a real intro), site notices (cookies, translation disclaimers such as
saskatchewan.ca's "Software-based translations…"), page metadata, contact-only
paragraphs, site-usage instructions ("Download and review…", "For the best
experience…"), and detail lead-ins ("To be eligible, you must be…").
- **Intake notices** ("Le dépôt des projets se fait en continu…", "closed to
  applications on …") are kept but moved **after** the paragraphs that say what
  the program is, and don't use up the paragraph allowance.
- A lead-in ending in ":" keeps the list after it ("FRWIP is designed to: …").
- Footnote links, file-size labels "(PDF 216 Ko)" and language toggles are
  removed; `<footer>` elements are dropped before extraction.

---

## 9. Fields (`field_extractor.py`)

### 9.1 Funding fallback
When no funding section matches, `_financial_fallback` takes sentences with an
amount plus a `FUNDING_CUE` — including price wording for in-kind programs
("sold … for $2.00 per tray", "Cost to farmers: $25/tonne", rental rates). It
skips billion-scale framework amounts and sentences ending in ":". Bare numbers
are used only when no sentence qualifies, and are flagged.

### 9.2 Names (`clean_program_name`, `name_for_generic_page`)
Strips site-title suffixes, version prefixes, document-type prefixes/suffixes
("Request for Proposal (RFP) Guidance …", "… Program Guide Newfoundland and
Labrador", "… Program Description/Objectives …"), collapses "Program Program",
and title-cases all-capitals cover titles. A generic page title ("Overview")
is replaced by the program the opening text names, else the URL slug.
`strip_shared_title_suffix` removes a suffix shared by ≥3 names in a province.

### 9.3 Repeated text
Web pages: `_dedupe_fields` drops repeated lines and flattened "expand all"
copies, across fields. PDFs: `_drop_repeated_lines` drops repeats **within**
a field only (the same applicant list under Element 1, 2 and 3).

### 9.4 `quality_flags`
Content-wrong markers: bare-number funding, form boilerplate (≥2 markers),
header-only or lead-in-only fields, text ending mid-sentence (English and
French), cover/boilerplate text in the name. Triage adds cross-record flags
(§10). Any flag halves confidence.

---

## 10. Triage (`triage/triage.py`)

Each record gets exactly one route:

| Route | Meaning |
|---|---|
| **CLEAN** | confidence ≥ 0.8, no flags, the 3 core fields (eligibility, funding, expenses) present |
| **NEEDS_FALLBACK** | content-wrong flag, or ≥2 core fields empty → review / LLM candidate |
| **NON_GRANT_SKIP** | non-grant by name (insurance, AgriStability, AgriInvest, BRM, awards, registries, Premises ID, wildlife compensation, French equivalents), by URL (`insurance`, `income-protection`), a page saying it gives no direct funding, or **no funding mentioned anywhere** (flagged "verify") |
| **NOT_A_PROGRAM** | framework pages (Sustainable CAP itself, "policy frameworks"), department home pages, other agencies' incentive lists, and short topic pages with no program word |

- **Cross-record check** (`flag_shared_content`): the same description or name
  on several programs **within one province** means a site banner was captured.
  Never compare across provinces — RALP legitimately exists in several.
- "No funding mentioned" ignores funding described in words ("provides
  cost-share funding support") and listing-card records.
- Non-grant detection anchors on the **name**, not the description (descriptions
  mention insurance in passing).
- Open decision: **loans** (NB Livestock Incentive Loan, Agriculture Loan and
  Loan Guarantees) — the team decides whether they belong in the table.

---

## 11. LLM fallback (planned, not built)

Gated, never the default path. Rules for whoever builds it:
- Runs only on NEEDS_FALLBACK records; feed it the **raw** best document, not
  the extractor's output.
- Its output must re-pass `validate_record` + `quality_flags` — a small model
  can fail silently and confidently (a local Qwen 0.8B test returned
  `financial: null` where the page said `$30,000`).
- Constrain output to the schema; cache results by document `content_hash`.

Shrink its workload upstream first: every record fixed in extraction is one the
LLM never sees.

---

## 12. Classification (Copilot, by hand) and translation

1. `python3 export_province.py <PROV>` → `output/<PROV>/programs_<PROV>.xlsx`
   (SharePoint layout) and `.csv` (extraction fields).
2. Give Copilot the classification prompt + the CSV. It replies with **one code
   block of quoted CSV, Source Link first**, plus optional `English Name` and
   `English Description` columns for French records.
3. `python3 -m classification.merge output/<PROV>/programs_<PROV>.xlsx reply.csv`
   matches rows **by Source Link**, fills the classification columns, writes the
   English name/description, and (with `KEEP_ORIGINAL_NAME_NOTE`) keeps
   "Original (FR): …" in Comments. It reports name mismatches, duplicates and odd
   GE categories, and diagnoses flattened replies (tabs turned to spaces).

> The prompt file (`classification_prompt.md`) is referenced by `merge.py` but is
> not in the repository yet — add it.

---

## 13. Integration (next phase, not started)

- **Duplicate check against SharePoint:** `crosscheck.py` (delivered, not yet in
  the repo) compares a province file to a download of the Programs table:
  same link → duplicate; same province + same name → duplicate; close name /
  same acronym / same name with a different link → "possible duplicate" for a
  person. Writes `<file>_new.xlsx` (import file, links rebuilt after row
  deletion) and `<file>_crosscheck.xlsx` (report). Run it after `merge.py` so
  Quebec names are English.
- **Automation (planned):** Windows Task Scheduler → run → OneDrive-synced
  SharePoint folder → Power Automate adds rows (needs `XLSX_INCLUDE_HEADER = True`).

---

## 14. Working on this code

### 14.1 Every rule change is tested against every province
Most fixes here are general rules triggered by one province's page. Several
first drafts broke another province (a joining-word heading rule turned
PAAP's "Stacking of Government Funding" into the funding section; a column
rule split a single-column PAAP page; a name rule broke NL RALP's name). Before
accepting a change:
- run all locally available guide PDFs through `extract_fields_from_document`
  with the old and new code and diff the fields;
- run old vs new `triage.classify_record` over every saved `programs.json`;
- re-run at least one already-clean province (NS is the baseline) and compare
  its `programs.json` field by field.

### 14.2 Version drift
Patches were repeatedly delivered but not deployed. After any change, verify
the running file is the patched one (`grep` for a name the change added).

### 14.3 Other lessons
- **Section filters can drop programs:** a program's heading may sit in the page
  header that is stripped before filtering. Start new provinces with
  `"section_filters": []` and add one only if a run picks up too much noise
  (Quebec needs one; Alberta and NL broke with one).
- **NS malformed PDF URLs were a `urljoin` trailing-slash bug,** not dead links
  (`_resolve_href` in `finder.py`).
- **`eligible` vs `ineligible`** — matching must exclude "ineligible" or the
  negative section shadows the positive one.
- **openpyxl `delete_rows` moves values but not hyperlinks** — rebuild links
  after deleting rows (done in `crosscheck.py`).
- A wide entry page (Manitoba's general funding page) can yield hundreds of
  candidates; point entry points at the program section instead.

---

## 15. Per-province config

`config/provinces/<name>.json`:

```jsonc
{
  "province_name": "New Brunswick",
  "province_code": "NB",                // must match PROVINCE_NAMES in output_writer.py
  "authority": "...",
  "entry_points": ["https://.../agriculture_programs.html"],
  "discovery_keywords": ["program", "funding", "grant", ...],
  "document_type_keywords": {
    "guidelines": ["guideline", "program-guide", "lignes-directrices", ...],
    "application_form": ["application", "formulaire-de-demande", ...],
    "faq": ["faq"], "news_release": ["news", "news-release"]
  },
  "section_filters": [],                // see §14.3 before adding any
  "excluded_document_types": ["faq", "news_release"],
  "allowed_domains": ["www2.gnb.ca", "www.gnb.ca", "gnb.ca"]   // hostnames only, no paths
}
```

### Add-a-province runbook
1. Copy a config; set code, authority, entry points (the program list page, not
   a general ministry page). Add French document keywords for bilingual sites.
2. Run discovery for that province; expect roughly the province's program
   count. Hundreds of candidates = the entry page is too broad.
3. Run extraction + triage. Read NEEDS_FALLBACK and the empty-field records —
   the cause is usually a page shape (§6) or a document-selection problem (§7),
   not parsing.
4. Spot-check clean records against the live pages before exporting.

---

## 16. How to run

```bash
python3 run.py                          # all configs in config/provinces/
python3 run.py --provinces NB           # one province
python3 run.py --no-triage              # stop after extraction

python3 export_province.py NB                                   # clean only
python3 export_province.py ON --include clean non_grant_skip    # add routes
python3 -m classification.merge output/NB/programs_NB.xlsx reply.csv
python3 triage/triage.py output/programs.json                   # triage report only
```

---

## 17. Current status and next steps (2026-12-09)

Extraction is being finished before integration. In order:

1. **Run PEI and Manitoba** (draft configs exist; Manitoba should use only the
   Sustainable CAP index as entry point).
2. **One row per stream** (§6.7) — Saskatchewan, PEI, Manitoba.
3. **Remaining gaps:** ON adaptcouncil (card-only), QC Services-conseils (funding
   cut at a page break), BC KTT expenses / New Entrant, NB BMP reading order,
   NB Environmental Farm name/funding, NB Indigenous Agriculture funding.
4. **A regression fixture set:** a few saved pages/PDFs per province with
   expected fields, run before every change (§14.1).
5. **Repo hygiene:** add `crosscheck.py` and the classification prompt;
   decide on `extraction/incremental.py` — it exists but `run.py` does not call
   it (there is no `--incremental` flag), so every run is a full run.
