# Application API

The API uses the same origin as the web interface (port 9932 by default). Responses under `/api/` have `Cache-Control: no-store`. Errors contain `error` and, where available, `error_code`. Job IDs are 32 lowercase hexadecimal characters.

There is no authentication or per-user isolation. Browser POSTs from another origin are rejected, but this does not replace access control.

## Routes

| Method and path | Behavior |
| --- | --- |
| `GET /api/health` | Web app liveness and application version; no model or worker check |
| `GET /api/jobs` | `jobs`: latest 100; `has_active_jobs`: activity across the whole queue |
| `GET /api/jobs/<id>` | Job status, progress, phase, question, filename and public configuration |
| `POST /api/jobs` | Multipart PDF upload; returns 201 with ID, queued status and configuration |
| `GET /api/jobs/<id>/report` | Original UTF-8 Markdown attachment with a descriptive portable filename |
| `GET /api/jobs/<id>/report/view?lang=en` | Server-rendered Markdown reader, optional `lang=en` or `lang=fr`; never starts generation |
| `GET /api/jobs/<id>/live` | Latest bounded preview; never starts generation |
| `POST /api/jobs/<id>/retry` | Empty body; requeues a failed/cancelled job with its selected effective configuration |
| `POST /api/jobs/<id>/resume` | Optional output token budget increases; returns the effective configuration and transient `validation_warnings` |
| `POST /api/jobs/<id>/cancel` | Requests cancellation |
| `POST /api/jobs/<id>/delete` | Deletes one terminal analysis; returns its individual outcome |
| `POST /api/jobs/delete` | JSON `{"ids":["<id>","<id>"]}`; deletes up to 100 analyses with per-ID outcomes |
| `GET /api/jobs/<id>/metrics` | Attempts, step records and summary counts |
| `GET /api/profiles` | Profiles, environment defaults and cached backend capabilities |
| `POST /api/config/preview` | JSON options; returns preliminary configuration without creating a job |
| `GET /api/diagnostics` | Read-only backend inspection, cached for 30 seconds (5 seconds for failures/unknown context); no inference |

Missing jobs return 404. Report access returns 409 unless the job is done and 404 if the file is missing or outside its authorized directory. Empty reports download as empty Markdown and show a message in the reader. Downloads keep `text/markdown; charset=utf-8` and set attachment `filename` and UTF-8 `filename*` parameters. The internal filename remains `rapport_final.md`.

Health returns HTTP 200 with `{"status":"ok","version":"2.0.0"}`. The additive `version` field comes from `document_processor.__version__`; `status` and liveness semantics are unchanged. It does not check SQLite, the worker or llama.cpp. Clients should tolerate additional JSON fields.

The reader escapes raw HTML, rejects executable link schemes, disables images and sends a restrictive Content Security Policy. Previews over 1 MiB return an HTML page with status 413 and an original download link. The reader also provides localized HTML messages for missing, unreadable and unfinished reports. Download errors retain the JSON API format. No arbitrary file or intermediate artifact route is exposed.

