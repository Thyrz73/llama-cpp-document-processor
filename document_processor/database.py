"""Open the SQLite database and upgrade its schema with numbered migrations.

Each migration upgrades the schema by one version, runs in its own
transaction and is recorded in the schema_migrations table, so it runs once
per database. To change the schema, append a new function to MIGRATIONS and
never edit a released one. Migrations only add tables, columns and indexes:
existing rows are never rewritten.

Databases created before version tracking may already contain part of the
schema, so every migration must also be safe to run on such a database
(CREATE ... IF NOT EXISTS, add a column only when it is missing).

Startup uses short-lived connections (connect). The running application keeps
one connection per thread (ThreadConnections).
"""

import logging
import sqlite3
import threading
from contextlib import contextmanager, suppress
from datetime import UTC, datetime

from .observability import event

CHECKPOINT_TIMEOUT_MS = 1000


class SchemaVersionError(RuntimeError):
    """The database was upgraded by a newer version of the application."""


class _Connection(sqlite3.Connection):
    """A connection that closes itself when it is dropped.

    A thread's connection lives as long as the thread, and the threads of the
    web server cannot close theirs. Python 3.13 and later warn about a
    connection that was never closed explicitly.
    """

    def __del__(self):
        # Avoid a new context-manager dependency during interpreter teardown.
        try:  # noqa: SIM105
            self.close()
        except Exception:
            pass  # dropped by another thread than the one that opened it: SQLite still frees it


def _open(path):
    """Open a connection: dictionary-like rows (sqlite3.Row), foreign keys, a 20 second wait for locks.

    In WAL mode (see initialize) synchronous=NORMAL lets a commit return
    without waiting for the disk. A power failure can then undo the latest
    commits but never corrupts the database. Without WAL, the database keeps
    SQLite's default, which is the only safe setting there.
    """
    con = sqlite3.connect(path, timeout=20, factory=_Connection)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=20000")
    con.execute("PRAGMA foreign_keys=ON")
    if con.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
        con.execute("PRAGMA synchronous=NORMAL")
    return con


@contextmanager
def connect(path):
    """Yield a short-lived connection whose transaction commits on success, rolls back on error.

    A locked database is retried for up to 20 seconds, and the connection is
    always closed afterward.
    """
    con = _open(path)
    try:
        with con:
            yield con
    finally:
        con.close()


def _raise_synchronous(con):
    """Set the minimum durable policy before BEGIN and return the setting to restore."""
    mode = con.execute("PRAGMA journal_mode").fetchone()[0]
    previous = con.execute("PRAGMA synchronous").fetchone()[0]
    if mode == "wal":
        minimum = 2  # FULL
    elif mode in ("delete", "truncate", "persist"):
        # FULL alone may lose the last commit in DELETE mode. EXTRA syncs the
        # directory after unlinking the rollback journal.
        minimum = 3  # EXTRA
    else:
        raise sqlite3.OperationalError(
            "Durable report publication needs a disk journal."
        )
    if previous >= minimum:
        return None
    con.execute(f"PRAGMA synchronous={minimum}")
    return previous


class ThreadConnections:
    """Give each thread its own connection to the database and keep it open between uses.

    Opening a connection for every query cost far more than the query: it
    created and deleted the -wal and -shm files, because closing the last
    connection of a WAL database folds the log into it, and every commit
    waited for the disk. The application has few threads (the web threads and
    the worker), so each one opens its connection on first use. A connection
    never leaves its thread, so no lock is needed.
    """

    def __init__(self, path):
        self.path = path
        self._local = threading.local()

    @contextmanager
    def transaction(self, *, durable=False):
        """Yield this thread's connection; commit on success, roll back on error.

        It works like connect(), except that the connection stays open. Blocks
        cannot be nested: the inner one would commit the work of the outer
        one. After a SQLite error the connection is closed and replaced at the
        next use, as every use of connect() starts from a fresh one.
        A durable transaction raises synchronous only for that block.
        """
        local = self._local
        if getattr(local, "busy", False):
            raise RuntimeError("Database transactions cannot be nested.")
        con = getattr(local, "connection", None)
        if con is None:
            con = local.connection = _open(self.path)
        local.busy = True
        previous_sync = None
        try:
            if durable:
                previous_sync = _raise_synchronous(con)
            with con:
                yield con
        except sqlite3.Error:
            local.connection = None
            with suppress(sqlite3.Error):
                con.close()
            raise
        finally:
            try:
                if previous_sync is not None and local.connection is con:
                    try:
                        con.execute(f"PRAGMA synchronous={previous_sync}")
                    except sqlite3.Error as exc:
                        # Commit or rollback already ran. Retire this connection
                        # without changing the outcome of that transaction.
                        local.connection = None
                        with suppress(sqlite3.Error):
                            con.close()
                        event(
                            "sqlite_policy_restore_failed",
                            logging.WARNING,
                            error_type=type(exc).__name__,
                        )
            finally:
                local.busy = False

    def close(self, *, checkpoint=True):
        """Close this thread's connection, optionally attempting a bounded checkpoint.

        Other threads keep their own connections. A busy or failed checkpoint
        leaves committed changes recoverable through the WAL; it is never a
        promise that the database file alone is a complete backup. The worker
        skips this attempt and lets the main thread checkpoint after joining it.
        """
        if getattr(self._local, "busy", False):
            raise RuntimeError(
                "Cannot close a connection during a database transaction."
            )
        con, self._local.connection = getattr(self._local, "connection", None), None
        if con is None:
            return
        try:
            if checkpoint:
                con.execute(f"PRAGMA busy_timeout={CHECKPOINT_TIMEOUT_MS}")
                row = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if row is None:
                    event(
                        "sqlite_checkpoint_incomplete",
                        logging.WARNING,
                        status="unavailable",
                    )
                else:
                    busy, frames, copied = row
                    if busy or frames != copied:
                        event(
                            "sqlite_checkpoint_incomplete",
                            logging.WARNING,
                            status="busy" if busy else "incomplete",
                            busy=busy,
                            wal_frames=frames,
                            checkpointed_frames=copied,
                        )
                    else:
                        event(
                            "sqlite_checkpoint",
                            logging.DEBUG,
                            status="not_wal" if frames == -1 else "complete",
                            wal_frames=frames,
                            checkpointed_frames=copied,
                        )
        except sqlite3.Error as exc:
            event(
                "sqlite_checkpoint_failed",
                logging.WARNING,
                error_type=type(exc).__name__,
            )
        finally:
            con.close()


