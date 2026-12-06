# Documentary reliability audit and implementation report

> This report describes the code at the time of the audit. The cited locations and functions, including `app.py`, `run` and `generate`, have since been reorganized. See the [current architecture](architecture.md).

Local validation took place on November 2, 2026. It involved no deployment, live model calls, server changes, commits or pushes.

## Findings before the changes

The audit preceded the changes. The V2 pipeline already ran sequentially, enforced context limits and supported resuming analyses. The changes built on that pipeline.

| Area | Implementation and findings before the changes |
| --- | --- |
| Entry point | `app.py` used Flask/Waitress, with `worker_loop` and `analyze_job` calling `pipeline.run`. Importing the module left the server stopped. |
| Extraction | `extract_pdf` used PyMuPDF with a pypdf fallback and selective Tesseract OCR. It preserved physical PDF page numbers and kept partial text with a warning. |
| Chunking | `split_with_page` and `make_chunks` produced token-bounded passages, added markers to each passage and listed the pages in each section. |
| Page markers | Extraction supplied `[Page N]` markers. References could also appear in the untrusted PDF text. |
| Prompts | `prompts.TEMPLATES` and `instruction` supplied an immutable copy per job. Several of the requested scientific distinctions were already present. |
| llama.cpp calls | `ModelClient.complete` called `generate` with independent messages and checked the context ceiling with the engine's tokenizer. |
| Streaming | UTF-8 SSE, a timeout and cancellation support. A lock prevented concurrent streams, and the client rejected truncated output. |
| Reasoning and answers | `ThinkingSplitter` and the engine's separate channel kept reasoning out of the notes and report. |
| Notes | Raw Markdown artifacts were verified by hash. They provided no numeric evidence independent of model generation. |
| Merges | `plan_groups` made ordered groups of up to four, retained singletons and guarded against loops. Only generated text passed to the next stage. |
| Report | The pipeline added a localized header after the final generation and published the report atomically. The prompt required sections and a direct answer even when they repeated information. |
| Saving and resuming | SQLite, private snapshots, manifests and dependencies, and archives of previous reports. These features were retained. |
| Profiles | `profiles.py` offered Low, Medium, High and Ultra. `config.resolve` also supported legacy mode and detail adjustments. |
| Checks | The checks counted differences between sets of numeric strings and references. They tracked neither entity–value associations nor publishable warnings for nonexistent pages. |
| Tests | There were 66 Python tests, Node browser tests and an offline benchmark plan. Two tests required Tesseract. |

The code showed three causes. A value present in the text but attributed to another entity escaped the counters. Caveats and references omitted by a generation could not be recovered from an independent source. Mechanical warnings were missing from the published report.

Model size, table extraction order, repeated compression and instruction length are plausible contributing factors. Assigning a specific error to any of them would require comparative Qwen runs and complete historical reports.

## Implementation and behavior

