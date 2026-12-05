# Artifact growth and retention

There is no automatic purge. This note proposes a future opt-in policy; it adds no setting, scheduled task or deletion code. The default remains to retain job data until explicit history deletion.

## Current growth

Each job retains its PDF, immutable configuration, published report and bounded `live_preview.json`. Preview checkpoints replace one file rather than accumulating versions. SQLite attempts and step metrics accumulate with retries.

`artifacts/<configuration-hash>/` contains extracted text, chunks, section notes, merge levels, final output, evidence, checks and a hash-verified manifest. Recomputing a named artifact replaces it; additional sections/merge layouts and legacy configuration directories can leave older paths behind. Unused artifacts are not swept.

Before replacing the current report file, the pipeline archives its raw bytes as `previous_reports/<sha256>.md`. It publishes the archive atomically without overwriting an existing entry and verifies the digest before reusing one. Distinct contents add files. Storage grows with source size, distinct reports, artifact layouts and attempts. A crash can leave private staging files or an archive temporary linked to its canonical digest name. There is no automatic sweep.

## Storage for report publication

Use one processor instance with private, writable job directories on a persistent local filesystem. The data root and its parent path must stay stable and under trusted administration. Keep the uploaded PDF, report, stage and archive files under application control. Publication relies on stable device and inode identity and modification timestamps, safe directory-relative file operations, regular single-link source and report files, hard-link creation within the archive directory, crash-atomic same-directory rename, and effective file, directory and SQLite journal syncs. A local Docker bind mount can satisfy these requirements when its backing filesystem provides them.

Shared multi-host or network filesystems and storage layers that cannot supply these semantics are outside the supported durability scope. Memory-backed storage cannot preserve state across host loss. Corruption, ineffective flushes, external edits or directory moves, and loss of the data root are outside the recovery guarantee. A copy can change device or inode even when the bytes and timestamps match, including when copied to another directory on the same filesystem. Resolve pending publications in the original storage before taking a portable release backup. [Publication barriers](architecture.md#durability-scope) · [Release backups](releasing.md#save-the-current-image-and-complete-state).

## Proposed retention, disabled by default

A future policy could inventory bytes, age and status without modifying files, then present an explicit per-job archive plan. Its first candidates should be superseded reports from opted-in `done` jobs older than an administrator-selected horizon, with count/byte caps and a verified restore location. No automatic age threshold is enabled here.

Keep the current report, source PDF, configuration, manifest and verified intermediate work together. Exclude queued/running jobs and unfinished attempts. Retain failed, cancelled and token-limited jobs by default, even after retry exhaustion: their artifacts may be essential to compatible retries or future recovery tooling. Individual saved configuration snapshots remain immutable. For failed or cancelled jobs, `POST /api/jobs/<id>/resume` can create and select a new immutable configuration revision with increased analysis, merge and/or final output token budgets while retaining compatible prior artifacts; changing other settings requires a new analysis. Resume does not automatically delete historical snapshots, the source PDF, artifacts, reports or attempts. Terminal status or file age alone does not make intermediate artifacts disposable.

## Existing explicit deletion

History deletion commits SQLite removal before cleaning the job's private UUID directory. It refuses active jobs and unfinished attempts, and retains unsafe/shared filesystem paths. A crash or cleanup warning can leave an orphan directory; there is no automatic orphan purge. Deleting SQLite rows may leave reusable pages rather than shrink the database file.

Cleanup can reconcile an archive link left by interrupted publication. After checking the tree, it requires the exact private temporary and canonical digest names in the application-owned archive directory, with both entries accounting for the inode's two links and contents matching the digest. It syncs the archive and directories before unlinking the private name and syncs the archive directory again. An unverified or externally shared link leaves the tree in place.

Any future retention implementation must preserve these ownership checks and coherent backup requirements. [History deletion](api.md#history-deletion) · [Data, updates and backups](../README.md#data-updates-and-backups).
