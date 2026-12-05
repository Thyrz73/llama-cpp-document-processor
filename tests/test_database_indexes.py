"""Migration and actual JobStore query plans, using disposable synthetic history."""

import json
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from document_processor import database
from document_processor.config import fingerprint
from document_processor.jobs import REPORT_FILE, JobStore

INDEXES = {
    "jobs_by_created": ("created_at", "id"),
    "jobs_by_status_created": ("status", "created_at", "id"),
}
JOB_TABLES = (
    "jobs",
    "job_configs",
    "job_runs",
    "job_steps",
    "job_config_revisions",
    "job_config_selections",
    "job_run_config_revisions",
)


def populate(store, count, *, steps_per_run=2):
    """Create deterministic ties and old active jobs at the end of physical insertion order."""
    base = datetime(2026, 1, 1, tzinfo=UTC)
    config = {
        "profile": "low",
        "max_attempts": 3,
        "system_prompt": "Synthetic private prompt",
    }
    configs, rows, runs, steps = [], [], [], []
    for number in range(1, count + 1):
        identifier = f"{number:032x}"
        status = (
            "queued"
            if number >= count - 1
            else "running"
            if number == count - 2
            else "done"
        )
        created = (
            "2000-01-01T00:00:00+00:00"
            if status != "done"
            else (base + timedelta(seconds=number // 2)).isoformat()
        )
        rows.append((identifier, "example.pdf", "Analyze", status, created, created))
        configs.append((identifier, json.dumps(config), fingerprint(config), created))
        for attempt in range(2):
            run_id = (number - 1) * 2 + attempt + 1
            runs.append((run_id, identifier, created))
            for offset in range(steps_per_run):
                steps.append((run_id, identifier, f"analysis_{offset:04d}.md", created))
    with store.connect() as con:
        con.executemany(
            "INSERT INTO jobs (id,filename,question,status,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            rows,
        )
        con.executemany("INSERT INTO job_configs VALUES (?,?,?,?)", configs)
        con.executemany(
            "INSERT INTO job_runs (id,job_id,started_at,status) VALUES (?,?,?,'done')",
            runs,
        )
        con.executemany(
            "INSERT INTO job_steps (run_id,job_id,stage,step_key,started_at,status) "
            "VALUES (?,?,'section',?,?,'done')",
            steps,
        )


def capture_queries(store):
    """Capture SQL from the real methods, including transaction and deletion guards."""
    statements = []
    with store.connect() as con:
        con.set_trace_callback(statements.append)
    try:
        store.list_jobs(100)
        store.get_job(f"{1:032x}")
        store.metrics(f"{1:032x}")
        store.claim_next_job()
        store.delete_job(f"{2:032x}")
    finally:
        with store.connect() as con:
            con.set_trace_callback(None)
    return statements


def plans(store, statements):
    # Compile each before/after plan on the current schema, without cached EXPLAIN statements.
    with database.connect(store.db_path) as con:
        return {
            sql: [row["detail"] for row in con.execute("EXPLAIN QUERY PLAN " + sql)]
            for sql in dict.fromkeys(statements)
            if sql.startswith(("SELECT", "DELETE FROM jobs"))
        }


class JobIndexTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = JobStore(self.root)
        self.addCleanup(self.store.close)
        # Isolate v4's indexes while retaining later schema used by current JobStore.
        without_indexes = tuple(item for item in database.MIGRATIONS if item[0] != 4)
        with patch.object(database, "MIGRATIONS", without_indexes):
            database.initialize(self.store.db_path)

    def contents(self):
        with self.store.connect() as con:
            return {
                table: [
                    tuple(row)
                    for row in con.execute(f"SELECT * FROM {table} ORDER BY 1")
                ]
                for table in ("jobs", "job_configs", "job_runs", "job_steps")
            }

    def test_upgrade_is_idempotent_and_preserves_every_historical_row_and_file(self):
        populate(self.store, 100)
        report = self.root / "jobs" / f"{1:032x}" / "previous_reports" / "retained.md"
        report.parent.mkdir(parents=True)
        report.write_bytes(b"Historical report")
        before = self.contents()
        database.initialize(self.store.db_path)
        database.initialize(self.store.db_path)
        with self.store.connect() as con:
            # Even a database with pre-existing indexes but no v4 record upgrades safely.
            con.execute("DELETE FROM schema_migrations WHERE version=4")
        database.initialize(self.store.db_path)
        self.assertEqual(self.contents(), before)
        self.assertEqual(report.read_bytes(), b"Historical report")
        with self.store.connect() as con:
            self.assertEqual(
                [
                    row[0]
                    for row in con.execute(
                        "SELECT version FROM schema_migrations ORDER BY version"
                    )
                ],
                [version for version, _ in database.MIGRATIONS],
            )
            for index, columns in INDEXES.items():
                self.assertEqual(
                    tuple(
                        row["name"]
                        for row in con.execute(f"PRAGMA index_info({index})")
                    ),
                    columns,
                )
            self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(con.execute("PRAGMA synchronous").fetchone()[0], 1)
            self.assertEqual(con.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_failed_index_migration_rolls_back_both_index_and_version(self):
        populate(self.store, 100)
        before = self.contents()

        def broken(con):
            con.execute("CREATE INDEX jobs_by_created ON jobs(created_at, id)")
            raise sqlite3.OperationalError("Simulated index migration failure")

        with (
            patch.object(
                database,
                "MIGRATIONS",
                tuple(
                    (version, broken if version == 4 else migrate)
                    for version, migrate in database.MIGRATIONS
                ),
            ),
            self.assertRaises(sqlite3.OperationalError),
        ):
            database.initialize(self.store.db_path)
        with self.store.connect() as con:
            self.assertNotIn(
                "jobs_by_created",
                {row["name"] for row in con.execute("PRAGMA index_list(jobs)")},
            )
            self.assertEqual(
                con.execute(
                    "SELECT COUNT(*) FROM schema_migrations WHERE version=4"
                ).fetchone()[0],
                0,
            )
        self.assertEqual(self.contents(), before)
        database.initialize(self.store.db_path)
        self.assertEqual(self.contents(), before)

    def test_actual_query_plans_use_only_the_justified_new_indexes(self):
        populate(self.store, 1000)
        statements = capture_queries(self.store)
        before = plans(self.store, statements)
        database.initialize(self.store.db_path)
        after = plans(self.store, statements)
        for sql in before:
            details = " ".join(after[sql])
            if sql.startswith("SELECT jobs.*"):
                self.assertIn("USE TEMP B-TREE", " ".join(before[sql]))
                self.assertIn("jobs_by_created", details)
                self.assertNotIn("USE TEMP B-TREE", details)
            elif "status='queued' ORDER BY" in sql:
                self.assertIn("USE TEMP B-TREE", " ".join(before[sql]))
                self.assertIn("jobs_by_status_created", details)
                self.assertNotIn("USE TEMP B-TREE", details)
            elif "SELECT EXISTS" in sql:
                self.assertIn("jobs_by_status_created", details)
            elif "FROM job_runs" in sql:
                # Both cover (job_id, id); v5 adds uniqueness for revision ownership FKs.
                self.assertRegex(details, r"job_runs_(by_job|identity)")
            elif "FROM job_steps" in sql:
                self.assertIn("job_steps_by_job", details)
            elif sql.startswith(
                (
                    "SELECT * FROM jobs WHERE id=",
                    "SELECT status FROM jobs WHERE id=",
                    "DELETE FROM jobs",
                )
            ):
                self.assertIn("sqlite_autoindex_jobs_1", details)
        with self.store.connect() as con:
            added = {row["name"] for row in con.execute("PRAGMA index_list(jobs)")} - {
                "sqlite_autoindex_jobs_1"
            }
        self.assertEqual(added, set(INDEXES))
        self.assertIn("BEGIN IMMEDIATE", statements)

    def test_history_ties_active_flag_claim_order_and_metrics_are_unchanged(self):
        populate(self.store, 1000)
        before = self.store.list_jobs(100)
        point = self.store.get_job(f"{1:032x}")
        metrics = self.store.metrics(f"{1:032x}")
        self.assertTrue(before[1])
        self.assertTrue(all(job["status"] == "done" for job in before[0]))
        database.initialize(self.store.db_path)
        self.assertEqual(self.store.list_jobs(100), before)
        self.assertEqual(self.store.get_job(f"{1:032x}"), point)
        self.assertEqual(self.store.metrics(f"{1:032x}"), metrics)
        self.assertEqual(self.store.claim_next_job(), f"{999:032x}")
        self.assertEqual(self.store.claim_next_job(), f"{1000:032x}")
        self.assertIsNone(self.store.claim_next_job())


class RevisionReferenceIndexTests(unittest.TestCase):
    INDEX = "job_run_config_revisions_by_revision"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = JobStore(Path(temporary.name))
        self.addCleanup(self.store.close)
        with patch.object(database, "MIGRATIONS", database.MIGRATIONS[:5]):
            database.initialize(self.store.db_path)
        populate(self.store, 5)
        self.identifiers = [f"{number:032x}" for number in (1, 2)]
        for identifier in self.identifiers:
            original = self.store.load_config(identifier)
            for budget in (1024, 2048):
                self.store.save_config_revision(
                    identifier, {**original, "merge_tokens": budget}
                )
            self.store.update_job(identifier, status="failed")
            self.assertEqual(
                self.store.requeue(identifier, 3, config_revision=1), ("queued", 2)
            )
            recorder = self.store.start_attempt(identifier, "2026-01-01T00:00:00+00:00")
            recorder.end(recorder.start("merge", "revision-test"), "done")
            recorder.finish("failed")
            self.store.update_job(identifier, status="failed")

    def contents(self):
        with self.store.connect() as con:
            return {
                table: [
                    tuple(row)
                    for row in con.execute(f"SELECT * FROM {table} ORDER BY 1, 2")
                ]
                for table in JOB_TABLES
            }

    def test_v6_upgrade_preserves_all_rows_and_files_and_is_idempotent(self):
        report = self.store.job_dir(self.identifiers[0]) / REPORT_FILE
        report.parent.mkdir(parents=True)
        report.write_bytes(b"Historical report")
        before = self.contents()
        metrics = [self.store.metrics(identifier) for identifier in self.identifiers]
        database.initialize(self.store.db_path)
        database.initialize(self.store.db_path)
        with self.store.connect() as con:
            # Reapplying v6 with its index already present must also be safe.
            con.execute("DELETE FROM schema_migrations WHERE version=6")
        database.initialize(self.store.db_path)
        self.assertEqual(self.contents(), before)
        self.assertEqual(report.read_bytes(), b"Historical report")
        self.assertEqual(
            [self.store.metrics(identifier) for identifier in self.identifiers], metrics
        )
        with self.store.connect() as con:
            indexes = {
                row["name"]: tuple(
                    column["name"]
                    for column in con.execute(f"PRAGMA index_info({row['name']})")
                )
                for row in con.execute("PRAGMA index_list(job_run_config_revisions)")
            }
            self.assertEqual(indexes, {self.INDEX: ("job_id", "revision")})
            self.assertEqual(
                [
                    row[0]
                    for row in con.execute(
                        "SELECT version FROM schema_migrations ORDER BY version"
                    )
                ],
                [version for version, _ in database.MIGRATIONS],
            )
            self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_v6_indexes_the_actual_foreign_key_check_and_preserves_cascade_deletion(
        self,
    ):
        identifier, other = self.identifiers
        query = "EXPLAIN QUERY PLAN DELETE FROM job_config_revisions WHERE job_id=? AND revision=?"
        with database.connect(self.store.db_path) as con:
            before = " ".join(
                row["detail"] for row in con.execute(query, (identifier, 1))
            )
        self.assertIn("SCAN job_run_config_revisions", before)
        database.initialize(self.store.db_path)
        with database.connect(self.store.db_path) as con:
            after = " ".join(
                row["detail"] for row in con.execute(query, (identifier, 1))
            )
        self.assertIn(self.INDEX, after)
        self.assertIn("job_id=? AND revision=?", after)
        self.assertNotIn("SCAN job_run_config_revisions", after)
        with self.assertRaises(sqlite3.IntegrityError), self.store.connect() as con:
            con.execute(
                "DELETE FROM job_config_revisions WHERE job_id=? AND revision=1",
                (identifier,),
            )
        other_metrics = self.store.metrics(other)
        other_config = self.store.load_config(other)
        self.assertIsNone(self.store.delete_job(identifier))
        self.assertEqual(self.store.metrics(other), other_metrics)
        self.assertEqual(self.store.load_config(other), other_config)
        with self.store.connect() as con:
            for table in JOB_TABLES:
                column = "id" if table == "jobs" else "job_id"
                self.assertEqual(
                    con.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE {column}=?", (identifier,)
                    ).fetchone()[0],
                    0,
                )
            self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_failed_v6_migration_rolls_back_the_index_and_can_be_retried(self):
        before = self.contents()

        migrate = dict(database.MIGRATIONS)[6]

        def broken(con):
            migrate(con)
            raise sqlite3.OperationalError("Simulated index migration failure")

        with (
            patch.object(
                database, "MIGRATIONS", database.MIGRATIONS[:5] + ((6, broken),)
            ),
            self.assertRaises(sqlite3.OperationalError),
        ):
            database.initialize(self.store.db_path)
        self.assertEqual(self.contents(), before)
        with self.store.connect() as con:
            self.assertNotIn(
                self.INDEX,
                {
                    row["name"]
                    for row in con.execute(
                        "PRAGMA index_list(job_run_config_revisions)"
                    )
                },
            )
            self.assertEqual(
                con.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0],
                5,
            )
        database.initialize(self.store.db_path)
        self.assertEqual(self.contents(), before)
        with self.store.connect() as con:
            self.assertIn(
                self.INDEX,
                {
                    row["name"]
                    for row in con.execute(
                        "PRAGMA index_list(job_run_config_revisions)"
                    )
                },
            )


class StepRunIndexTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def open_store(self, name):
        directory = self.root / name
        directory.mkdir()
        store = JobStore(directory)
        self.addCleanup(store.close)
        return store

    def add_revised_job(self, store, identifier):
        original = {"max_attempts": 4, "merge_tokens": 512}
        queued_at = "2026-01-01T00:00:00+00:00"
        store.create_job(identifier, "revised.pdf", "Analyze", 1, original)
        for revision, budget in enumerate((1024, 2048), start=1):
            store.update_job(identifier, status="failed")
            snapshot = {**original, "merge_tokens": budget}
            self.assertEqual(store.save_config_revision(identifier, snapshot), revision)
            self.assertEqual(
                store.requeue(identifier, 4, config_revision=revision),
                ("queued", revision - 1),
            )
            attempt = store.start_attempt(identifier, queued_at)
            self.assertEqual(attempt.config_revision, revision)
            for step in range(20):
                attempt.end(attempt.start("merge", f"merge_00_{step:04d}.md"), "done")
            attempt.finish("failed")
        store.update_job(identifier, status="failed")

    def contents(self, store, *, excluding=None):
        with store.connect() as con:
            tables = [
                row[0]
                for row in con.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table'"
                )
                if row[0] in JOB_TABLES
            ]
            return {
                table: [
                    dict(row)
                    for row in con.execute(f"SELECT * FROM {table} ORDER BY 1, 2")
                    if excluding is None
                    or row["id" if table == "jobs" else "job_id"] != excluding
                ]
                for table in tables
            }

    def assert_schema(self, store):
        with database.connect(store.db_path) as con:
            self.assertEqual(
                {
                    row["name"]: (
                        row["partial"],
                        tuple(
                            column["name"]
                            for column in con.execute(
                                "SELECT name FROM pragma_index_info(?)",
                                (row["name"],),
                            )
                        ),
                    )
                    for row in con.execute("PRAGMA index_list(job_steps)")
                },
                {
                    "job_steps_by_job": (0, ("job_id", "id")),
                    "job_steps_by_run": (0, ("run_id",)),
                },
            )
            self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
            return [
                tuple(row)
                for row in con.execute(
                    "SELECT * FROM schema_migrations ORDER BY version"
                )
            ]

    def test_fresh_schema_and_every_supported_upgrade_preserve_existing_rows(self):
        for version in range(9):
            with self.subTest(version=version):
                store = self.open_store(f"v{version}")
                if version:
                    with patch.object(
                        database, "MIGRATIONS", database.MIGRATIONS[:version]
                    ):
                        database.initialize(store.db_path)
                if version == 1:
                    with store.connect() as con:
                        con.execute(
                            "INSERT INTO jobs (id,filename,question,status,created_at,updated_at) "
                            "VALUES ('old','old.pdf','Saved question','done','2025-01-01','2025-01-02')"
                        )
                if version >= 2:
                    populate(store, 5)
                if version >= 5:
                    self.add_revised_job(store, "a" * 32)

                before, applied = {}, []
                if version:
                    before = self.contents(store)
                    with store.connect() as con:
                        applied = [
                            tuple(row)
                            for row in con.execute(
                                "SELECT * FROM schema_migrations ORDER BY version"
                            )
                        ]
                database.initialize(store.db_path)
                migrated = self.contents(store)
                for table, rows in before.items():
                    # Upgrades from early schemas may add columns to existing rows.
                    for old, new in zip(rows, migrated[table], strict=True):
                        self.assertEqual({name: new[name] for name in old}, old)
                ledger = self.assert_schema(store)
                self.assertEqual([row[0] for row in ledger], list(range(1, 10)))
                self.assertEqual(ledger[:version], applied)
                database.initialize(store.db_path)
                self.assertEqual(self.assert_schema(store), ledger)
                self.assertEqual(self.contents(store), migrated)
                with store.connect() as con:
                    self.assertEqual(
                        con.execute(
                            "SELECT COUNT(*) FROM report_publications"
                        ).fetchone()[0],
                        0,
                    )

    def test_v6_rejects_v7_and_v7_can_reapply_an_existing_index(self):
        store = self.open_store("ledger")
        version_7 = database.MIGRATIONS[:7]
        with patch.object(database, "MIGRATIONS", version_7):
            database.initialize(store.db_path)
        before = self.assert_schema(store)
        with (
            patch.object(database, "MIGRATIONS", database.MIGRATIONS[:6]),
            self.assertRaisesRegex(
                database.SchemaVersionError, r"schema version 7.*supports \(6\)"
            ),
        ):
            database.initialize(store.db_path)
        self.assertEqual(self.assert_schema(store), before)
        with store.connect() as con:
            con.execute("DELETE FROM schema_migrations WHERE version=7")
        with patch.object(database, "MIGRATIONS", version_7):
            database.initialize(store.db_path)
        self.assertEqual(
            [version for version, _ in self.assert_schema(store)], list(range(1, 8))
        )

    def deletion_plan(self, store):
        with database.connect(store.db_path) as con:
            return " ".join(
                row["detail"]
                for row in con.execute(
                    "EXPLAIN QUERY PLAN DELETE FROM job_runs WHERE id=?", (1,)
                )
            )

    def deletion_work(self, store, identifier):
        instructions = 0

        def progress():
            nonlocal instructions
            instructions += 1
            return 0

        with store.connect() as con:
            con.set_progress_handler(progress, 1)
        try:
            self.assertIsNone(store.delete_job(identifier))
        finally:
            with store.connect() as con:
                con.set_progress_handler(None, 0)
        return instructions

    def test_job_deletion_cascades_with_indexed_lookup_and_fewer_vm_instructions(self):
        baseline = self.open_store("baseline")
        upgraded = self.open_store("upgraded")
        with patch.object(database, "MIGRATIONS", database.MIGRATIONS[:6]):
            database.initialize(baseline.db_path)
        populate(baseline, 1000, steps_per_run=20)
        identifier = "a" * 32
        self.add_revised_job(baseline, identifier)
        self.add_revised_job(baseline, "b" * 32)
        with (
            database.connect(baseline.db_path) as source,
            database.connect(upgraded.db_path) as target,
        ):
            source.backup(target)

        self.assertIn("SCAN job_steps", self.deletion_plan(baseline))
        database.initialize(upgraded.db_path)
        plan = self.deletion_plan(upgraded)
        self.assertIn(
            "SEARCH job_steps USING COVERING INDEX job_steps_by_run (run_id=?)", plan
        )
        self.assertNotIn("SCAN job_steps", plan)

        expected = self.contents(baseline, excluding=identifier)
        before = self.deletion_work(baseline, identifier)
        after = self.deletion_work(upgraded, identifier)
        self.assertLess(after, before)
        for store in (baseline, upgraded):
            self.assertEqual(self.contents(store), expected)
            with store.connect() as con:
                self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])


if __name__ == "__main__":
    unittest.main()
