# Release 2.0.0 preparation: measured validation

The functional results and measurements below were collected on 8 November 2026 for the initial `2.0.0` preparation at `ed6616b` (`5c5320e` plus the additive health-version change). They predate durable report publication and the subsequent job-reading changes. See [current publication regression coverage](#h-01-report-completion-and-recovery) and [release gates](releasing.md#gates-before-merging-and-publishing).

## Functional and static checks

- Python **3.12.16**: **370 tests passed** under coverage, including existing-database migrations, recovery, verified artifact reuse/refusal, cancellation, live output and French/English reports. Combined statement/branch coverage is **96.29%**, above the unchanged 96% floor.
- Ruff **0.17.3**: lint and formatting passed. Mypy **2.4.1**: 36 source files passed; the five selected contract/configuration modules also passed strict mode.
- Node **22.23.4**: **73 tests in 7 suites passed**. Prettier **3.6.2** passed with the integrity-locked npm install. JavaScript syntax, Python compilation and the offline `scripts/benchmark.py` plan passed.
- `tests/smoke_container.py` passed on the Python 3.12 host: real server startup, migration of an existing unversioned SQLite row, unchanged old report bytes, French/English reader, inactive live route, retained `previous_reports`, real mixed-PDF/Tesseract OCR, SIGTERM and coherent SQLite backup/integrity. Zero analysis attempts were recorded.
- Existing regression tests cover snapshot/manifest retention, source/model/template identity changes, reusable completed work after cancellation and restart, and refusal to treat incomplete generation as completed output. No real llama.cpp generation was requested.

The sandbox blocks local sockets. Integration tests and the smoke used the same source/tools with loopback enabled outside that restriction. Node's restricted run reported only the test-file wrapper; the unrestricted run above confirmed all 73 individual cases. These environment restrictions were not treated as passing coverage of the affected checks.

## GitHub CI and Docker distinction

[GitHub Actions run 42431324774](https://github.com/Thyrz73/llama-cpp-document-processor/actions/runs/42431324774) succeeded for **5c5320e**, including Python/JS checks, Compose validation and Docker build. Its recorded run span was 00:46:56–00:48:20 UTC on 8 November 2026. This is evidence for the starting revision, not for later local commits.

Docker was unavailable in the WSL2 environment used for these results. The constrained image smoke remained outstanding at that revision. CI runs it after building the image, with no external network, 512 Mio RAM, no extra swap, 0.75 CPU, 64 PIDs, an init process and `OMP_THREAD_LIMIT=1`. Require this check on the final PR head after an authorized push.

The single CI job remains: no speedup from parallelizing setup has been demonstrated. Dockerfiles, runtime dependency pins and the existing Compose limits are preserved.

## Comparable source-baseline measurements

The **reconstructed step-00 reference** uses `f55eb017ed947b7d07e436e4c00c3c26d9f65bb6`, the immediate parent of step-01 commit `8a8b938`. Both it and the initial release preparation candidate (`ed6616b`) were measured on 8 November 2026.

Both variants ran on the same unrestricted WSL2 host with Python 3.12.16, SQLite 3.53.1, PyMuPDF 1.28.2, pypdf 6.21.4, Flask 3.1.3, Waitress 3.0.2 and Tesseract 5.5.0 (`eng+fra`, one OCR thread). Both used the same locked dependencies at release preparation to isolate source changes. Three fresh component processes and three empty-queue Waitress/worker processes per variant were measured sequentially. [Raw samples](benchmarks/release-2.0.0.json).

| Metric | Reconstructed step 00 (`f55eb01`) | Initial release preparation (`ed6616b`) |
| --- | ---: | ---: |
| SQL list/order, 100 of 1,000 jobs | 865.019 µs | 178.993 µs |
| SQL global active-job lookup | 46.898 µs | 2.700 µs |
| SQL queued-job selection, empty queue | 39.498 µs | 0.900 µs |
| SQL progress updates, 120 page callbacks | 120 | 3 |
| Preview file writes, same page callbacks | 120 | 2 |
| Preview file writes, 102 live callbacks | 102 | 6 |
| Offline tokenizer endpoint calls, 120 pages | 239 | 139 |
| Chunks at the same simulated 3,000-token budget | 10 | 10 |
| Real text extraction, 120 short pages | 53.55 ms | 53.62 ms |
| Real OCR extraction, one scan page | 288.12 ms | 291.19 ms |
| Idle server RSS | 69.61 Mio | 68.25 Mio |
| Idle server PSS | 63.63 Mio | 62.32 Mio |

SQL values are medians of three per-process medians, each over 200 warmed reads. These are SQL microbenchmarks on disposable 1,000-job histories, not HTTP latency. History rows are terminal, so active/claim queries return no active row. Per-process p95 values are retained in the JSON.

Preview counts wrap real atomic writes and real SQLite updates in temporary data. Progress spans 1.19 simulated seconds; live spans 80 simulated seconds with 0.8-second callbacks and a terminal update. They measure deterministic write counts, not real generation speed. Tokenization uses the real client/cache and chunker against a deterministic local endpoint simulator; no server vocabulary/network latency is claimed. Chunk budgets and lossless source passage content are checked.

Extraction and idle-memory figures are medians of three observations. The text fixture has 120 short pages, not a maximum-size upload. Idle RSS/PSS belongs to the actual server with an empty worker queue after health/list requests, sampled five times per process; it is not peak OCR memory. The small extraction timing differences do not establish a gain or regression. No 512-Mio/0.75-CPU capacity conclusion follows from these unrestricted measurements.

## Reproduce

Use the dependencies locked at `ed6616b` with Python 3.12, Tesseract `eng`/`fra`, and permission to bind loopback sockets. From the repository, with that environment in `.venv`:

```bash
release_reference=$(mktemp -d /tmp/processor-step00-XXXXXX)
release_candidate=$(mktemp -d /tmp/processor-ed6616b-XXXXXX)
git archive f55eb017ed947b7d07e436e4c00c3c26d9f65bb6 | tar -x -C "$release_reference"
git archive ed6616b5ad06d62e60d2ee092f4be6e3eb79f7b1 | tar -x -C "$release_candidate"
.venv/bin/python "$release_candidate/tests/benchmark_release.py" \
  --repository "$release_reference" --label f55eb01 > /tmp/processor-baseline.json
.venv/bin/python "$release_candidate/tests/benchmark_release.py" \
  --repository "$release_candidate" --label ed6616b > /tmp/processor-release.json
```

Use the **same Python executable and dependency environment** for both benchmark commands, set no real backend credentials, and avoid concurrent tests/workloads during timing. Each benchmark uses disposable data, forces a non-serving loopback backend and forbids Requests transport in component measurements. No user database/PDF is opened. The reference directory and output files can be retained for review.

## Remaining release gates and compatibility limits

The final local commits still require an authorized push and a green final-head CI run, including the newly added Docker smoke. Rehearse the complete image/state rollback on the target host before deployment; follow [releasing.md](releasing.md).

Extraction-process isolation was evaluated and deferred: exploratory `spawn` measurements added 31–46 Mio PSS at peak without an extraction speedup. Tesseract is already a subprocess, but cancellation waits for the current OCR call or its timeout (180 seconds by default); native PDF reading/rendering has no hard process deadline. Pixel/upload bounds do not bound every native allocation. Windows-native process supervision and constrained peak capacity were not validated.

No snapshot, old report, manifest or `previous_reports/` is removed. Existing identity, text-transport, artifact and pipeline compatibility checks still govern reuse. No automatic token-limit continuation is introduced; [continuation prerequisites](releasing.md#before-continuation-after-token-limits) remain a separate feature.

## H-01 report completion and recovery

Schema **9** adds staged-report recovery to the schema 8 intent records. Existing reports, archives and revision history need no backfill. Verify that pending publications are resolved on the original storage before rehearsing the restore of a complete backup with its matching image. [Report completion and recovery](architecture.md#successful-report-completion) · [Release backup and rollback](releasing.md#save-the-current-image-and-complete-state).

`tests/test_report_publication.py` covers process exits on both sides of the intent, rename and terminal commit boundaries, file and directory sync failures, SQLite commit failures, and interrupted archive cleanup. It checks last-attempt recovery without a new model call or attempt, source and report identity, malformed metadata, cancellation, version 8 compatibility and repeated startup. `tests/test_pipeline_resume.py` covers report route visibility and verified artifact reuse before the intent. These fault tests check recovery behavior on disposable storage. The historical timings above do not measure publication sync latency or target-host power-loss behavior.
