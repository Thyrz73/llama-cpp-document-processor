"""Store jobs in SQLite and their files under ``<data dir>/jobs/<job id>/``.

JobStore is the only code that reads or writes job records: the web routes,
the worker and the pipeline call its methods instead of writing SQL. Each
thread uses its own SQLite connection, kept open between calls (see
database.ThreadConnections), so the store is safe to share between the web
threads and the worker thread. Call close() when the process stops.
"""

import copy
import json
import logging
import math
import os
import re
import shutil
import stat
import threading
import time
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path

from . import database
from .config import fingerprint, increase_budgets, public_config
from .contracts import ArtifactHistory, ConfigurationRevision, PublicJobConfig
from .errors import Cancelled, ProcessingError
from .files import (
    REPORT_ARCHIVE_DIR,
    is_report_staging_name,
    matches_report_publication,
    reconcile_archive_links,
    report_file_identity,
    source_file_state,
)
from .observability import event
from .previews import PreviewCache
from .report_text import REPORT_FILE as REPORT_FILE
from .reports import is_report_download_name

# Files kept in each job directory. REPORT_FILE is re-exported for old callers;
# report_text owns the historical name used by both jobs and artifacts.
SOURCE_FILE = "source.pdf"
PREVIEW_FILE = "live_preview.json"
# More than two visible history pages; retain only sanitized public fields.
PUBLIC_CONFIG_CACHE_SIZE = 256
# Hard ceiling for cross-revision artifact lookup, including revision 0.
MAX_ARTIFACT_REVISIONS = 32
LATEST_ATTEMPT_COLUMNS = (
    "attempt.id AS latest_attempt_id, attempt.status AS latest_attempt_status"
)
LATEST_ATTEMPT_JOIN = (
    "LEFT JOIN job_runs AS attempt ON attempt.id=("
    "SELECT id FROM job_runs WHERE job_id=jobs.id ORDER BY id DESC LIMIT 1) "
)
REPORT_RECOVERY_REQUIRED = "publication_recovery_required"

# Columns that update_job() may change; every other column is fixed at creation.
UPDATABLE_COLUMNS = {
    "status",
    "stage",
    "pages",
    "total_chunks",
    "done_chunks",
    "error",
    "progress_percent",
    "phase_code",
    "phase_args",
    "error_code",
    "cancel_requested",
    "queued_at",
    "report_name",
}
# Columns returned by the API; private snapshots live in separate configuration tables.
PUBLIC_COLUMNS = {
    "id",
    "filename",
    "question",
    "status",
    "stage",
    "pages",
    "total_chunks",
    "done_chunks",
    "error",
    "created_at",
    "updated_at",
    "progress_percent",
    "phase_code",
    "phase_args",
    "error_code",
    "cancel_requested",
    "queued_at",
    "report_name",
    "question_custom",
    "latest_attempt_id",
    "latest_attempt_status",
}