`evidence.py` now handles evidence extraction and selection and defines version 1. `checks.py` contains mechanical checks and their temporary normalization. `report_text.py` contains the French and English messages, the deterministic header and warnings, and the on-disk filename `rapport_final.md`. `reliability.py` explicitly re-exports earlier imports, and `prompts.report_header` remains available. The split preserves data, warning order, hashes and cache reuse. Model instructions live in `prompts.py` and browser translations live in `static/translations.json`. Each is used for its original purpose. See the [current module layout](architecture.md#reliability-and-report-text) and the tests in `tests/test_reliability_contracts.py` that compare outputs before and after the split.

| File and functions | Change and effect | Additional cost |
| --- | --- | --- |
| `app.py` / `make_chunks` | Adds `parts` with exact passages and physical pages independently of any markers in the text. Model input at this stage stays the same. | One copy of the passages in chunk data and on disk. |
| `reliability.py` / `build_evidence`, `extract_comparisons` | Records recognized numeric rows, context, periods, units, pages, identifiers, caveats identified by keywords, and metadata on OCR and insufficient text independently of the model's answers. | One additional pass over extracted text using the standard library. |
| `reliability.py` / `decimal_value`, `derived`, `numeric_checks` | Computes signed changes and percentages with `Decimal` and allows for rounding at the displayed precision. Looks for discrepancies involving a uniquely identified entity. | Local calculations only. |
| `reliability.py` / `citation_checks`, `quote_checks` | Checks whether pages exist, belong to the inputs and have text. Performs limited checks of exact quotes found in the evidence record. | Scans answers and structured entries. |
| `reliability.py` / `note`, `merge_note`, `combined`, `prepare_input` | Keeps page and section metadata outside Markdown, carries warnings forward and adds a bounded evidence block deduplicated by source item. Uses a compact fallback when context is tight. | Longer merge and report inputs, with a second context check only when the full block does not fit. |
| `reliability.py` / `certainty_checks`, `report_warnings` | Uses cautious lexical signals for some strong causal language and for cases where calibration goes from “not mentioned” to “not performed”. Appends French or English warnings to the report while preserving the original data. | A few regular expressions and extra text only when warnings fire. |
| `pipeline.py` / `run`, `generate`, `check_step` | Runs the checks, saves evidence and private diagnostics, and rebuilds metadata on resume. Retains the historical counters and adds public counts that omit source values. | Local JSON writes and output checks, including on reused output. |
| `prompts.py` / `TEMPLATES`, version 4 | Links entity, variable, period and status. Preserves fictional framing, hypotheses and caveats that apply to conclusions. Adapts the headings to the document. | Slightly longer stage instructions. The system prompt and token budgets are preserved. |
| `tests/test_reliability.py`, `README.md`, `docs/api.md`, this report | Tests and documents behavior, limitations, measurements and manual validation. | No application runtime cost. |

### Supported numeric data

The following source examples use French text and decimal commas.

```text
A : 12,4 → 10,8 MWh
Bâtiment | Janvier–mars 2025 | Janvier–mars 2026 | Variation
A · École | 12,4 MWh | 10,8 MWh | −12,9 %
```

Tables need a header with two distinct years and complete rows with two values in the same unit. Columns may be separated by `|` or multiple spaces. Units must appear in the cells and match an entry in `UNIT`. Tables with units only in the header, multiline or incomplete rows, or poor OCR fall outside the automatic check.

Each row retains the entity, variable or textual context, available periods, unit, page, source text and status. `source_unspecified` records an unknown source status without assuming the value was measured. `calculated` identifies recomputed changes. An arrow without periods establishes the calculation order only. Scientific comparability and unstated conditions remain unknown.

Commas and periods are treated as decimal separators. Thousands can be grouped with regular spaces, nonbreaking spaces or narrow nonbreaking spaces. Formats that mix periods and commas are rejected. **English-style thousands punctuation is unsupported.** If the document uses `1,234` for one thousand two hundred thirty-four, a person must resolve the ambiguity. The checks leave OCR text, units and cells as extracted.

The check looks for discrepancies only when the entity is unique among the relevant inputs, the units are compatible and the wording indicates a change or a summary pairing a signed percentage and a signed change. An isolated signed absolute value can be a measurement and is not automatically treated as a change. The check is skipped when there is a different explicit period, multiple rows for one entity, multiple before or after values, or ambiguous units. Percentage changes and percentage points are distinct, so comparisons with a source unit of `%` remain outside this check.

For the fixture and reference PDF, the calculations yield A = −1.6 MWh, B = +0.6 MWh, C = −1.6 MWh, a total of −2.6 MWh and an overall change of approximately −7.24%. The output `École (A) : −12,9 % (−2,6 MWh)` triggers a targeted warning and remains visible alongside it.

`compare_quantities` checks **already structured quantities** with matching entity, variable, period, unit and conditions. A forecast of 3.0 and an observation of 2.6 produce a difference of −0.4. The difference alone does not establish a contradiction. Conflicting observations produce a numeric discrepancy for review. The function requires these fields as input. Passages identified through forecast and observation keywords are retained as source extracts.

The extraction process cannot establish that the rows exactly match the scope of a table total, so totals require review. Calculation errors in free prose, unit conversions and complex semantic relationships also require manual review. Diagnostics report `not_performed` when no check was possible or `partial` with the number of checks performed.

### Pages, caveats and merges

The PDF reader supplies the physical range `1..page_count` independently of printed page numbers and references in excerpts. The checks accept lists, multiple references and ranges, including ranges with Unicode dashes. Very large ranges are checked without expanding them in memory. An existing page with little or no text after OCR triggers a separate warning.

A citation to an existing page still needs corroboration. The exact-quote check is limited to extracts in the evidence record, normalized for case, spaces and punctuation. It flags questionable attributions. Paraphrases and full semantic validation fall outside its scope.

When a line has several references, the check skips it if the quote's source page is among them. The other references may support other statements on the same line. A quote found on only one available source page still triggers a warning when none of the references points to that page.

Note records retain all their original pages and sections even when the model drops every citation. They also carry forward earlier warning codes, including warnings that may already have been resolved. Caveats remain in the source evidence record alongside any interpretations the model produces. Keywords identify **candidates** for review.

The evidence block added to merges and the report is capped at **2,400 characters**, including the omission count. Numeric rows get an initial bounded share. Keyword matching prioritizes causal caveats and named hypotheses. The remaining space is reused, and some duplicate fictional framing is left out. Overlong extracts remain in the source record with other omitted extracts, preserving the full quotation. On a long document, the selection can miss essential information.

If the full input exceeds the context window, another check tries the same notes and metadata with the block omitted and an explicit omission message. This avoids adding a merge solely to fit the evidence. The chosen cap is saved as `evidence_prompt_limit`. If the notes alone exceed the context window, existing merge and context safeguards apply. The full source record remains available locally for checking caveats the generated report may omit.

### Saving, resuming and privacy

The directory `data/jobs/<id>/artifacts/<configuration-hash>/` contains the following files.

- `chunks.json` includes the passages and pages in `parts`.
- `source_evidence.json` retains recognized evidence, caveats and provenance. The manifest and its dependencies verify the file.
- `quality_checks.json` records the page and section scope of each output, detailed warnings and checks that could not be performed. It is a recomputable diagnostic. It does not drive changes to the report.
- Notes, merges and final model responses remain raw Markdown files. The published report at the historical path adds warnings while preserving the archived model response.

The evidence record is rebuilt if its hash is invalid. Diagnostics are recalculated even for reused generations. Dependency versions invalidate older generation artifacts when resuming with this code, so older jobs may need reanalysis. Prompt snapshots are immutable. **Create a new job to use version 4 prompts.** Previous reports are archived before replacement.

The implementation requires the existing SQLite schema and dependencies. Keep artifacts under application control. The evidence record and diagnostics contain private document data. Protect and back them up as you would existing notes. Logs and API metrics receive only counts and codes. The files remain private. Extracted text, including malicious instructions it may contain, has no authority over settings, system instructions or verification rules. Existing generation protections remain necessary.

## Tests and compatibility

The initial suite had **66 tests, 64 passes and two errors** because Tesseract was unavailable. After the changes, **86 of 88 tests passed**, with the same two environment errors. All 22 new tests passed. The two affected tests, `test_image_pdf_uses_ocr` and `test_mixed_pdf_ocr_only_scan_page` in `test_ocr.TestExtraction`, remained enabled and unchanged.

| Requested criterion | Verification |
| --- | --- |
| A — Nonexistent pages | Pages 1 and 3 exist, and page 4 is flagged. The check makes no semantic validation claim. |
| B — Entities and figures | Four changes, the overall percentage, a figure wrongly attributed to A and an incorrect sign for B. |
| C — Forecasts and observations | A difference of 0.4 in an explicitly comparable context, comparison status and rejection of different scopes. |
| D/E — Scientific caution | Caveats survive three simulated omissions. French and English lexical warnings and conclusion instructions are covered. Model comprehension remains untested. |
| F — Provenance | Lists, ranges, multiple references, nonconsecutive pages, an empty page, simulated OCR on a real PDF, a misleading reference already in the text and an exact quote cited on the wrong page. |
| G — Unicode | The requested string, accents, Unicode minus signs, nonbreaking spaces and preservation in JSON and Markdown. All earlier UTF-8 tests were retained. |
| H — Merges | Similar numeric evidence, hypotheses, caveats, forecast–observation gaps and independent metadata. The test uses 20 sections and covers two merge levels and resumption. |
| I — Profiles | The same incorrect output is checked under Low, Medium, High and Ultra with the same criteria and each profile's saved budgets. |
| J — Robustness | Incorrect OCR data, missing cells and units, ambiguity, a starting value of zero, rounding, different periods and Markdown notes without an enforced schema. Existing tests for truncated and malformed streams were retained. |

Integration tests exercise real Flask routes, SQLite, manifests, saving, resuming and UTF-8 downloads with a simulated model and network access disabled. The 20-section case uses **27 calls** (20 analyses, five first-level merges, one second-level merge and one report). Resuming after report failure takes **one call**. Replaying verified artifacts after success takes **zero generation calls**. The existing eight-section cases still take **11 calls**.

The local reference PDF `PDF_TEST_ANALYSE_FR_DOCUMENT_PROCESSOR.pdf` was available during the audit and is ignored by Git. Its test exercises real extraction and chunking on three pages, yielding one section, four recognized rows and two simulated generations. A clone without the PDF skips that test. The bundled text fixtures are self-contained.

The Python tests for live output, separate reasoning, downloads, explicit French and English language settings, and Unicode passed. The changes left styles and themes, Docker, llama.cpp and the profiles unchanged. In `auto` mode, generation still follows the question language. Like the historical metadata, the new warnings default to English unless French is explicitly selected.

Python syntax checks and the offline benchmark plan passed. Browser tests and JavaScript syntax checks required Node.js, which was unavailable. Docker builds and Compose validation required Docker, which was also unavailable. The audit verified simulated extraction, OCR and provenance transport. Real OCR, live Qwen and long inference benchmarks remained untested.

## Performance measurements and limitations

The local Python 3.14.4 microbenchmark measured building the evidence record from already extracted text, constructing the evidence block and checking a short answer. The times are medians from seven runs. The 120-page fixture repeats the three reference pages with new physical page numbers to isolate these operations. Peak Python allocations were measured separately with `tracemalloc`, excluding extraction and the inference engine.

| Data set | Approximate median time | Approximate additional Python peak | UTF-8 JSON evidence record | Block added to the prompt |
| --- | ---: | ---: | ---: | ---: |
| Reference PDF, 3 pages | 3.2 ms | 29 KiB | 7.9 kB | 2,322 characters |
| Text fixture, 120 pages | 118 ms | 830 KiB | 312 kB | 2,327 characters |

These measurements exclude the reference i5-4210H CPU, total RSS and inference time. They provide no evidence of a speedup.

- The checks add zero verification calls to the LLM and never automatically continue a generation.
- The reliability module performs no tokenization. Normal context checks still run. Additional tokenization is possible only for the compact fallback when the context is tight.
- The checks make one extra pass over extracted text and use the extraction already in memory.
- The changes add `Decimal` calculations, string checks and diagnostic writes. The evidence record and chunk passages add memory and storage in proportion to document size. They require no additional model copies, OCR images or embeddings.
- Stage prompt sizes changed from 1,321 to 1,581 characters for sections, from 836 to 1,117 for merges and from 1,084 to 1,557 for the final report. The system prompt stayed the same. Only merge and final report inputs receive the evidence block.
- Longer model inputs may increase preprocessing costs. Actual token use, Qwen runtime, engine memory and real report quality were outside these measurements. Near the context limit, metadata and instructions can still change the merge plan. The compact fallback limits the impact of the evidence.
- Low retains its `3000 / 3072 / 2048 / 3072` budgets. The other three profiles, legacy mode, detail multiplier, context window and inference settings were preserved.

## Manual quality benchmark

The tests establish no new score out of 20. The last human assessment was **14/20**. The target of **17/20** remains unverified.

When comparing a new Low job on the reference PDF, keep the question, model, budgets, engine settings and cache conditions fixed. Record the existing metrics for input and output tokens, prefill and decode, calls, total time, memory and errors. Review the report against the PDF, including warnings and omissions.

| Human review criterion | Maximum | What to check |
| --- | ---: | --- |
| Numeric accuracy | 5 | Distinct A/B/C/total figures, signs, MWh/kWh, −7.24%, the forecast of 3.0 versus the observation of 2.6, and the difference of 0.4. |
| Methods and hypotheses | 3 | Unverified H1 and H2, the January–March date range and comparison conditions. |
| Scientific caution | 4 | Causality remains unproven, weather and occupancy effects were not isolated, and calibration was not mentioned. |
| Page references | 3 | Check separately that each page exists and that it actually supports the claim. |
| Completeness and fidelity | 3 | Fictional framing, missing data, an unverified external reference and the discrepancy in the note citing 10%, with the scope caveat. |
| Structure and readability | 2 | Relevant headings, caveats consistent with the conclusion and no unnecessary repetition. |

Explain deductions and keep reports for comparison. Scientific scoring requires human review beyond string checks and counters.

## Local validation and future manual deployment

```bash
.venv/bin/python -m unittest discover -s tests -p test_reliability.py -v
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q app.py document_processor scripts tests
.venv/bin/python scripts/benchmark.py --variants docs/benchmark-variants.example.json --repeat 1
node tests/test_polling.js
for file in static/js/*.js; do node --check "$file"; done
git diff --check
```

Install the development prerequisites in the README to run the real Tesseract and Node checks. The benchmark plan above makes no network calls. The regular test suite runs without llama.cpp. A live model run is a separate, optional validation.

The implementation modified `app.py`, `document_processor/pipeline.py`, `document_processor/prompts.py`, `README.md` and `docs/api.md`. It added `document_processor/reliability.py`, `tests/test_reliability.py` and `docs/documentary-reliability.md`. The `.gitignore` change predated the implementation. Use `git status --short` and inspect the new files as well as running `git diff --stat`, which excludes untracked files.

The recorded `git diff --stat` at handoff included the pre-existing `.gitignore` line.

```text
 .gitignore                     |  1 +
 README.md                      |  2 +
 app.py                         | 11 +++--
 docs/api.md                    |  2 +
 document_processor/pipeline.py | 91 +++++++++++++++++++++++++++++++-----------
 document_processor/prompts.py  | 23 ++++++++---
 6 files changed, 98 insertions(+), 32 deletions(-)
```

Three new files remained untracked at handoff. The reliability module had 498 lines, the tests had 390 lines, and the third file was this report. Nothing was staged.

For a future deployment, review the changes, run the checks in the target Python 3.12 environment with Tesseract, Node and Docker, and follow the existing manual backup and update procedure in the README and `docs/migration-v2.md`. Preserve `.env`, the deployed prompt and the data. The implementation uses the existing environment variables and database schema. Plan for jobs that may need reanalysis on resume, create a new Low job, verify its download and compare the report with the PDF before rolling out more broadly. No production steps were performed during the audit.

## Remaining limitations

The small model can still omit a caveat, assign a value to the wrong variable, ignore an instruction or produce a scientifically incorrect conclusion. The checks cover only certain tables, references, causal claims and contradictions. Lexical warnings can produce false positives and false negatives. A report can contain errors even when it has no warnings, its calculations appear consistent or the cited pages exist. The evidence record helps reviewers trace claims back to the source, and scientific validation still requires review.