def _add_columns(con, table, columns):
    """Add each missing column; columns maps names to SQL declarations."""
    existing = {row["name"] for row in con.execute(f"PRAGMA table_info({table})")}
    for name, declaration in columns.items():
        if name not in existing:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
            event("sqlite_migration", column=name, status="applied")


def _create_jobs(con):
    """Version 1: the jobs table, with the progress column added later to the first release."""
    con.execute("""CREATE TABLE IF NOT EXISTS jobs (
      id TEXT PRIMARY KEY, filename TEXT NOT NULL, question TEXT NOT NULL,
      status TEXT NOT NULL, stage TEXT NOT NULL DEFAULT '',
      pages INTEGER DEFAULT 0, total_chunks INTEGER DEFAULT 0, done_chunks INTEGER DEFAULT 0,
      error TEXT DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
      progress_percent INTEGER NOT NULL DEFAULT 0
    )""")
    _add_columns(con, "jobs", {"progress_percent": "INTEGER NOT NULL DEFAULT 0"})


def _add_configurations_and_measurements(con):
    """Version 2: phases, cancellation, configuration snapshots, attempts and steps."""
    _add_columns(
        con,
        "jobs",
        {
            "phase_code": "TEXT NOT NULL DEFAULT ''",
            "phase_args": "TEXT NOT NULL DEFAULT '{}'",
            "error_code": "TEXT NOT NULL DEFAULT ''",
            "cancel_requested": "INTEGER NOT NULL DEFAULT 0",
            "queued_at": "TEXT",
        },
    )
    con.execute("""CREATE TABLE IF NOT EXISTS job_configs (
        job_id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
        snapshot TEXT NOT NULL, fingerprint TEXT NOT NULL, created_at TEXT NOT NULL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS job_runs (
        id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
        started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL,
        duration_ms REAL, queue_ms REAL, provenance TEXT NOT NULL DEFAULT '{}')""")
    con.execute("""CREATE TABLE IF NOT EXISTS job_steps (
        id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES job_runs(id) ON DELETE CASCADE,
        job_id TEXT NOT NULL, stage TEXT NOT NULL, step_key TEXT NOT NULL,
        started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL,
        metrics TEXT NOT NULL DEFAULT '{}')""")
    con.execute("CREATE INDEX IF NOT EXISTS job_runs_by_job ON job_runs(job_id, id)")
    con.execute("CREATE INDEX IF NOT EXISTS job_steps_by_job ON job_steps(job_id, id)")


def _add_report_names_and_prompt_origin(con):
    """Version 3: descriptive report names and whether the request was customized."""
    _add_columns(con, "jobs", {"report_name": "TEXT", "question_custom": "INTEGER"})


def _index_job_order_and_status(con):
    """Version 4: avoid sorting history/queue reads and scanning for active jobs."""
    # SQLite can scan this ascending index backwards for newest-first history.
    con.execute("CREATE INDEX IF NOT EXISTS jobs_by_created ON jobs(created_at, id)")
    # The status prefix also covers the global active-job lookup; no status-only index.
    con.execute(
        "CREATE INDEX IF NOT EXISTS jobs_by_status_created ON jobs(status, created_at, id)"
    )