def is_job_id(value):
    """Accept only server-generated job IDs (32 lowercase hex), never a path."""
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def utcnow():
    """Return the current UTC time to the second, as stored in job rows."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def now():
    """Return the current UTC time to the millisecond, for measurements and previews."""
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class InvalidJobPath(LookupError):
    """The ID is not a server-generated job ID, or its directory is a symlink."""


def _finite_json_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("Nonfinite JSON number.")
    return value


def _nonnegative_measurement(value: object) -> bool:
    if type(value) is int:
        return value >= 0
    return type(value) is float and math.isfinite(value) and value >= 0


def report_publication_metadata_error(report) -> str | None:
    """Return the first invalid field without exposing its value or changing the record.

    The completion transaction separately checks ownership and file identity.
    Version 8 rows have no staging basename. Older provenance may omit counters.
    """
    if not is_job_id(report["job_id"]):
        return "job_id"
    for field in ("run_id", "step_id", "revision", "file_size"):
        value = report[field]
        minimum = 1 if field in ("run_id", "step_id") else 0
        if type(value) is not int or not minimum <= value < 2**63:
            return field
    for field in ("config_fingerprint", "sha256"):
        value = report[field]
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            return field
    identity = report["file_identity"]
    if not isinstance(identity, str) or not re.fullmatch(
        r"[0-9]+:[0-9]+:-?[0-9]+", identity
    ):
        return "file_identity"
    if not is_report_download_name(report["report_name"]):
        return "report_name"
    try:
        staging_name = report["staging_name"]
    except (IndexError, KeyError):
        staging_name = None
    if staging_name is not None and not is_report_staging_name(staging_name):
        return "staging_name"
    for field in ("step_duration_ms", "run_duration_ms"):
        if not _nonnegative_measurement(report[field]):
            return field

    raw = report["provenance"]
    if not isinstance(raw, str):
        return "provenance"
    try:
        value = json.loads(
            raw, parse_float=_finite_json_float, parse_constant=_finite_json_float
        )
    except (ValueError, RecursionError):
        return "provenance"
    if not isinstance(value, dict):
        return "provenance"
    for field in ("generation_calls", "tokenization_calls", "tokenization_cache_hits"):
        if field in value and (type(value[field]) is not int or value[field] < 0):
            return "provenance"
    if "tokenization_ms" in value and not _nonnegative_measurement(
        value["tokenization_ms"]
    ):
        return "provenance"
    for field in ("context_tokens", "slots"):
        measurement = value.get(field)
        if measurement is not None and (
            type(measurement) is not int or measurement <= 0
        ):
            return "provenance"
    if "sampling" in value:
        sampling = value["sampling"]
        if not isinstance(sampling, dict) or any(
            key in sampling and not _nonnegative_measurement(sampling[key])
            for key in ("temperature", "top_p", "top_k", "min_p", "repeat_penalty")
        ):
            return "provenance"
    return None


class _ReportPublicationRejected(Exception):
    """The attempt owns the pending record, but cannot publish it successfully."""

    def __init__(self, report, *, source_rejected=False):
        super().__init__("The pending report could not be verified.")
        self.report = report
        self.source_rejected = source_rejected


def _log_invalid_publication(report, field: str) -> None:
    job_id, run_id = report["job_id"], report["run_id"]
    event(
        "report_publication_metadata_rejected",
        logging.WARNING,
        job_id=job_id if is_job_id(job_id) else None,
        attempt_id=run_id if type(run_id) is int and run_id > 0 else None,
        field=field,
    )


class JobStore:
    """Read and write jobs, their configuration snapshots and their files."""

    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)
        self.db_path = self.data_dir / "jobs.sqlite3"
        self._connections = database.ThreadConnections(self.db_path)
        self.previews = PreviewCache()
        self._public_config_lock = threading.Lock()
        self._public_configs: OrderedDict[tuple[str, str], PublicJobConfig] = (
            OrderedDict()
        )

    def connect(self, *, durable=False):
        """Open a transaction on the jobs database, on this thread's connection (see database.ThreadConnections).

        The block cannot contain another one, so do not call other JobStore methods inside it.
        """
        return self._connections.transaction(durable=durable)

    def close(self, *, checkpoint=True):
        """Close only the caller's connection, optionally attempting a WAL checkpoint.

        The worker uses checkpoint=False; the main thread makes the final
        attempt after waiting for it. Preserve WAL files if a checkpoint is
        incomplete or other writers may still commit (see ThreadConnections.close).
        """
        self._connections.close(checkpoint=checkpoint)

    def initialize(self):
        """Create the data directory and schema, then recover jobs cut short by a restart."""
        self.previews.clear()
        with self._public_config_lock:
            self._public_configs.clear()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        event("workspace_ready", status="available")
        database.initialize(self.db_path)
        pending_query = "SELECT job_id, run_id FROM report_publications"
        with self.connect() as con:
            pending = [tuple(row) for row in con.execute(pending_query)]
        sources = {
            (job_id, run_id): self._verify_recovery_source(job_id, run_id)
            for job_id, run_id in pending
        }
        recovered_reports = []
        with self.connect(durable=True) as con:
            con.execute("BEGIN IMMEDIATE")
            current = [tuple(row) for row in con.execute(pending_query)]
            if any(key not in sources for key in current):
                raise RuntimeError(
                    "A new report publication appeared during startup recovery."
                )
            for job_id, run_id in current:
                try:
                    report = self._complete_report(
                        con,
                        job_id,
                        run_id,
                        recovery=True,
                        source=sources[job_id, run_id],
                    )
                except _ReportPublicationRejected as exc:
                    self._abandon_report(
                        con, exc.report, "failed", source_rejected=exc.source_rejected
                    )
                    continue
                except Cancelled:
                    report = None
                if report is None:
                    con.execute(
                        "DELETE FROM report_publications WHERE job_id=?", (job_id,)
                    )
                else:
                    recovered_reports.append(report)
            # Interrupted records remain visible as attempts, rather than looking active forever.
            con.execute(
                "UPDATE job_steps SET status='interrupted', finished_at=? WHERE status='running'",
                (now(),),
            )
            con.execute(
                "UPDATE job_runs SET status='interrupted', finished_at=? WHERE status='running'",
                (now(),),
            )
            interrupted = con.execute(
                "SELECT id,cancel_requested FROM jobs WHERE status='running' "
                "OR (status='queued' AND cancel_requested=1)"
            ).fetchall()
            con.execute(
                "UPDATE jobs SET status='cancelled', stage='Cancelled', phase_code='cancelled' "
                "WHERE cancel_requested=1 AND status IN ('queued','running')"
            )
            con.execute(
                "UPDATE jobs SET status='queued', stage='Resuming after restart', queued_at=? "
                "WHERE status='running'",
                (utcnow(),),
            )
        for report in recovered_reports:
            self._log_report_completion(report)
            event(
                "report_recovered", job_id=report["job_id"], attempt_id=report["run_id"]
            )
        for row in interrupted:
            event(
                "job_recovered",
                job_id=row["id"],
                status="cancelled" if row["cancel_requested"] else "queued",
            )
        event("sqlite_ready", status="initialized")

    # Job files ----------------------------------------------------------------

    def job_dir(self, job_id):
        """Return the job directory path without creating it.

        Raise InvalidJobPath for anything but a server-generated ID, or when
        the directory resolves elsewhere (a symlinked job root), so an ID can
        never be used as an arbitrary path.
        """
        if not is_job_id(job_id):
            event("invalid_job_id", logging.WARNING, status="rejected")
            raise InvalidJobPath(job_id)
        directory = self.data_dir / "jobs" / job_id
        if directory.resolve() != self.data_dir.resolve() / "jobs" / job_id:
            event("invalid_job_path", logging.WARNING, job_id=job_id, status="rejected")
            raise InvalidJobPath(job_id)
        return directory

    def report_available(self, job_id):
        """Cheaply tell the list whether a final report can be offered.

        Use lstat only: the jobs root and job directory must be real directories
        and the report a regular file, never a symlink. The report routes repeat
        the full path checks before serving it.
        """
        if not is_job_id(job_id):
            return False
        root = self.data_dir / "jobs"
        try:
            return (
                stat.S_ISDIR(os.lstat(root).st_mode)
                and stat.S_ISDIR(os.lstat(root / job_id).st_mode)
                and stat.S_ISREG(os.lstat(root / job_id / REPORT_FILE).st_mode)
            )
        except OSError:
            return False

    def remove_files(self, job_id):
        """Remove only an application's private UUID directory after DB commit.

        Retain the entire tree if ownership is uncertain (links, mounts, special
        files or an unsafe rmtree implementation). Never follow a stored filename
        or artifact path. Reconcile verified archive aliases after the tree check.
        A cleanup error is a warning, not a database rollback:
        some files may already be gone and history removal is still durable.
        Return None, "delete_files_unsafe" or "delete_files_failed".
        """
        if not is_job_id(job_id):
            return "delete_files_unsafe"
        directory = self.data_dir / "jobs" / job_id
        try:
            if (
                directory.resolve() != self.data_dir.resolve() / "jobs" / job_id
                or directory.is_symlink()
            ):
                return "delete_files_unsafe"
            try:
                root_stat = directory.lstat()
            except FileNotFoundError:
                return None
            if not stat.S_ISDIR(root_stat.st_mode) or not getattr(
                shutil.rmtree, "avoids_symlink_attacks", False
            ):
                return "delete_files_unsafe"

            def walk_error(error):
                raise error

            archive = directory / REPORT_ARCHIVE_DIR
            linked_archives = []
            for root, dirs, files in os.walk(
                directory, followlinks=False, onerror=walk_error
            ):
                for path in [Path(root), *(Path(root) / name for name in dirs + files)]:
                    info = path.lstat()
                    if (
                        path.is_symlink()
                        or path.is_mount()
                        or info.st_dev != root_stat.st_dev
                        or not (
                            stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)
                        )
                    ):
                        return "delete_files_unsafe"
                    if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
                        if path.parent != archive:
                            return "delete_files_unsafe"
                        linked_archives.append(path.name)
            if linked_archives and not reconcile_archive_links(
                directory, linked_archives
            ):
                return "delete_files_unsafe"
            shutil.rmtree(directory)
        except RuntimeError:
            # Path.resolve raises RuntimeError for symlink loops on Python 3.12.
            return "delete_files_unsafe"
        except OSError as exc:
            event(
                "history_cleanup_failed", job_id=job_id, error_type=type(exc).__name__
            )
            return "delete_files_failed"
        return None

    # Job records --------------------------------------------------------------

    def serialize(self, row):
        """Convert a SQLite row into a consistent API dictionary.

        Present every ``done`` job at 100 percent, even if an older database
        still stores zero. This normalization does not rewrite the SQLite row.
        """
        # sqlite3.Row iterates over values; keys() is required for column names.
        job = {key: row[key] for key in row.keys() if key in PUBLIC_COLUMNS}  # noqa: SIM118
        job["phase_args"] = json.loads(job.get("phase_args") or "{}")
        # The migration also initialized older completed jobs to 0 percent.
        if job["status"] == "done":
            job["progress_percent"] = 100
            job["report_available"] = self.report_available(job["id"])
        return job

    def get_job(self, job_id, *, include_attempt=False):
        """Return the normalized job, optionally with its latest attempt, or None."""
        query = "SELECT * FROM jobs WHERE id=?"
        if include_attempt:
            query = (
                f"SELECT jobs.*, {LATEST_ATTEMPT_COLUMNS} FROM jobs {LATEST_ATTEMPT_JOIN}"
                "WHERE jobs.id=?"
            )
        with self.connect() as con:
            row = con.execute(query, (job_id,)).fetchone()
        return None if row is None else self.serialize(row)

    def get_job_detail(self, job_id):
        """Return the job, latest attempt and verified public config from one snapshot."""
        with self.connect() as con:
            con.execute("BEGIN")
            row = con.execute(
                f"SELECT jobs.*, {LATEST_ATTEMPT_COLUMNS}, "
                "COALESCE(selected.revision, 0) AS selected_revision FROM jobs "
                f"{LATEST_ATTEMPT_JOIN}"
                "LEFT JOIN job_config_selections AS selected ON selected.job_id=jobs.id "
                "WHERE jobs.id=?",
                (job_id,),
            ).fetchone()
            if row is None:
                return None
            saved = self._config_row(con, job_id, row["selected_revision"])
            config = self._decode_config(saved) if saved is not None else None
            public = public_config(config, saved["fingerprint"]) if config else None
        job = self.serialize(row)
        if public is not None:
            job["configuration"] = public
        return job

    def get_live_job(self, job_id):
        """Read job state and the latest attempt together, without loading its configuration."""
        with self.connect() as con:
            row = con.execute(
                "SELECT jobs.*, (SELECT MAX(id) FROM job_runs WHERE job_id=jobs.id) "
                "AS live_attempt_id FROM jobs WHERE id=?",
                (job_id,),
            ).fetchone()
        return (
            (None, None)
            if row is None
            else (self.serialize(row), row["live_attempt_id"])
        )

    def failed_phase(self, job_id, after_attempt_id, error_code):
        """Identify a failed generation step from this worker execution only.

        The worker captures the latest attempt ID before calling the pipeline.
        A failure before a new attempt starts must never inherit an older
        attempt's stage, even when both executions occur in the same second.
        """
        with self.connect() as con:
            row = con.execute(
                "SELECT run.id AS attempt_id, run.status AS run_status, "
                "run.finished_at AS run_finished_at, step.stage, step.status, "
                "step.finished_at, step.metrics FROM job_runs AS run "
                "LEFT JOIN job_steps AS step ON step.id=("
                "SELECT MAX(id) FROM job_steps WHERE job_id=run.job_id "
                "AND run_id=run.id AND status='failed') "
                "WHERE run.job_id=? ORDER BY run.id DESC LIMIT 1",
                (job_id,),
            ).fetchone()
        if (
            row is None
            or row["attempt_id"] <= after_attempt_id
            or row["run_status"] != "failed"
            or not row["run_finished_at"]
            or row["status"] != "failed"
            or not row["finished_at"]
            or row["stage"] not in ("section", "merge", "final")
        ):
            return None
        try:
            metrics = json.loads(row["metrics"])
        except (TypeError, ValueError):
            return None
        if not isinstance(metrics, dict) or metrics.get("error_code") != error_code:
            return None
        return {
            "attempt_id": row["attempt_id"],
            "code": row["stage"],
            "error_code": error_code,
        }

    def list_jobs(self, limit=100):
        """Return recent jobs with their latest attempt, public configuration and queue activity.

        The activity flag covers the whole queue, including older jobs outside
        the list, so the browser keeps polling while any job is queued or running.
        """
        # Serialize cache fills with invalidation, including concurrent HTTP readers.
        # Only fingerprints are read on hits: private snapshot text never leaves SQLite.
        with (
            self._public_config_lock,
            self.connect() as con,
        ):
            # SELECT alone does not begin a transaction. Keep metadata, activity
            # and cache misses in one read snapshot without reserving a writer.
            con.execute("BEGIN")
            rows = con.execute(
                "SELECT jobs.*, COALESCE(revisions.fingerprint, job_configs.fingerprint) "
                f"AS config_fingerprint, {LATEST_ATTEMPT_COLUMNS} FROM jobs "
                f"{LATEST_ATTEMPT_JOIN}"
                "LEFT JOIN job_configs ON job_configs.job_id=jobs.id "
                "LEFT JOIN job_config_selections AS selected ON selected.job_id=jobs.id "
                "LEFT JOIN job_config_revisions AS revisions "
                "ON revisions.job_id=selected.job_id AND revisions.revision=selected.revision "
                "ORDER BY jobs.created_at DESC, jobs.id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            has_active = con.execute(
                "SELECT EXISTS(SELECT 1 FROM jobs WHERE status IN ('queued', 'running'))"
            ).fetchone()[0]
            configs = {}
            missing = []
            for row in rows:
                key = (row["id"], row["config_fingerprint"])
                if key[1] is None:
                    continue  # Legacy job: do not cache the absence of a snapshot.
                cached = self._public_configs.get(key)
                if cached is None:
                    missing.append(row["id"])
                else:
                    self._public_configs.move_to_end(key)
                    configs[row["id"]] = copy.deepcopy(cached)
            if missing:
                placeholders = ",".join("?" for _ in missing)
                for row in con.execute(
                    "SELECT original.job_id, "
                    "COALESCE(revisions.fingerprint, original.fingerprint) AS fingerprint, "
                    "COALESCE(revisions.snapshot, original.snapshot) AS snapshot "
                    "FROM job_configs AS original "
                    "LEFT JOIN job_config_selections AS selected ON selected.job_id=original.job_id "
                    "LEFT JOIN job_config_revisions AS revisions "
                    "ON revisions.job_id=selected.job_id AND revisions.revision=selected.revision "
                    f"WHERE original.job_id IN ({placeholders})",
                    missing,
                ):
                    public = public_config(
                        json.loads(row["snapshot"]), row["fingerprint"]
                    )
                    key = (row["job_id"], row["fingerprint"])
                    self._public_configs[key] = copy.deepcopy(public)
                    self._public_configs.move_to_end(key)
                    configs[row["job_id"]] = public
                    while len(self._public_configs) > PUBLIC_CONFIG_CACHE_SIZE:
                        self._public_configs.popitem(last=False)
        jobs = [self.serialize(row) for row in rows]
        for job in jobs:
            if job["id"] in configs:
                job["configuration"] = configs[job["id"]]
        return jobs, bool(has_active)

    def _discard_public_config(self, job_id):
        """Invalidate a job after deletion, snapshot creation or revision selection."""
        with self._public_config_lock:
            for key in list(self._public_configs):
                if key[0] == job_id:
                    del self._public_configs[key]

    def create_job(self, job_id, filename, question, question_custom, config):
        """Insert a queued job together with its immutable configuration snapshot."""
        created = utcnow()
        with self.connect() as con:
            con.execute(
                """INSERT INTO jobs (id, filename, question, status, stage, created_at, updated_at,
                           queued_at, question_custom) VALUES (?, ?, ?, 'queued', 'Queued', ?, ?, ?, ?)""",
                (
                    job_id,
                    filename,
                    question,
                    created,
                    created,
                    created,
                    question_custom,
                ),
            )
            self._insert_config(con, job_id, config)

    def update_job(self, job_id, *, worker_terminal=False, **values):
        """Store values and the update time for job_id.

        values maps UPDATABLE_COLUMNS to their new values. Becoming ``done``
        forces 100 percent and raises Cancelled instead if a cancellation was
        requested in the meantime. An unknown ID creates no row. Worker error
        handling only updates a running job; pending report completion owns
        its eventual success or startup recovery.
        """
        if not values:
            return
        if values.get("status") == "done":
            values["progress_percent"] = 100
        if set(values) - UPDATABLE_COLUMNS:
            raise ValueError("Unsupported job update field")
        values["updated_at"] = utcnow()
        parts = ", ".join(f"{k}=?" for k in values)
        where = "id=?"
        if worker_terminal:
            where += " AND status='running'"
            where += " AND NOT EXISTS (SELECT 1 FROM report_publications WHERE job_id=jobs.id)"
        with self.connect() as con:
            if values.get("status") == "done":
                con.execute("BEGIN IMMEDIATE")
                row = con.execute(
                    "SELECT cancel_requested FROM jobs WHERE id=?", (job_id,)
                ).fetchone()
                if row and row["cancel_requested"]:
                    raise Cancelled()
            changed = con.execute(
                f"UPDATE jobs SET {parts} WHERE {where}", [*values.values(), job_id]
            ).rowcount
        if worker_terminal and not changed:
            return
        if "status" in values:
            event(
                "job_state",
                job_id=job_id,
                status=values["status"],
                stage=values.get("phase_code"),
            )
        elif "progress_percent" in values:
            event(
                "job_progress",
                job_id=job_id,
                stage=values.get("phase_code"),
                progress_percent=values["progress_percent"],
            )

    def set_report_name(self, job_id, name):
        """Remember a report download name computed for an older job."""
        with self.connect() as con:
            con.execute(
                "UPDATE jobs SET report_name=? WHERE id=? AND report_name IS NULL",
                (name, job_id),
            )

    def complete_report(self, job_id, run_id):
        """Commit job, saving step and attempt success after a synced report install."""
        with self.connect(durable=True) as con:
            con.execute("BEGIN IMMEDIATE")
            report = self._complete_report(con, job_id, run_id)
            if report is None:
                raise RuntimeError("The published report could not be verified.")
        self._log_report_completion(report)

    def resolve_report_failure(
        self, job_id, after_attempt_id, *, cancelled=False, defer=False
    ):
        """Settle this worker's pending publication, or leave it for startup after an error."""
        query = """SELECT p.*, j.status AS job_status, j.cancel_requested FROM jobs j
            LEFT JOIN report_publications p ON p.job_id=j.id AND p.run_id>?
                AND p.run_id=(SELECT MAX(id) FROM job_runs WHERE job_id=j.id)
            WHERE j.id=?"""
        args = (after_attempt_id, job_id)
        # Ordinary processing failures do not need a durable write transaction.
        with self.connect() as con:
            report = con.execute(query, args).fetchone()
        if (
            report is None
            or report["job_status"] != "running"
            or report["run_id"] is None
        ):
            return report is not None and report["job_status"] == "done"
        run_id = report["run_id"]
        source = None
        if not (cancelled or defer or report["cancel_requested"]):
            source = self._verify_recovery_source(job_id, run_id)
        completed = None
        with self.connect(durable=True) as con:
            con.execute("BEGIN IMMEDIATE")
            report = con.execute(query, args).fetchone()
            if (
                report is None
                or report["job_status"] != "running"
                or report["run_id"] is None
            ):
                return report is not None and report["job_status"] == "done"
            if report["run_id"] != run_id:
                return False
            if cancelled or report["cancel_requested"]:
                self._abandon_report(con, report, "cancelled")
            elif defer:
                con.execute(
                    "UPDATE jobs SET phase_code=?, stage='Report recovery required', updated_at=? WHERE id=?",
                    (REPORT_RECOVERY_REQUIRED, utcnow(), job_id),
                )
            else:
                try:
                    completed = self._complete_report(
                        con, job_id, run_id, recovery=True, source=source
                    )
                except _ReportPublicationRejected as exc:
                    self._abandon_report(
                        con, exc.report, "failed", source_rejected=exc.source_rejected
                    )
                else:
                    if completed is None:
                        self._abandon_report(con, report, "failed")
        if completed is not None:
            self._log_report_completion(completed)
        return True

    def _abandon_report(self, con, report, status, *, source_rejected=False):
        """Close a cancelled or definitively unrecoverable intent without touching files."""
        cancelled = status == "cancelled"
        invalid_field = report_publication_metadata_error(report)
        if cancelled:
            code, job_code, message = "cancelled", "cancelled", ""
        elif source_rejected:
            code = job_code = "source_changed"
            message = "The source PDF could not be verified. Start a new analysis."
        else:
            code, job_code = "report_save_failed", "analysis_failed"
            message = (
                "The report's saved publication metadata is invalid."
                if invalid_field is not None
                else "The report could not be saved."
            )
        job_id, run_id = report["job_id"], report["run_id"]
        finished = now()
        metrics = {"error_code": code}
        if invalid_field is None:
            metrics.update(
                duration_ms=report["step_duration_ms"], duration_source="application"
            )
        con.execute(
            "UPDATE job_steps SET status=?, finished_at=?, metrics=? "
            "WHERE id=? AND job_id=? AND run_id=? AND status='running'",
            (status, finished, json.dumps(metrics), report["step_id"], job_id, run_id),
        )
        con.execute(
            "UPDATE job_runs SET status=?, finished_at=?, duration_ms=COALESCE(?,duration_ms), "
            "provenance=COALESCE(?,provenance) "
            "WHERE id=? AND job_id=? AND status='running'",
            (
                status,
                finished,
                report["run_duration_ms"] if invalid_field is None else None,
                report["provenance"] if invalid_field is None else None,
                run_id,
                job_id,
            ),
        )
        job_updated = con.execute(
            "UPDATE jobs SET status=?, phase_code=?, phase_args='{}', stage=?, error=?, "
            "error_code=?, cancel_requested=?, updated_at=? WHERE id=?",
            (
                status,
                status,
                "Cancelled" if cancelled else "Error",
                message,
                job_code,
                int(cancelled),
                utcnow(),
                job_id,
            ),
        ).rowcount
        consumed = con.execute(
            "DELETE FROM report_publications WHERE job_id=? AND run_id=?",
            (job_id, run_id),
        ).rowcount
        if not job_updated == consumed == 1:
            raise RuntimeError("The unfinished publication could not be closed.")
        if invalid_field is not None:
            _log_invalid_publication(report, invalid_field)

    @staticmethod
    def _pending_report(con, job_id, run_id):
        """Read an intent only while the job, attempt, step and revision still own it."""
        # Find the pin by run before testing its ownership or absence.
        return con.execute(
            """SELECT p.*, j.cancel_requested
            FROM report_publications p
            JOIN jobs j ON j.id=p.job_id AND j.status='running'
            JOIN job_runs r ON r.id=p.run_id AND r.job_id=p.job_id
                AND r.status='running' AND r.finished_at IS NULL
            JOIN job_steps s ON s.id=p.step_id AND s.run_id=p.run_id AND s.job_id=p.job_id
                AND s.stage='saving' AND s.step_key='report'
                AND s.status='running' AND s.finished_at IS NULL
            LEFT JOIN job_run_config_revisions pin ON pin.run_id=r.id
            LEFT JOIN job_config_selections sel ON sel.job_id=p.job_id
            WHERE p.job_id=? AND p.run_id=?
                AND p.run_id=(SELECT MAX(id) FROM job_runs WHERE job_id=p.job_id)
                AND (
                    (p.revision=0 AND pin.run_id IS NULL AND sel.job_id IS NULL)
                    OR (p.revision>0 AND pin.job_id=p.job_id
                        AND pin.revision=p.revision AND sel.revision=p.revision)
                )
                AND NOT EXISTS (SELECT 1 FROM job_steps
                    WHERE run_id=p.run_id AND id<>p.step_id AND status NOT IN ('done','reused'))""",
            (job_id, run_id),
        ).fetchone()

    def _publication_config(self, con, report):
        config = self._config_row(con, report["job_id"], report["revision"])
        if config is not None and config["fingerprint"] == report["config_fingerprint"]:
            return self._decode_config(config)
        return None

    def _verify_recovery_source(self, job_id, run_id):
        """Hash the source outside the write transaction against the attempt's snapshot."""
        try:
            with self.connect() as con:
                report = self._pending_report(con, job_id, run_id)
                if (
                    report is None
                    or report["cancel_requested"]
                    or report_publication_metadata_error(report) is not None
                ):
                    return None
                config = self._publication_config(con, report)
            digest = config.get("source_hash") if isinstance(config, dict) else None
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                return None
            directory = self.job_dir(job_id)
        except (LookupError, ProcessingError):
            return None
        state = source_file_state(directory, SOURCE_FILE, digest=digest)
        return (report["config_fingerprint"], state) if state is not None else None

    def _complete_report(self, con, job_id, run_id, *, recovery=False, source=None):
        """Complete only the current attempt's exact report inside the write transaction."""
        report = self._pending_report(con, job_id, run_id)
        if report is None:
            # Invalid identifiers may already have excluded the row from the
            # ownership join. Diagnose them without touching an unowned attempt.
            unowned = con.execute(
                "SELECT * FROM report_publications WHERE job_id=? AND run_id=?",
                (job_id, run_id),
            ).fetchone()
            if (
                unowned is not None
                and (field := report_publication_metadata_error(unowned)) is not None
            ):
                _log_invalid_publication(unowned, field)
            return None
        if report["cancel_requested"]:
            raise Cancelled()
        if report_publication_metadata_error(report) is not None:
            raise _ReportPublicationRejected(report)
        try:
            config = self._publication_config(con, report)
            directory = self.job_dir(job_id)
        except (LookupError, ProcessingError):
            return None
        if config is None:
            return None
        if recovery and (
            source is None
            or report["config_fingerprint"] != source[0]
            or source_file_state(directory, SOURCE_FILE) != source[1]
        ):
            raise _ReportPublicationRejected(report, source_rejected=True)
        if not matches_report_publication(
            directory,
            report["file_identity"],
            report["file_size"],
            report["sha256"],
            recovery=recovery,
            staging_name=report["staging_name"],
        ):
            return None
        if recovery and source_file_state(directory, SOURCE_FILE) != source[1]:
            raise _ReportPublicationRejected(report, source_rejected=True)

        finished = now()
        step_metrics = {
            "duration_ms": report["step_duration_ms"],
            "duration_source": "application",
        }
        step_updated = con.execute(
            "UPDATE job_steps SET status='done', finished_at=?, metrics=? WHERE id=?",
            (finished, json.dumps(step_metrics), report["step_id"]),
        ).rowcount
        run_updated = con.execute(
            "UPDATE job_runs SET status='done', finished_at=?, duration_ms=?, provenance=? WHERE id=?",
            (finished, report["run_duration_ms"], report["provenance"], run_id),
        ).rowcount
        job_updated = con.execute(
            """UPDATE jobs SET status='done', stage='Analysis completed', phase_code='done',
            phase_args='{}', error='', error_code='', progress_percent=100, report_name=?,
            updated_at=? WHERE id=?""",
            (report["report_name"], utcnow(), job_id),
        ).rowcount
        consumed = con.execute(
            "DELETE FROM report_publications WHERE job_id=?", (job_id,)
        ).rowcount
        if not step_updated == run_updated == job_updated == consumed == 1:
            raise RuntimeError("The terminal report state could not be committed.")
        return report

    def _log_report_completion(self, report):
        job_id = report["job_id"]
        event("job_state", job_id=job_id, status="done", stage="done")
        event(
            "step_finished",
            job_id=job_id,
            stage="saving",
            artifact="report",
            status="done",
            duration_ms=report["step_duration_ms"],
        )
        event(
            "job_attempt_finished",
            job_id=job_id,
            attempt_id=report["run_id"],
            status="done",
            duration_ms=round(report["run_duration_ms"], 1),
        )
        event(
            "report_saved",
            job_id=job_id,
            stage="saving",
            filename=report["report_name"],
            bytes=report["file_size"],
        )

    def delete_job(self, job_id):
        """Delete a finished job's records; return None or an error code.

        Return "job_not_found", or "delete_active" while the job is queued,
        running or still recording its last attempt. Files are removed
        separately with remove_files(), only after this commit succeeds.
        Database errors propagate. BEGIN IMMEDIATE serializes this with
        retries and worker claims.
        """
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT status FROM jobs WHERE id=?", (job_id,)
            ).fetchone()
            if row is None:
                return "job_not_found"
            # A completed status can precede the worker's final metrics writes.
            finishing = con.execute(
                "SELECT 1 FROM job_runs WHERE job_id=? AND status='running' LIMIT 1",
                (job_id,),
            ).fetchone()
            if row["status"] not in ("done", "failed", "cancelled") or finishing:
                return "delete_active"
            con.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        self.previews.discard(job_id)
        self._discard_public_config(job_id)
        return None

    # Queue --------------------------------------------------------------------

    def claim_next_job(self):
        """Mark the oldest queued job as running and return its ID, or None."""
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT id FROM jobs WHERE status='queued' ORDER BY created_at, id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            con.execute(
                "UPDATE jobs SET status='running', stage='Starting', updated_at=? WHERE id=?",
                (utcnow(), row["id"]),
            )
        return row["id"]

    def request_cancel(self, job_id):
        """Record a cancellation request and return (outcome, status).

        outcome is "missing", "already_cancelled", "not_active" (done or
        failed), "already_requested", "cancelled" (a queued job, cancelled at
        once) or "requested" (a running job, which stops at its next check).
        status is the job status after the call.
        """
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT status,cancel_requested,phase_code FROM jobs WHERE id=?",
                (job_id,),
            ).fetchone()
            if row is None:
                return "missing", None
            if row["status"] == "cancelled":
                return "already_cancelled", "cancelled"
            if row["status"] not in ("queued", "running"):
                return "not_active", row["status"]
            if row["phase_code"] == REPORT_RECOVERY_REQUIRED:
                report = con.execute(
                    "SELECT * FROM report_publications WHERE job_id=?", (job_id,)
                ).fetchone()
                if report is not None:
                    self._abandon_report(con, report, "cancelled")
                    return "cancelled", "cancelled"
            if row["cancel_requested"]:
                return "already_requested", row["status"]
            queued = row["status"] == "queued"
            con.execute(
                "UPDATE jobs SET cancel_requested=1, status=?, phase_code=?, stage=?, updated_at=? WHERE id=?",
                (
                    "cancelled" if queued else "running",
                    "cancelled" if queued else "cancelling",
                    "Cancelled" if queued else "Cancellation requested",
                    utcnow(),
                    job_id,
                ),
            )
        return ("cancelled", "cancelled") if queued else ("requested", "running")

    def read_cancellation(self, job_id):
        """Read the persisted cancellation request; a deleted job counts as cancelled."""
        with self.connect() as con:
            row = con.execute(
                "SELECT cancel_requested FROM jobs WHERE id=?", (job_id,)
            ).fetchone()
        return not row or bool(row["cancel_requested"])

    def requeue(self, job_id, default_max_attempts, *, config_revision=None):
        """Queue a failed or cancelled job again; return (outcome, previous attempts).

        outcome is "queued", "limit" when the job used all its attempts, or
        "conflict" when the job cannot restart or still has a running attempt.
        Jobs saved before configuration snapshots use default_max_attempts.
        An explicit revision is selected atomically with queueing (0 means the
        original); otherwise the current selection is retained. Only stored
        revisions are accepted.
        """
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            revision = (
                self._selected_revision(con, job_id)
                if config_revision is None
                else config_revision
            )
            config_row = self._config_row(con, job_id, revision)
            maximum = (
                self._decode_config(config_row)["max_attempts"]
                if config_row
                else default_max_attempts
            )
            attempt_state = self._requeue_attempt_state(con, job_id)
            outcome, attempts = self._requeue(con, job_id, maximum, attempt_state)
            if outcome == "queued" and config_revision is not None:
                self._select_revision(con, job_id, revision)
        if outcome == "queued":
            self.previews.discard(job_id)
            if config_revision is not None:
                self._discard_public_config(job_id)
        return outcome, attempts

    def resume(self, job_id, increases, capabilities=None):
        """Validate saved budgets, append/select a revision and queue in one commit.

        Return (outcome, previous attempts, effective configuration, validation
        warnings). Validation warnings are transient; snapshot warnings stay
        historical. No snapshot means configurable resume is unavailable: only
        legacy retry may resolve current defaults. BEGIN IMMEDIATE serializes
        resumes, retries, deletion and worker claims, so a competing request
        cannot append another revision.
        """
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT status FROM jobs WHERE id=?", (job_id,)
            ).fetchone()
            if row is None:
                return "missing", 0, None, []
            if row["status"] not in ("failed", "cancelled"):
                return "conflict", 0, None, []
            attempt_state = self._requeue_attempt_state(con, job_id)
            # Resume checks for a finishing attempt before validating saved budgets.
            if attempt_state["finishing"]:
                return "conflict", 0, None, []
            saved = self._config_row(con, job_id, self._selected_revision(con, job_id))
            if saved is None:
                return "config_missing", 0, None, []
            config, validation_warnings = increase_budgets(
                self._decode_config(saved), increases, capabilities
            )
            outcome, attempts = self._requeue(
                con, job_id, config["max_attempts"], attempt_state
            )
            if outcome != "queued":
                return outcome, attempts, None, []
            revision = self._insert_config_revision(con, job_id, config)
            self._select_revision(con, job_id, revision)
        self.previews.discard(job_id)
        self._discard_public_config(job_id)
        return "queued", attempts, config, validation_warnings

    def _requeue_attempt_state(self, con, job_id):
        """Read attempt eligibility and count together inside the queue transaction."""
        return con.execute(
            "SELECT COUNT(*) AS attempts, COUNT(CASE WHEN status='running' THEN 1 END) AS finishing "
            "FROM job_runs WHERE job_id=?",
            (job_id,),
        ).fetchone()

    def _requeue(self, con, job_id, maximum, attempt_state):
        """Guard and reset the queue using attempt state from the same transaction."""
        attempts = attempt_state["attempts"]
        # Retry has always reported an exhausted attempt budget before a state conflict.
        if attempts >= maximum:
            return "limit", attempts
        if attempt_state["finishing"]:
            return "conflict", attempts
        changed = con.execute(
            """UPDATE jobs SET status='queued', error='', error_code='', stage='Retrying',
            phase_code='queued', phase_args='{}', cancel_requested=0, queued_at=?, updated_at=?
            WHERE id=? AND status IN ('failed','cancelled')""",
            (utcnow(), utcnow(), job_id),
        ).rowcount
        return ("queued" if changed else "conflict"), attempts

    def _select_revision(self, con, job_id, revision):
        """Select a stored revision inside the queue transaction; 0 means original."""
        con.execute("DELETE FROM job_config_selections WHERE job_id=?", (job_id,))
        if revision:
            con.execute(
                "INSERT INTO job_config_selections (job_id, revision) VALUES (?, ?)",
                (job_id, revision),
            )

    # Configuration snapshots and attempts -------------------------------------

    def save_config(self, job_id, config):
        """Save the snapshot of a job created before snapshots existed."""
        with self.connect() as con:
            self._insert_config(con, job_id, config)
        self._discard_public_config(job_id)

    def _insert_config(self, con, job_id, config):
        """Insert a snapshot once, inside the caller's transaction; never replace it."""
        con.execute(
            "INSERT INTO job_configs VALUES (?, ?, ?, ?)",
            (
                job_id,
                json.dumps(config, ensure_ascii=False, allow_nan=False),
                fingerprint(config),
                now(),
            ),
        )

    def save_config_revision(self, job_id, config):
        """Append a distinct, already resolved private snapshot; return its revision.

        Revision 0 is the immutable original. Identical snapshots reuse their
        reference; attempts never copy snapshot JSON. This does not select or
        queue the revision: requeue() does that in its own transaction.
        """
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            return self._insert_config_revision(con, job_id, config)

    def _insert_config_revision(self, con, job_id, config):
        """Append or reuse a verified snapshot inside the caller's transaction."""
        encoded = json.dumps(config, ensure_ascii=False, allow_nan=False)
        checksum = fingerprint(config)
        original = self._config_row(con, job_id, 0)
        if original is None:
            raise LookupError("Job configuration snapshot not found.")
        self._decode_config(original)
        if original["fingerprint"] == checksum:
            return 0
        existing = con.execute(
            "SELECT snapshot, fingerprint, revision FROM job_config_revisions "
            "WHERE job_id=? AND fingerprint=?",
            (job_id, checksum),
        ).fetchone()
        if existing is not None:
            self._decode_config(existing)
            return existing["revision"]
        revision = con.execute(
            "SELECT COALESCE(MAX(revision), 0) + 1 FROM job_config_revisions WHERE job_id=?",
            (job_id,),
        ).fetchone()[0]
        con.execute(
            "INSERT INTO job_config_revisions "
            "(job_id, revision, snapshot, fingerprint, created_at) VALUES (?, ?, ?, ?, ?)",
            (job_id, revision, encoded, checksum, now()),
        )
        return revision

    def _selected_revision(self, con, job_id):
        """Return the durable selection; absence always means the original."""
        row = con.execute(
            "SELECT revision FROM job_config_selections WHERE job_id=?", (job_id,)
        ).fetchone()
        return row["revision"] if row else 0

    @staticmethod
    def _config_row(con, job_id, revision):
        """Look up only this job's snapshot, with 0 reserved for the original."""
        if type(revision) is not int or revision < 0:
            raise ValueError("Invalid job configuration revision.")
        if revision == 0:
            return con.execute(
                "SELECT snapshot, fingerprint FROM job_configs WHERE job_id=?",
                (job_id,),
            ).fetchone()
        row = con.execute(
            "SELECT snapshot, fingerprint FROM job_config_revisions WHERE job_id=? AND revision=?",
            (job_id, revision),
        ).fetchone()
        if row is None:
            raise LookupError("Job configuration revision not found.")
        return row

    def _decode_config(self, row):
        """Verify private snapshot contents without exposing them in error text."""
        try:
            config = json.loads(row["snapshot"])
            if fingerprint(config) == row["fingerprint"]:
                return config
        except (ValueError, TypeError):
            pass
        raise ProcessingError(
            "config_integrity",
            "Stored job configuration failed its integrity check.",
        )

    def load_config(self, job_id, *, revision=None):
        """Read and verify the selected snapshot, or an explicit immutable revision.

        revision=0 reads the original; no snapshot still returns None for legacy
        jobs. Selection survives restarts and is only changed by explicit requeue.
        """
        with self.connect() as con:
            if revision is None:
                revision = self._selected_revision(con, job_id)
            row = self._config_row(con, job_id, revision)
        if row is None:
            return None
        return self._decode_config(row)

    def load_attempt_config(self, job_id, run_id):
        """Verify the snapshot pinned to an attempt, including historical originals."""
        with self.connect() as con:
            run = con.execute(
                "SELECT COALESCE(config.revision, 0) AS revision FROM job_runs AS run "
                "LEFT JOIN job_run_config_revisions AS config ON config.run_id=run.id "
                "WHERE run.job_id=? AND run.id=?",
                (job_id, run_id),
            ).fetchone()
            if run is None:
                raise LookupError("Job attempt not found.")
            row = self._config_row(con, job_id, run["revision"])
        return None if row is None else self._decode_config(row)

    def load_artifact_history(
        self, job_id: str, *, revision: int, limit: int = MAX_ARTIFACT_REVISIONS
    ) -> ArtifactHistory:
        """Verify this job's original, target and at most limit older snapshots.

        Read them in one transaction, newest first, using the revision primary
        key rather than scanning directories or loading the entire history.
        Revision 0 consumes a slot when it fits; never search beyond the bound.
        A corrupt stored snapshot raises config_integrity, as load_config does.
        Selection is irrelevant: the caller must pin the intended revision.
        """
        if type(limit) is not int or not 1 <= limit <= MAX_ARTIFACT_REVISIONS:
            raise ValueError("Invalid artifact revision lookup limit.")
        with self.connect() as con:
            con.execute("BEGIN")
            original = self._config_row(con, job_id, 0)
            current = self._config_row(con, job_id, revision)
            if original is None or current is None:
                raise LookupError("Job configuration snapshot not found.")
            rows = con.execute(
                "SELECT revision, snapshot, fingerprint FROM job_config_revisions "
                "WHERE job_id=? AND revision<? ORDER BY revision DESC LIMIT ?",
                (job_id, revision, limit),
            ).fetchall()

        def decode(row, number) -> ConfigurationRevision:
            snapshot = self._decode_config(row)
            if not isinstance(snapshot, dict):
                raise ProcessingError(
                    "config_integrity",
                    "Stored job configuration failed its integrity check.",
                )
            return {
                "revision": number,
                "fingerprint": row["fingerprint"],
                "snapshot": snapshot,
            }

        first = decode(original, 0)
        previous = [decode(row, row["revision"]) for row in rows]
        if revision > 0 and len(previous) < limit:
            previous.append(first)
        return {
            "original": first["snapshot"],
            "current": decode(current, revision),
            "previous": previous,
        }

    def attempt_count(self, job_id):
        """Return how many attempts were started for job_id."""
        with self.connect() as con:
            return con.execute(
                "SELECT COUNT(*) FROM job_runs WHERE job_id=?", (job_id,)
            ).fetchone()[0]

    def start_attempt(self, job_id, queued_at):
        """Record an attempt with its selected configuration and return its Recorder."""
        return Recorder(self.connect, job_id, queued_at)

    def metrics(self, job_id, limit=200, before=None):
        """Return the job's attempts and a page of its step measurements (see metrics())."""
        return metrics(self.connect, job_id, limit, before)


