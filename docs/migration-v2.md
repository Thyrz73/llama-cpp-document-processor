# Updates, saved jobs and rollback

Updating Document Processor does not restart or reconfigure llama.cpp. Keep the existing `data/`, `.env` and private `config/system_prompt.txt`.

For the first tagged release, follow [release gates, exact-image backup and Docker rollback](releasing.md). The application version reported by `/api/health` is independent of the numbered SQLite schema and artifact/prompt versions.

## Update

Before updating, follow the [backup and disposable restore procedure](releasing.md#save-the-current-image-and-complete-state). Drain the queue, resolve report publications in the original data directory, stop every writer, and verify that `report_publications` is empty where present. Keep the coherent database, complete data tree, deployment configuration and exact old application image together.

Shutdown waits up to 5 seconds for the worker, then attempts one checkpoint with a 1-second lock timeout. `sqlite_checkpoint_incomplete` reports busy/incomplete outcomes and frame counts; `sqlite_checkpoint_failed` reports SQLite exceptions without their private messages. `worker_shutdown_timeout` means an operation did not cooperate within the worker wait. A raw backup preserves any matching WAL and SHM files alongside the database. The WAL can contain committed changes missing from the main file. The SHM is SQLite's transient WAL index, which SQLite can rebuild. Let SQLite manage the sidecars. Ordinary `synchronous=NORMAL` writes can still lose recent commits on power failure. [SQLite checkpoint results](https://www.sqlite.org/pragma.html#pragma_wal_checkpoint) · [WAL persistence](https://www.sqlite.org/wal.html#the_wal_file) · [Publication durability scope](architecture.md#durability-scope).

`Connection.backup()` can produce a coherent database-only snapshot including committed WAL data. Explicitly close the source and destination connections. For a release, make a complete stopped backup so PDFs, reports and manifests match the database. Copying active database files is unsupported. [SQLite backup API](https://www.sqlite.org/backup.html).

Update the source from the intended branch, then:

```bash
docker compose config --quiet
docker compose up -d --build --no-deps document-processor
docker compose ps
docker compose logs --tail=100 document-processor
curl -f http://127.0.0.1:9932/api/health
```

If using the network overlay, include `-f compose.yaml -f compose.network.example.yaml` in each command. Adapt the health URL to your bind address and port.

Check an existing report download, profile settings and a new small PDF. No model call is needed to view old reports or profiles.

## What happens to existing jobs

Startup applies missing additive migrations through schema **9**. Version 8 adds pending report records, and version 9 adds their nullable staging basename. Older reports and attempts need no backfill. Startup first checks pending publications and can finish a verified report on the original attempt. It requeues ordinary interrupted work and completes pending cancellations. The saved limit still applies before starting another attempt. [Publication failure recovery](architecture.md#publication-failure-recovery) · [Retry and Resume eligibility](api.md#progress-retries-and-cancellation).

New jobs save resolved options, OCR settings, source hash, system prompt and task templates in a private snapshot. Retries keep it. **Changing prompts, profiles or environment values applies to new analyses.** Credentials and the backend URL remain runtime settings.

Work files live under `data/jobs/<id>/artifacts/<configuration-hash>/`. A manifest checks dependencies and file hashes before reuse. Missing, incomplete or damaged steps are recomputed. Changed source PDFs or detected model/template identity changes prevent reuse; the advertised model name alone cannot identify the exact GGUF file.

Old completed reports remain downloadable. Incomplete jobs without snapshots get current settings and a `legacy_recomputed` warning; original files remain. The UTF-8 correction also recomputes generated steps saved before that correction on retry, while retaining compatible extraction. See [UTF-8 handling](utf8-correction.md).

A replaced report is archived under `previous_reports/<hash>.md`. There is no automatic cleanup.

## Inspecting saved data

To inspect a stopped data directory or backup without starting a worker:

```bash
python scripts/check_jobs.py /path/to/data
```

This reads original snapshots and every stored resume revision, checks selection/attempt references, and verifies source hashes and each configuration’s artifact manifest. Snapshot and artifact counts include all revisions. Jobs without snapshots are counted separately. Missing artifact directories are allowed before processing; an existing configuration directory with a missing or malformed manifest is an integrity error. Reads reject unsafe links and special files, bound manifest allocation, and stream artifact hashes. It prints counts, not document text; integrity failures produce a nonzero exit code. Use a stopped, checkpointed database or coherent backup: the inspector refuses a nonempty WAL rather than ignoring committed changes, and never creates SQLite WAL/SHM files or migrates data.

The inspector also checks pending report publications against the owning job, attempt, saving step, and configuration revision. It verifies the source PDF against the snapshot and checks the report's file identity, size, digest, and terminal metadata. It reports these aggregate counts:

| Counter | Meaning |
| --- | --- |
| `jobs_without_pending_publication` | Jobs with no publication record. In schemas 1–7 all jobs are in this count. |
| `pending_publications_staged` | The recorded staging file matches, and the report destination is absent or a single-link regular file. |
| `pending_publications_published` | The current report file matches and the SQLite completion is still pending. Schema 8 can verify only this file location. |
| `pending_publications_recoverable` | Verified staged or published records eligible to finish on startup. A verified intent with cancellation requested still counts as staged or published and is excluded here. |
| `pending_publications_invalid` | Records with inconsistent ownership or metadata, an unverifiable source, or no safely verifiable report. Each adds an integrity error. Other checks can report additional errors for the same underlying damage. |

The inspector only verifies files and metadata. The processor installs and commits reports during recovery. For a release backup, require all four `pending_publications_*` counters to be zero and `jobs_without_pending_publication` to equal `jobs`. The invalid counter includes orphaned records, so the job count alone is insufficient. Run inspection on the original stopped, checkpointed storage when diagnosing a pending intent. A copied file with a different device or inode fails identity verification even with an identical digest. [Supported storage](storage-retention.md#storage-for-report-publication).

## Prompts

The shipped task templates now distinguish causal claims, hypotheses, forecast gaps and missing information. Section analysis checks citations against source markers; later stages preserve the evidence in the notes.

Updating the code provides these templates to new jobs. The private `config/system_prompt.txt` is preserved: compare it with the updated example and merge useful wording manually. A completed job cannot be retried to apply new prompts; upload the PDF as a new analysis.

## Rollback

Use the [image and state rollback procedure](releasing.md#roll-back-image-and-matching-state-together). Save post-update state separately and restore the old image with its verified pre-update data and configuration. Restore the whole state together even if the schema number matches. Versions with numbered migrations refuse a newer schema at startup (`Database error: …`).

Recent Markdown reports can be retained separately. Keep both backups until the chosen version and downloads are verified. llama.cpp needs no restart.