def _add_configuration_revisions(con):
    """Version 5: immutable revisions, queue selection and per-attempt references.

    Absence of a selection/reference means the original job_configs snapshot.
    Neither originals nor historical attempts need copying or backfilling.
    """
    con.execute("""CREATE TABLE IF NOT EXISTS job_config_revisions (
        job_id TEXT NOT NULL REFERENCES job_configs(job_id) ON DELETE CASCADE,
        revision INTEGER NOT NULL CHECK (revision > 0),
        snapshot TEXT NOT NULL, fingerprint TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY (job_id, revision), UNIQUE (job_id, fingerprint))""")
    con.execute("""CREATE TABLE IF NOT EXISTS job_config_selections (
        job_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
        FOREIGN KEY (job_id, revision)
            REFERENCES job_config_revisions(job_id, revision) ON DELETE CASCADE)""")
    # Required by the composite FK: an attempt can only reference its own job's revision.
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS job_runs_identity ON job_runs(job_id, id)"
    )
    con.execute("""CREATE TABLE IF NOT EXISTS job_run_config_revisions (
        run_id INTEGER PRIMARY KEY, job_id TEXT NOT NULL, revision INTEGER NOT NULL,
        FOREIGN KEY (job_id, run_id) REFERENCES job_runs(job_id, id) ON DELETE CASCADE,
        FOREIGN KEY (job_id, revision)
            REFERENCES job_config_revisions(job_id, revision))""")


def _index_attempt_configuration_references(con):
    """Version 6: index child references checked when deleting configuration revisions."""
    con.execute(
        "CREATE INDEX IF NOT EXISTS job_run_config_revisions_by_revision "
        "ON job_run_config_revisions(job_id, revision)"
    )


def _index_step_run_references(con):
    """Version 7: find a run's steps by child key during cascading deletion."""
    con.execute("CREATE INDEX IF NOT EXISTS job_steps_by_run ON job_steps(run_id)")


def _add_report_publications(con):
    """Version 8: record the exact publication that can finish a running attempt."""
    con.execute("""CREATE TABLE IF NOT EXISTS report_publications (
        job_id TEXT PRIMARY KEY NOT NULL,
        run_id INTEGER NOT NULL,
        step_id INTEGER NOT NULL UNIQUE REFERENCES job_steps(id) ON DELETE CASCADE,
        revision INTEGER NOT NULL CHECK (revision >= 0),
        config_fingerprint TEXT NOT NULL,
        report_name TEXT NOT NULL,
        file_identity TEXT NOT NULL,
        file_size INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        provenance TEXT NOT NULL,
        step_duration_ms REAL NOT NULL,
        run_duration_ms REAL NOT NULL,
        FOREIGN KEY (job_id, run_id) REFERENCES job_runs(job_id, id) ON DELETE CASCADE
    )""")


def _add_report_staging_name(con):
    """Version 9: retain the exact private basename for recovery before rename."""
    _add_columns(con, "report_publications", {"staging_name": "TEXT"})


# Ordered (version, migration) pairs. Append only; never edit a released migration.
MIGRATIONS = (
    (1, _create_jobs),
    (2, _add_configurations_and_measurements),
    (3, _add_report_names_and_prompt_origin),
    (4, _index_job_order_and_status),
    (5, _add_configuration_revisions),
    (6, _index_attempt_configuration_references),
    (7, _index_step_run_references),
    (8, _add_report_publications),
    (9, _add_report_staging_name),
)


def initialize(path):
    """Apply, in order, every migration this database has not recorded yet.

    Raise SchemaVersionError when the database was upgraded by a newer
    version of the application, instead of running with an unknown schema.
    """
    with connect(path) as con:
        event("sqlite_initializing", status="connected")
        # WAL lets the web threads read while the worker writes.
        mode = con.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if mode != "wal":
            # Some file systems cannot share the memory WAL needs; see _open for what changes.
            event("sqlite_wal_unavailable", logging.WARNING, journal_mode=mode)
        con.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        applied = {
            row["version"]
            for row in con.execute("SELECT version FROM schema_migrations")
        }
    latest = MIGRATIONS[-1][0]
    if applied and max(applied) > latest:
        raise SchemaVersionError(
            f"The database uses schema version {max(applied)}, newer than this application "
            f"supports ({latest}). Update the application or restore a matching backup."
        )
    for version, migrate in MIGRATIONS:
        if version in applied:
            continue
        with connect(path) as con:
            # One transaction per migration: a failure leaves the previous version intact.
            con.execute("BEGIN IMMEDIATE")
            migrate(con)
            con.execute(
                "INSERT INTO schema_migrations VALUES (?, ?)",
                (
                    version,
                    datetime.now(UTC).isoformat(timespec="milliseconds"),
                ),
            )
        event("schema_migrated", version=version, status="applied")