class Recorder:
    """Persist bounded step summaries, including unsuccessful generation attempts."""

    def __init__(self, connect, job_id, queued_at):
        self.connect, self.job_id = connect, job_id
        self.started = time.monotonic()
        try:
            queue_ms = max(
                0,
                (datetime.now(UTC) - datetime.fromisoformat(queued_at)).total_seconds()
                * 1000,
            )
        except (ValueError, TypeError):
            queue_ms = None
        with connect() as con:
            self.run_id = con.execute(
                "INSERT INTO job_runs (job_id, started_at, status, queue_ms) VALUES (?, ?, 'running', ?)",
                (job_id, now(), queue_ms),
            ).lastrowid
            con.execute(
                "INSERT INTO job_run_config_revisions (run_id, job_id, revision) "
                "SELECT ?, job_id, revision FROM job_config_selections WHERE job_id=?",
                (self.run_id, job_id),
            )
            reference = con.execute(
                "SELECT revision FROM job_run_config_revisions WHERE run_id=?",
                (self.run_id,),
            ).fetchone()
            self.config_revision = reference["revision"] if reference else 0
        event(
            "job_attempt_started",
            job_id=job_id,
            attempt_id=self.run_id,
            queue_ms=queue_ms,
        )
        self.steps = {}

    def provenance(self, value):
        """Store sanitized backend observations separately from immutable options."""
        with self.connect() as con:
            con.execute(
                "UPDATE job_runs SET provenance=? WHERE id=?",
                (json.dumps(value), self.run_id),
            )

    def start(self, stage, key):
        """Record a step before doing work so crashes remain diagnosable."""
        with self.connect() as con:
            identifier = con.execute(
                "INSERT INTO job_steps (run_id,job_id,stage,step_key,started_at,status) VALUES (?,?,?,?,?,'running')",
                (self.run_id, self.job_id, stage, key, now()),
            ).lastrowid
        self.steps[identifier] = (stage, key)
        event(
            "step_started",
            job_id=self.job_id,
            stage=stage,
            artifact=key,
            status="running",
        )
        return identifier, time.monotonic()

    def end(self, handle, status, metrics=None):
        """Finish one step, using a monotonic clock for its application duration."""
        identifier, started = handle
        values = dict(metrics or {})
        values["duration_ms"] = round((time.monotonic() - started) * 1000, 3)
        values["duration_source"] = "application"
        with self.connect() as con:
            con.execute(
                "UPDATE job_steps SET finished_at=?, status=?, metrics=? WHERE id=?",
                (now(), status, json.dumps(values, allow_nan=False), identifier),
            )
        stage, key = self.steps.pop(identifier, ("unknown", "unknown"))
        counts = {
            name: values[name]
            for name in (
                "prompt_tokens",
                "output_tokens",
                "finish_reason",
                "error_code",
            )
            if name in values
        }
        event(
            "step_finished",
            job_id=self.job_id,
            stage=stage,
            artifact=key,
            status=status,
            duration_ms=values["duration_ms"],
            **counts,
        )

    def prepare_report(
        self, handle, *, name, digest, staged, staging_name, config_hash, provenance
    ):
        """Durably record the exact staged report and terminal measurements."""
        step_id, step_started = handle
        current = time.monotonic()
        with self.connect(durable=True) as con:
            con.execute(
                """INSERT INTO report_publications (
                    job_id, run_id, step_id, revision, config_fingerprint, report_name,
                    file_identity, file_size, sha256, provenance, step_duration_ms, run_duration_ms,
                    staging_name
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    self.job_id,
                    self.run_id,
                    step_id,
                    self.config_revision,
                    config_hash,
                    name,
                    report_file_identity(staged),
                    staged.st_size,
                    digest,
                    json.dumps(provenance, allow_nan=False),
                    round((current - step_started) * 1000, 3),
                    (current - self.started) * 1000,
                    staging_name,
                ),
            )

    def has_report_intent(self, staging_name):
        """Resolve staging ownership if prepare exits without reporting success."""
        with self.connect() as con:
            return (
                con.execute(
                    "SELECT 1 FROM report_publications WHERE job_id=? AND run_id=? AND staging_name=?",
                    (self.job_id, self.run_id, staging_name),
                ).fetchone()
                is not None
            )

    def finish(self, status):
        """Close an attempt without conflating its duration with queue waiting."""
        with self.connect() as con:
            con.execute(
                "UPDATE job_runs SET finished_at=?,status=?,duration_ms=? WHERE id=?",
                (now(), status, (time.monotonic() - self.started) * 1000, self.run_id),
            )
        event(
            "job_attempt_finished",
            job_id=self.job_id,
            attempt_id=self.run_id,
            status=status,
            duration_ms=round((time.monotonic() - self.started) * 1000, 1),
        )


def metrics(connect, job_id, limit=200, before=None):
    """Return a job's measurements: they never contain document text or model output.

    The result holds the latest 100 attempts, the newest ``limit`` steps whose
    ID is below ``before``, step totals, and ``next_before`` to request the
    following page.
    """
    with connect() as con:
        # A report can commit between queries. Read its run and steps together.
        con.execute("BEGIN")
        runs = [
            dict(row)
            for row in con.execute(
                "SELECT * FROM job_runs WHERE job_id=? ORDER BY id DESC LIMIT 100",
                (job_id,),
            )
        ]
        rows = con.execute(
            "SELECT * FROM job_steps WHERE job_id=? AND id<? ORDER BY id DESC LIMIT ?",
            (job_id, before or 2**63 - 1, limit + 1),
        ).fetchall()
        totals = dict(
            con.execute(
                """SELECT COUNT(*) AS steps,
            SUM(CASE WHEN status='reused' THEN 1 ELSE 0 END) AS reused_steps,
            SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed_steps
            FROM job_steps WHERE job_id=?""",
                (job_id,),
            ).fetchone()
        )
    for run in runs:
        run["provenance"] = json.loads(run["provenance"])
    steps = []
    for row in rows[:limit]:
        step = dict(row)
        step["metrics"] = json.loads(step["metrics"])
        steps.append(step)
    return {
        "runs": runs,
        "steps": steps,
        "summary": totals,
        "next_before": steps[-1]["id"] if len(rows) > limit else None,
    }
