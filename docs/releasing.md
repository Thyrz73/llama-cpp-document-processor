# Preparing and deploying a release

Version `2.0.0` prepares the first tagged release of the existing v2 application. `document_processor/__init__.py` is the version source; `/api/health` reports it alongside `status`. Keep the changelog **Unreleased** until publication is approved. The preparation commit is not a publication date.

The documented HTTP behavior in [api.md](api.md) is the public contract. Apply [SemVer](https://semver.org/spec/v2.0.0.html) to later releases. SQLite migration numbers, prompt versions and artifact identity are separate compatibility mechanisms.

## Gates before merging and publishing

1. Compare against the current GitHub `develop` and review the full PR diff. At preparation start, `develop` was `afa5404ccc4ffa6d3f77942eb9b6dd7ff20d71ca`; `5c5320e` was 65 commits ahead and zero behind. Recheck if either branch moves; do not merge/rebase just to verify the comparison.
2. Run the locked Python 3.12 / Node 22 checks in [CONTRIBUTING.md](../CONTRIBUTING.md), including coverage. Validate legacy database migration, artifact reuse/identity refusal, cancellation/restart, live output and French/English reports with disposable data and simulated model responses.
3. Require green CI on the **final PR head**, including Compose, Docker build and the constrained runtime smoke. An older green commit validates only that commit. Keep the single CI job until measurements justify duplicated setup or parallel jobs.
4. Test the image on the target Docker host under the default 512 Mio / 0.75 CPU limits, with `OMP_THREAD_LIMIT=1`. Check old reports, mixed PDF/OCR, stop/restart, memory and OOM events. A build or health response alone does not validate memory capacity.
5. Verify a quiescent backup and its exact rollback image by restoring them in a separate disposable directory. Follow the [state backup procedure](#save-the-current-image-and-complete-state).
6. After authorization, push the source branch and open a PR **into `develop`**, including [measured validation](release-validation.md) and outstanding deployment checks. Obtain approval before merging. Any later `main` promotion, release date, `v2.0.0` tag or GitHub release requires an explicit decision on the exact reviewed commit.

The offline container smoke checks legacy migration, retained reports/history, French/English reader, live route, real Tesseract, SIGTERM and backup integrity. It never submits an analysis or requests inference:

```bash
docker compose config --quiet
docker build -t document-processor:release-check .
docker run --rm -i --init --network none \
  --memory 512m --memory-swap 512m --cpus 0.75 --pids-limit 64 \
  -e OMP_THREAD_LIMIT=1 \
  document-processor:release-check python - < tests/smoke_container.py
```

Matching memory and memory-swap disables additional swap; verify enforcement on the target host. [Docker resource constraints](https://docs.docker.com/engine/containers/resource_constraints/).

## Save the current image and complete state

Run from the deployment directory with the original Compose project name and overlays. The commands below use the base file. Include the deployed network overlay consistently if applicable.

1. Pause new submissions and Retry/Resume requests. Let the queue drain until there are no queued or running jobs and no unfinished attempts. If a job requires report recovery, restore storage access and resolve its publication with the running version on the original data directory, restarting as needed. [Publication failure recovery](architecture.md#publication-failure-recovery).
2. Save the exact running image and deployment metadata, then stop the processor as shown below. Confirm that every processor and any other SQLite or data-tree writer has stopped. Keep them stopped through verification of the database state and the raw copy.

Backups contain private documents, credentials and prompts. Keep them outside Git and restrict access:

```bash
umask 077
release_backup="../document-processor-backup-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$release_backup"
processor_container=$(docker compose ps -q document-processor)
test -n "$processor_container"
processor_image=$(docker inspect --format '{{.Image}}' "$processor_container")
rollback_image="document-processor:rollback-$(date +%Y%m%d-%H%M%S)"
docker image tag "$processor_image" "$rollback_image"
docker image save -o "$release_backup/image.tar" "$rollback_image"
printf '%s\n' "$rollback_image" > "$release_backup/image-tag.txt"
cp compose.yaml "$release_backup/compose.yaml"
git rev-parse HEAD > "$release_backup/source-revision.txt"
git archive HEAD > "$release_backup/source.tar"
docker compose stop document-processor
```

Save every deployed Compose overlay and any additional deployment configuration needed by the saved image. After all writers stop, verify the queue and pending table using a normal SQLite read so committed WAL frames are visible. The table is absent on older releases. A nonzero result from this check means the state is still unsuitable for a release backup.

```bash
python3 - data/jobs.sqlite3 <<'PY'
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

database = Path(sys.argv[1]).resolve(strict=True).as_uri()
with closing(sqlite3.connect(database + "?mode=ro", uri=True)) as con:
    tables = {name for (name,) in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}
    if con.execute(
        "SELECT 1 FROM jobs WHERE status IN ('queued', 'running') LIMIT 1"
    ).fetchone():
        sys.exit("The queue has not drained.")
    if "job_runs" in tables and con.execute(
        "SELECT 1 FROM job_runs WHERE status='running' LIMIT 1"
    ).fetchone():
        sys.exit("An attempt is still running.")
    if "report_publications" in tables and con.execute(
        "SELECT 1 FROM report_publications LIMIT 1"
    ).fetchone():
        sys.exit("A report publication is still pending.")
PY
```

After the check passes and the connection is closed, archive the complete state. Keep the matching WAL and SHM files when present. SQLite may need the WAL for committed data that has yet to reach the main database. The SHM is a transient index SQLite can rebuild. Let SQLite manage both files and keep any sidecars from this copy together. [Checkpoint and backup details](migration-v2.md#update).

```bash
tar -czf "$release_backup/state.tar.gz" .env config data
tar -tzf "$release_backup/state.tar.gz" > "$release_backup/state-files.txt"
```

Rehearse the restore in a separate disposable directory before deployment. Extract the state archive there and load and identify the saved image using the [rollback staging commands](#roll-back-image-and-matching-state-together). Verify SQLite integrity (`PRAGMA integrity_check` should return `ok`) and rerun the quiescence check against the restored database. If its WAL is nonempty, run `PRAGMA wal_checkpoint(TRUNCATE)` on the disposable database and confirm that it succeeds and the WAL is empty. Then run `python3 scripts/check_jobs.py <restored-data-dir>` and check the integrity result and pending counters. [Inspector output](migration-v2.md#inspecting-saved-data).

Verify that the matching image opens the restored copy with its configuration and permissions, shows the expected history and can download an existing report when available. Run this check with isolated mounts and a separate Compose project and port so it uses only the disposable state. A pending report's device and inode may change on restore, even when its bytes are identical. A copy with an unresolved intent is outside the supported release backup procedure. [Storage assumptions](storage-retention.md#storage-for-report-publication).

## Deploy the reviewed revision

Preserve `.env`, the private prompt and all data. From the intended reviewed source:

```bash
docker compose config --quiet
docker compose up -d --build --no-deps document-processor
docker compose ps
docker compose logs --tail=100 document-processor
curl -f http://127.0.0.1:9932/api/health
docker stats --no-stream
```

Adapt address/port as configured. Verify `status`, the intended `version`, old report bytes, French/English views, history/live and migration logs. Reading reports requests no inference. Keep the old image and backups until acceptance.

The image runs as a non-root user. Make `data/` writable by the configured UID/GID; keep the private bind or an authenticated reverse proxy. Do not scale independent workers sharing this data as part of the release.

## Roll back image and matching state together

Pause submissions, drain the queue, resolve publications on the current data directory and stop the new processor and every other writer. Save the post-upgrade image, data and configuration separately using the same backup checks before replacing state. Keep new Markdown reports separately if needed. Restore the pre-upgrade state as a unit and keep post-upgrade databases, snapshots and manifests separate. If the current storage failure prevents settling a pending publication, retain the original directory and its files in place for recovery with the matching image. Treat any copy of that pending state as diagnostic material only.

Set `release_backup` to the verified pre-upgrade backup. Stage its state in a new directory and load the saved image:

```bash
rollback_restore=$(mktemp -d ../document-processor-restore-XXXXXX)
tar -xzf "$release_backup/state.tar.gz" -C "$rollback_restore"
docker image load -i "$release_backup/image.tar"
rollback_image=$(cat "$release_backup/image-tag.txt")
docker image inspect "$rollback_image" > /dev/null
```

After verifying the staged state and retaining the post-upgrade backup, move the current `data/` aside. Restore the **complete** staged `data/`, `.env` and deployment configuration with their ownership and permissions. Keep WAL/SHM with their matching database. Select the exact saved image through a private override:

```bash
printf 'services:\n  document-processor:\n    image: %s\n' "$rollback_image" \
  > "$release_backup/rollback.yaml"
docker compose --project-directory "$PWD" \
  -f "$release_backup/compose.yaml" -f "$release_backup/rollback.yaml" config --quiet
docker compose --project-directory "$PWD" \
  -f "$release_backup/compose.yaml" -f "$release_backup/rollback.yaml" \
  up -d --no-build --no-deps document-processor
```

Preserve the original project name, and include any backed-up network overlay before `rollback.yaml`. `--project-directory` keeps relative data/config mounts at the deployment location; `--no-build` prevents replacing the saved image with newer source. Verify logs, health, restored history and report bytes. Older health responses may lack `version`; compare the saved image identity instead. llama.cpp needs no restart.

There is no down-migration. Older numbered-migration code refuses newer schemas. Restore matching state even if schema numbers coincide: snapshot/artifact semantics can still differ. Retain both backups until rollback is accepted.

## Before continuation after token limits

- Preserve original immutable snapshots and source/model/template/sampling identity. A changed budget must not silently make old artifacts compatible.
- Distinguish verified completed steps from partial streams ending in `length`, timeout, disconnection or cancellation. Partial preview text is not a completed reusable artifact.
- Define context reconstruction, provenance, token/call/attempt limits and restart-safe continuation semantics before generating more text. Avoid duplicate appends; preserve citations, source scope, language and metrics.
- Keep continuation opt-in and retain `previous_reports/` and original artifacts on failure/refusal. Validate with offline responses first; real model generation requires separate approval.
- The deferred extraction-process work does not remove OCR cancellation latency or native-reader memory risks.