Job responses additionally include `report_name` (null for old jobs until first report access), `report_available` for completed jobs, and `question_custom` (`1` for explicitly customized instructions, `0` for known default instructions, including older jobs whose saved request is a default, null when an older job's origin is unknown). `question` preserves the original submitted text, including whitespace; the model still receives the same trimmed instructions as before. Configuration snapshots and system prompts remain private.

History entries and individual job details include `latest_attempt_id` (the positive integer ID of the most recently recorded attempt) and `latest_attempt_status` (`running`, `done`, `failed`, `cancelled` or `interrupted`). Both fields are `null` for jobs without a recorded attempt. They describe the same attempt and are read in the same SQLite snapshot as the job state and selected configuration. Report availability is checked separately on disk. A queued Retry or Resume continues to show the previous attempt until the next one is recorded. The attempt status can change independently of job status and timestamps. The browser also accepts legacy history responses that omit both fields. When the pair changes, the browser invalidates that job's metrics and marks an open Resume dialog based on the previous observation as stale.

`GET /api/jobs` caches only immutable public configurations by job ID and stored fingerprint, with a process-local limit of 256 entries. Job and attempt state and `has_active_jobs` are read fresh, including activity outside the latest 100. Fingerprint changes, snapshot creation, deletion and startup/migration recovery invalidate cached observations. Private snapshots are loaded only on a cache miss; individual job details continue to verify snapshot integrity.

## Creating a job

Multipart fields are `file`, `question` (maximum 1,500 characters) and optional `options` containing a JSON object:

```json
{
  "profile": "low",
  "report_language": "fr",
  "detail_level": "standard",
  "overrides": { "analysis_tokens": 3072 }
}
```

The PDF extension, header and upload size are checked at submission. Readability, encryption and page limits are checked during processing. If the question is omitted or empty, the API uses “Analyze the entire document”; whitespace-only requests are rejected.

Options:

- `profile`: `legacy`, `low`, `medium`, `high`, `ultra`. Omitted profile uses environment budgets; the browser selects Low by default.
- `report_language`: `auto`, `fr`, `en`. Automatic follows the request.
- `detail_level`: `concise`, `standard`, `detailed`. Scales the final budget by 0.8, 1 or 1.5 before explicit overrides.
- `overrides`: `chunk_tokens`, `analysis_tokens`, `merge_tokens`, `final_tokens`, `temperature`, `top_p`, `top_k`, `min_p`, `max_calls`, `step_timeout_seconds`, `thinking_section`, `thinking_merge`, `thinking_final`.

Reasoning policies are `inherit`, `on` or `off`; on/off requires an administrator-configured adapter. Context ceilings, endpoints, credentials and concurrency cannot be set per job. Unsupported options and invalid values return 400.

Preview accepts the options object directly as JSON. Profiles, preview and creation use the same cached capabilities without probing the backend. Successful observations with a known context expire after 30 seconds; failures and unknown contexts expire after 5 seconds. Reads do not extend expiration. Diagnostics reuse unexpired observations. These TTL observations are for display and preliminary validation, never artifact compatibility. The full prompt is checked against context limits before generation.

The cache is private, in memory, and scoped to the backend URL and credentials. Failed or malformed job requests, tokenization or generation invalidate it; cancellation and configuration validation do not. Context stays unknown after an unavailable or invalid response. Diagnostics can be stale for up to the applicable TTL. No background polling or disk persistence is used.

Every analysis attempt separately verifies `/v1/models` and `/props` afresh, before binding or reusing artifacts. This observation supplies the attempt's client and refreshes the display cache without a second inspection. A changed identity refuses reuse with `identity_changed`. Reuse also requires known model, template and engine-sampling hashes in both the existing manifest and the fresh observation; unknown fields are never upgraded to make old artifacts compatible. Historical snapshots and manifests remain unchanged on refusal. A backend with limited properties can still run a new analysis, but its artifacts cannot be reused if these identity fields are unverifiable. The backend must remain stable throughout an attempt; there is no continuous identity monitoring.

## Progress, retries and cancellation

Statuses are `queued`, `running`, `done`, `failed`, `cancelled`. `progress_percent` measures workflow progress, not remaining time; done is always shown as 100. `phase_code` and `phase_args` support interface translation.

Failed jobs store a stable `error_code` and a displayable `error`, for example `encrypted_pdf`, `page_limit`, `no_usable_text`, `ocr_missing`, `deadline` or `identity_changed`. The interface translates known codes. Unexpected internal errors use `analysis_failed` with a generic message; their details are logged without private text.

`phase_code` remains `failed` for failed jobs. When the latest attempt has a completed failed generation step matching the job's error, `phase_args.failed_phase` identifies its `code` (`section`, `merge` or `final`), `attempt_id` and `error_code`. The worker only considers attempts created during its current execution; missing, incomplete or older attempt metadata produces no failed phase. Retry and resume clear this metadata. The resume dialog uses it for phase-specific budget guidance, with a generic fallback for older jobs or unknown phases.

Retry returns 200 when queued and 400 (`immutable_config`) for a nonempty body. A job must be failed or cancelled, with no attempt still recorded as `running`. An incompatible job status or unfinished attempt returns 409 (`retry_conflict`). Retry checks the attempt limit first and returns 409 (`retry_limit`) when exhausted. It retains the selected effective configuration, including budgets and prompts. Jobs predating snapshots get `legacy_recomputed` and current settings when processed.

Resume accepts an empty body or a JSON object containing absolute, nondecreasing `analysis_tokens`, `merge_tokens` and/or `final_tokens` values. Its successful response includes `status`, `configuration` and `validation_warnings`. `configuration.warnings` contains historical observations saved with the snapshot. `validation_warnings` contains the current context check's warnings, including `engine_context_unknown` when the backend context is unavailable or its cache entry has expired. These transient warnings are never stored or included in configuration fingerprints or artifact compatibility. They describe the cached observation used for this request, not live backend availability. Even without a known engine context, the saved application context remains enforced; the worker checks fully assembled prompts before generation.

For example, `POST /api/jobs/<id>/resume` with `Content-Type: application/json` and `{"merge_tokens":4096}` increases only the merge output budget. Omitted values retain the selected snapshot; `{}` or unchanged values reuse it without creating a revision. Values must be JSON integers from 64 to 65,536, at least their currently selected values; booleans, strings, fractions, null and unsupported keys are rejected. The body is limited to 8,192 bytes. Preliminary context validation requires `chunk_tokens + analysis_tokens + 768 <= context` and `max(merge_tokens, final_tokens) + 768 < context`, using the smaller of the saved application limit and a known cached engine limit. Output budgets do not enlarge that context window.

Resume returns 200 after the configuration selection and queue transition commit atomically. Invalid JSON, options or budgets return 400 (`invalid_options`, `invalid_overrides`, `invalid_budget` or `context_insufficient`). Missing jobs return 404. A job must be failed or cancelled with no attempt still recorded as `running`. Resume checks those conditions before validating saved budgets and returns 409 (`resume_conflict`) for either conflict. A missing snapshot returns 409 (`resume_config_missing`), and a valid request with an exhausted saved attempt limit returns 409 (`retry_limit`). Concurrent Retry and Resume requests compete for the same transition, so only one can queue the job.

Distinct budget changes append private immutable revisions. Each attempt pins its selected revision. Resume restarts incomplete generations from their prepared inputs, and completed compatible artifacts remain eligible. The public configuration uses the existing allowlist. [Selective reuse, provenance and call savings](resume-artifact-reuse.md).

A durable pending report can finish on the original attempt after a caught saving error or restart. If recovery is blocked by a storage error, the job may remain `running` with `phase_code=publication_recovery_required`. Restore storage and restart against the original data directory. Both report routes remain gated on committed `done` status. [Publication failure recovery](architecture.md#publication-failure-recovery).

Cancel returns 202 when accepted, 200 if already cancelled and 409 for done/failed jobs. Queued jobs and idle jobs with an unresolved publication in `publication_recovery_required` become cancelled immediately. Other running jobs keep their status with `cancel_requested=true` until cancellation takes effect. The running job sees an accepted request at its next cooperative check: each phase change, tokenizer call or streamed token, and every 0.2 seconds while it waits for the model. These checks are answered in memory; SQLite is reread at most once per second. OCR finishes or times out first; remote engine release depends on the backend.

After cancellation or a generation deadline, the next generation waits cooperatively for the previous HTTP reader to exit. Cleanup does not cause subsequent jobs to fail, and cancellation remains available while waiting. The next generation's deadline starts after this wait; request/step duration metrics still include elapsed waiting time. If response headers have not arrived, cleanup may wait for the existing network timeout.

## History deletion

The interface confirms individual and bulk removal separately. Selection covers only terminal analyses in the currently displayed list (at most 100), and is reconciled on refresh. Active analyses cannot be selected.

Individual deletion returns `{ "id": "<id>", "deleted": true, "warning_code": null }` on success. Failures return `deleted: false` and an `error_code`: `invalid_job_id` (400), `job_not_found` (404), `delete_active` (409), or `delete_database` (500). Queued/running jobs and terminal jobs whose worker attempt is still finishing are protected. Deletion and retry/worker claims are serialized using SQLite `BEGIN IMMEDIATE`.

Bulk deletion validates the entire list before making changes, deduplicates IDs and processes each analysis independently through the same helper. Invalid, empty or oversized lists return 400 (`invalid_job_ids`), with no deletions. Responses contain `results`, one outcome per unique ID, with HTTP 200 when all records were removed or 207 when any failed. The interface removes only confirmed successes, keeps failed selections and distinguishes record-removal failures from file-cleanup warnings.

Deleting a job cascades to its configuration, attempts and step measurements. The database transaction commits **before** physical cleanup: a database failure never removes files. Only `DATA/jobs/<validated-id>` is eligible for recursive cleanup, including its PDF, reports, previews, artifacts and private logs. No client filename/path or manifest path is used. Shared/global application logs, SQLite files, prompts and other job directories are preserved.

If the private tree is missing, deletion still succeeds. Unsafe or unverifiable paths, including symlinks, mount points, special files and hardlinks outside the verified archive case, retain the tree (`warning_code: delete_files_unsafe`). Cleanup requires a symlink-attack-resistant `shutil.rmtree`; unsupported platforms retain files. Filesystem errors return `delete_files_failed`; cleanup may already be partial, but the committed history deletion remains successful. Both warnings are shown in the interface and require administrator inspection of server storage. A process crash between commit and cleanup can likewise leave an orphan directory; there is no automatic orphan purge. [Storage and archive cleanup](storage-retention.md#existing-explicit-deletion).

Both endpoints reuse the existing same-origin POST protection and the application's existing access model (no authentication or per-user isolation).

## Live output, metrics and diagnostics

Live output keeps only the latest pass, with bounded content and reasoning. The `reasoning` field is empty unless `?include_reasoning=true` is supplied. Only emitted reasoning is available; it may be incomplete. Disabling live output leaves generation streaming enabled.

The live route reads the process-local preview cache first, then the compatible `live_preview.json` checkpoint. In the current shared Flask/worker process, memory updates at the existing 0.8-second stream cadence. Disk is written at generation start/end, phase/pass transitions and every 20 seconds while text or reasoning is active. A separate reader process sees those checkpoints; the route never caches disk reads. Failed/cancelled generations preserve the latest published partial output as inactive. Restart recovery and retries reject previous-attempt output as a current stream. The checkpoint's internal attempt identifier is omitted from the public JSON; persistent pipeline artifacts are unchanged.

Metrics accept `?limit=200&before=<step-id>`: limit is 1–500, steps are newest first, and `next_before` identifies the next page. Responses include up to 100 `runs`, newest first, plus `steps`, `summary` and `next_before` from one SQLite snapshot. `runs[].id` and `runs[].status` use the same attempt identity and status as history and detail. Runs include queue and execution durations. `steps[].run_id` identifies the owning attempt. Steps carry reuse and failure statuses and available backend measurements. Attempts can appear with no step measurements.

Unknown token/timing values remain null or absent. First-event/content latency includes transport and backend waiting. `length` is a failure; `[DONE]` without an explicit finish reason is accepted as `done_without_reason`. There are no automatic generation retries or continuations. Numeric/page-reference checks count warnings, not semantic correctness.

Step `quality_checks` metrics keep historical raw-string recall counters and add `warnings`, `numeric_checks` and `semantic_validation: false`. Counts do not export entities, expected values or source extracts. Detailed checks, trusted page/section scope and skipped-check status remain in local `artifacts/<configuration-hash>/quality_checks.json`; source evidence is hash-verified in `source_evidence.json`. Neither file is exposed through a new API route. Warnings in the published Markdown do not change job success status. See [documentary reliability](documentary-reliability.md) for supported numeric formats and limits.

Diagnostics reads `/v1/models` and optional `/props`. It exposes sanitized observations, not credentials, URLs, raw templates or prompts. RSS is the processor's memory, not the engine's or host's. Private system prompts and saved templates are never included in these API responses.
