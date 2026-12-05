"""Exercise durable report publication with real SQLite and disposable files."""

import errno
import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_pipeline_resume as resume

from document_processor import database, files, jobs, pipeline
from document_processor.config import fingerprint
from document_processor.jobs import (
    REPORT_RECOVERY_REQUIRED,
    SOURCE_FILE,
    JobStore,
    Recorder,
)
from document_processor.report_text import REPORT_FILE

OLD = b"# Historical report\r\n"
ARCHIVE_NAME = hashlib.sha256(OLD).hexdigest() + ".md"


def descriptor_path(descriptor):
    return Path(os.readlink(f"/proc/self/fd/{descriptor}"))


def observe_commits(observe):
    """Instrument real SQLite context-manager commits, including failed commits."""
    exit_transaction = database._Connection.__exit__

    def exit_with_observer(con, *exc):
        if exc[0] is None and con.in_transaction:
            return observe(con, lambda: exit_transaction(con, *exc))
        return exit_transaction(con, *exc)

    return patch.object(database._Connection, "__exit__", exit_with_observer)


def synchronous(con):
    return con.execute("PRAGMA synchronous").fetchone()[0]


def new_trial(maximum=1):
    trial = resume.PipelineResumeTests()
    trial.setUp()
    trial.settings = replace(trial.settings, max_job_attempts=maximum)
    trial.bind_application()
    trial.create()
    return trial


def report_path(trial):
    return trial.store.job_dir(trial.job_id) / REPORT_FILE


def pending_before_rename(trial):
    with (
        patch.object(
            pipeline, "install_staged_report", side_effect=resume.PublicationCrash
        ),
        trial.assertRaises(resume.PublicationCrash),
    ):
        trial.execute()
    return trial.assert_publication_pending()


def deny_commit(con, finish):
    def authorize(operation, arg, *_):
        if operation == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    con.set_authorizer(authorize)
    try:
        return finish()
    finally:
        con.set_authorizer(None)


class ReportPublicationTests(unittest.TestCase):
    def new_job(self, maximum=1):
        trial = new_trial(maximum)
        self.addCleanup(trial.doCleanups)
        return trial

    def test_startup_enforces_publication_revision_ownership(self):
        for revision, damage in (
            (0, None),
            (0, "foreign pin"),
            (0, "extra pin"),
            (0, "extra selection"),
            (1, None),
            (1, "missing pin"),
            (1, "wrong pin revision"),
            (1, "foreign pin"),
            (1, "wrong selected revision"),
        ):
            with self.subTest(revision=revision, damage=damage):
                self.assert_revision_ownership("startup", revision, damage)

    def test_worker_enforces_publication_revision_ownership_after_rename_error(self):
        for revision, damage in ((0, None), (0, "foreign pin"), (1, None)):
            with self.subTest(revision=revision, damage=damage):
                self.assert_revision_ownership("worker", revision, damage)

    def test_terminal_completion_enforces_publication_revision_ownership(self):
        for revision, damage in ((0, None), (0, "foreign pin"), (1, None)):
            with self.subTest(revision=revision, damage=damage):
                self.assert_revision_ownership("terminal", revision, damage)

    def assert_revision_ownership(self, entry_point, revision, damage):
        trial = self.new_job()
        job_id = trial.job_id
        if revision:
            trial.store.update_job(job_id, status="failed")
            trial.resume(final_tokens=512)
        alternate = trial.store.save_config_revision(
            job_id, {**trial.original, "final_tokens": 1024}
        )
        report = report_path(trial)
        report.write_bytes(OLD)
        archive = report.parent / "previous_reports" / ARCHIVE_NAME

        other = "a" * 32
        other_dir = trial.store.job_dir(other)
        other_dir.mkdir()
        (other_dir / SOURCE_FILE).write_bytes(
            (report.parent / SOURCE_FILE).read_bytes()
        )
        (other_dir / REPORT_FILE).write_bytes(b"# Unrelated report\n")
        trial.store.create_job(other, "other.pdf", "Analyze", 1, trial.original)
        other_revision = trial.store.save_config_revision(
            other, {**trial.original, "final_tokens": 768}
        )
        trial.store.update_job(other, status="done")

        def contents(file):
            return file.read_bytes(), file.stat().st_ino

        def preserved_rows():
            with trial.store.connect() as con:
                return (
                    con.execute("SELECT * FROM jobs WHERE id=?", (other,)).fetchone(),
                    con.execute(
                        "SELECT id, job_id FROM job_runs ORDER BY id"
                    ).fetchall(),
                    *(
                        con.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
                        for table in (
                            "job_configs",
                            "job_config_revisions",
                            "job_config_selections",
                            "job_run_config_revisions",
                        )
                    ),
                )

        def record_pending():
            pending = trial.assert_publication_pending()
            self.assertEqual(pending["revision"], revision)
            self.assertEqual(
                trial.store.attempt_count(job_id), trial.original["max_attempts"]
            )
            with trial.store.connect() as con:
                self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.damage_revision_references(
                trial, pending, damage, alternate, other, other_revision
            )
            staged = report.with_name(pending["staging_name"])
            before.update(
                calls=list(trial.calls),
                models=list(trial.models),
                rows=preserved_rows(),
                other_files={file: contents(file) for file in other_dir.iterdir()},
                archive=contents(archive),
                report=contents(report),
                published=contents(report if entry_point == "terminal" else staged),
                staged=staged,
                run_id=pending["run_id"],
            )

        before = {}
        if entry_point == "worker":
            error = OSError(errno.ENOSPC, "failed rename")

            def fail_rename(_job, _name):
                record_pending()
                raise error

            with (
                patch.object(
                    pipeline, "install_staged_report", side_effect=fail_rename
                ),
                self.assertLogs("document-processor", level="ERROR"),
            ):
                self.assertIs(trial.execute_observing_error(), error)
        elif entry_point == "startup":
            pending_before_rename(trial)
            record_pending()
            trial.restart()
        else:
            with (
                patch.object(
                    trial.store, "complete_report", side_effect=resume.PublicationCrash
                ),
                self.assertRaises(resume.PublicationCrash),
            ):
                trial.execute()
            record_pending()
            if damage is None:
                trial.store.complete_report(job_id, before["run_id"])
            else:
                with self.assertRaisesRegex(
                    RuntimeError, "published report could not be verified"
                ):
                    trial.store.complete_report(job_id, before["run_id"])
                trial.assert_publication_pending()
                trial.restart()

        self.assertIsNone(trial.publication())
        attempt, steps = trial.steps()
        self.assertEqual(attempt["id"], before["run_id"])
        if damage is None:
            trial.assert_done()
            trial.assert_report_status(200)
            self.assertEqual(contents(report), before["published"])
            self.assertFalse(before["staged"].exists())
            with trial.store.connect() as con:
                self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
        else:
            job_status, attempt_status = (
                ("failed", "failed")
                if entry_point == "worker"
                else ("queued", "interrupted")
            )
            self.assertEqual(trial.store.get_job(job_id)["status"], job_status)
            self.assertEqual(attempt["status"], attempt_status)
            self.assertEqual(steps["report"]["status"], attempt_status)
            trial.assert_report_status(409)
            if entry_point != "terminal":
                self.assertEqual(contents(before["staged"]), before["published"])
            self.assertEqual(contents(report), before["report"])

        state = trial.store.get_job(job_id), trial.store.metrics(job_id)
        trial.restart()
        self.assertEqual(
            (trial.store.get_job(job_id), trial.store.metrics(job_id)), state
        )
        if damage is not None:
            trial.assert_report_status(409)
            if entry_point != "worker":
                self.assertEqual(trial.execute(), [])
                self.assertEqual(
                    trial.store.get_job(job_id)["error_code"], "retry_limit"
                )
                trial.assert_report_status(409)
        self.assertEqual(
            (trial.calls, trial.models), (before["calls"], before["models"])
        )
        self.assertEqual(preserved_rows(), before["rows"])
        self.assertEqual(
            {file: contents(file) for file in other_dir.iterdir()},
            before["other_files"],
        )
        self.assertEqual(contents(archive), before["archive"])
        self.assertEqual(archive.read_bytes(), OLD)

    def damage_revision_references(
        self, trial, pending, damage, alternate, other, other_revision
    ):
        if damage is None:
            return
        job_id, run_id = pending["job_id"], pending["run_id"]
        if damage == "foreign pin":
            # Only the disposable connection bypasses the composite run owner FK.
            with closing(sqlite3.connect(trial.store.db_path)) as con, con:
                con.execute("PRAGMA foreign_keys=OFF")
                con.execute(
                    "INSERT OR REPLACE INTO job_run_config_revisions VALUES (?, ?, ?)",
                    (run_id, other, other_revision),
                )
            return
        sql, params = {
            "extra pin": (
                "INSERT INTO job_run_config_revisions VALUES (?, ?, ?)",
                (run_id, job_id, alternate),
            ),
            "extra selection": (
                "INSERT INTO job_config_selections VALUES (?, ?)",
                (job_id, alternate),
            ),
            "missing pin": (
                "DELETE FROM job_run_config_revisions WHERE run_id=?",
                (run_id,),
            ),
            "wrong pin revision": (
                "UPDATE job_run_config_revisions SET revision=? WHERE run_id=?",
                (alternate, run_id),
            ),
            "wrong selected revision": (
                "UPDATE job_config_selections SET revision=? WHERE job_id=?",
                (alternate, job_id),
            ),
        }[damage]
        with trial.store.connect() as con:
            con.execute(sql, params)

    def test_startup_rejects_malformed_pending_metadata_before_success(self):
        invalid = (
            ("provenance", '{"private":"PRIVATE_INVALID_BODY"'),
            ("provenance", '[{"valid":"JSON"}]'),
            ("provenance", '{"extension":{"values":[NaN]}}'),
            ("provenance", '{"extension":[-Infinity]}'),
            ("provenance", '{"extension":{"value":1e999}}'),
            ("provenance", '{"generation_calls":true}'),
            ("provenance", '{"tokenization_ms":"3"}'),
            ("provenance", '{"context_tokens":true}'),
            ("provenance", '{"sampling":{"temperature":false}}'),
            ("provenance", '{"sampling":[]}'),
            ("run_duration_ms", "PRIVATE_INVALID_DURATION"),
            ("run_duration_ms", float("inf")),
            ("step_duration_ms", -1),
            ("file_size", -1),
            ("file_size", 1.5),
            ("sha256", "not-a-digest"),
            ("config_fingerprint", "not-a-fingerprint"),
            ("file_identity", "8:3:not-a-timestamp"),
            ("report_name", "../PRIVATE_INVALID_NAME.md"),
            ("report_name", "x" * 98 + ".md"),
            ("report_name", "private\r\nheader.md"),
            ("staging_name", "../PRIVATE_INVALID_STAGE.tmp"),
        )
        for field, value in invalid:
            with self.subTest(field=field, value=value):
                self.assert_rejected_metadata(field, value)

    def assert_rejected_metadata(self, field, value):
        trial = self.new_job()
        # Also validate records whose report has already been installed.
        with (
            patch.object(
                trial.store, "complete_report", side_effect=resume.PublicationCrash
            ),
            self.assertRaises(resume.PublicationCrash),
        ):
            trial.execute()
        pending = trial.assert_publication_pending()
        report = report_path(trial)
        installed = report.read_bytes()
        run_before, _ = trial.steps()
        with trial.store.connect() as con:
            con.execute(f"UPDATE report_publications SET {field}=?", (value,))
            con.execute("""CREATE TRIGGER forbid_success BEFORE UPDATE OF status ON jobs
                WHEN NEW.status='done' BEGIN SELECT RAISE(ABORT, 'unexpected success'); END""")
        with self.assertLogs("document-processor", level="WARNING") as logs:
            trial.restart()
        output = "\n".join(logs.output)
        self.assertIn("report_publication_metadata_rejected", output)
        self.assertIn(f'field="{field}"', output)
        self.assertNotIn("PRIVATE_", output)
        self.assertEqual(trial.store.get_job(trial.job_id)["status"], "failed")
        self.assertIsNone(trial.publication())
        self.assertIsNone(trial.store.claim_next_job())
        self.assertEqual(report.read_bytes(), installed)
        trial.assert_report_status(409)
        url = f"/api/jobs/{trial.job_id}/metrics"
        response = trial.client.get(url)
        self.assertEqual(response.status_code, 200)
        run = response.json["runs"][0]
        saving = next(
            row for row in response.json["steps"] if row["id"] == pending["step_id"]
        )
        self.assertEqual((run["status"], saving["status"]), ("failed", "failed"))
        self.assertEqual(run["provenance"], run_before["provenance"])
        self.assertEqual(run["duration_ms"], run_before["duration_ms"])
        self.assertNotIn("duration_ms", saving["metrics"])
        self.assertNotIn("PRIVATE_", response.get_data(as_text=True))
        trial.restart()
        self.assertEqual(trial.client.get(url).json, response.json)
        trial.assert_report_status(409)

    def test_metadata_validator_rejects_invalid_identifiers_and_boolean_measurements(
        self,
    ):
        trial = self.new_job()
        record = dict(pending_before_rename(trial))
        self.assertIsNone(jobs.report_publication_metadata_error(record))
        for field, value in (
            ("job_id", "bad-job"),
            ("run_id", 0),
            ("step_id", True),
            ("revision", -1),
            ("file_size", False),
            ("step_duration_ms", True),
            ("run_duration_ms", "3"),
            ("provenance", b"{}"),
        ):
            with self.subTest(field=field, value=value):
                self.assertEqual(
                    jobs.report_publication_metadata_error({**record, field: value}),
                    field,
                )
        del record["staging_name"]
        self.assertIsNone(jobs.report_publication_metadata_error(record))

    def test_startup_diagnoses_a_malformed_revision_excluded_by_the_ownership_join(
        self,
    ):
        trial = self.new_job()
        pending_before_rename(trial)
        with trial.store.connect() as con:
            con.execute("UPDATE report_publications SET revision=1.5")
        with self.assertLogs("document-processor", level="WARNING") as logs:
            trial.restart()
        self.assertIn('field="revision"', "\n".join(logs.output))
        self.assertIsNone(trial.publication())
        self.assertEqual(trial.steps()[0]["status"], "interrupted")
        trial.assert_report_status(409)

    def test_valid_extensible_provenance_and_portable_name_survive_recovery(self):
        trial = self.new_job()
        pending = pending_before_rename(trial)
        provenance = {
            **json.loads(pending["provenance"]),
            "future_measurements": {"samples": [0, -0.5, None, {"enabled": True}]},
        }
        name = "A" * 89 + "_rapport.md"
        with trial.store.connect() as con:
            con.execute(
                "UPDATE report_publications SET provenance=?, report_name=?",
                (json.dumps(provenance), name),
            )
        trial.restart()
        trial.assert_done()
        response = trial.client.get(f"/api/jobs/{trial.job_id}/metrics")
        self.assertEqual(response.status_code, 200)
        run = response.json["runs"][0]
        self.assertEqual(
            (run["id"], run["provenance"], run["duration_ms"]),
            (pending["run_id"], provenance, pending["run_duration_ms"]),
        )
        with trial.client.get(f"/api/jobs/{trial.job_id}/report") as downloaded:
            self.assertEqual(downloaded.status_code, 200)
            self.assertIn(name, downloaded.headers["Content-Disposition"])

    def test_worker_closes_invalid_metadata_even_if_publication_was_cancelled(self):
        trial = self.new_job()
        complete = trial.store.complete_report

        def cancel_with_invalid_metadata(job_id, run_id):
            with trial.store.connect() as con:
                con.execute(
                    "UPDATE report_publications SET provenance='{' WHERE job_id=?",
                    (job_id,),
                )
            response = trial.client.post(f"/api/jobs/{job_id}/cancel")
            self.assertEqual(response.status_code, 202)
            complete(job_id, run_id)

        with patch.object(
            trial.store, "complete_report", side_effect=cancel_with_invalid_metadata
        ):
            self.assertIsInstance(trial.execute_observing_error(), resume.Cancelled)
        self.assertIsNone(trial.publication())
        trial.assert_report_status(409)
        response = trial.client.get(f"/api/jobs/{trial.job_id}/metrics")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["runs"][0]["status"], "cancelled")

    def test_worker_rejects_invalid_duration_before_committing_or_logging_success(self):
        trial = self.new_job()
        complete = trial.store.complete_report

        def finish_with_invalid_duration(job_id, run_id):
            with trial.store.connect() as con:
                con.execute(
                    "UPDATE report_publications SET run_duration_ms='not a duration'"
                )
                con.execute("""CREATE TRIGGER forbid_success BEFORE UPDATE OF status ON job_runs
                    WHEN NEW.status='done' BEGIN SELECT RAISE(ABORT, 'unexpected success'); END""")
            complete(job_id, run_id)

        with (
            patch.object(
                trial.store, "complete_report", side_effect=finish_with_invalid_duration
            ),
            self.assertLogs("document-processor", level="INFO") as logs,
        ):
            self.assertIsInstance(
                trial.execute_observing_error(), jobs._ReportPublicationRejected
            )
        output = "\n".join(logs.output)
        self.assertIn('field="run_duration_ms"', output)
        self.assertNotIn("report_saved", output)
        self.assertNotIn("not a duration", output)
        self.assertIsNone(trial.publication())
        trial.assert_report_status(409)
        response = trial.client.get(f"/api/jobs/{trial.job_id}/metrics")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["runs"][0]["status"], "failed")

    def set_pinned_source_hash(self, trial, digest):
        snapshot = {**trial.original, "source_hash": digest}
        checksum = fingerprint(snapshot)
        with trial.store.connect() as con:
            con.execute(
                "UPDATE job_configs SET snapshot=?, fingerprint=? WHERE job_id=?",
                (json.dumps(snapshot), checksum, trial.job_id),
            )
            con.execute(
                "UPDATE report_publications SET config_fingerprint=? WHERE job_id=?",
                (checksum, trial.job_id),
            )
        return snapshot

    def test_startup_rejects_an_invalid_pinned_source_before_installing_a_stage(self):
        for invalid in (
            "changed",
            "missing",
            "symlink",
            "hardlink",
            "fifo",
            "malformed",
        ):
            with self.subTest(invalid=invalid):
                self.assert_startup_rejects_source(invalid)

    def assert_startup_rejects_source(self, invalid):
        trial = self.new_job()
        report = report_path(trial)
        report.write_bytes(OLD)
        source = report.with_name(SOURCE_FILE)
        pending = pending_before_rename(trial)
        staged = report.with_name(pending["staging_name"])
        if invalid == "malformed":
            self.set_pinned_source_hash(trial, ["invalid digest"])
        elif invalid == "changed":
            source.write_bytes(b"!" + source.read_bytes()[1:])
        else:
            original = source.rename(source.with_name("source-original.pdf"))
            if invalid == "symlink":
                source.symlink_to(original)
            elif invalid == "hardlink":
                os.link(original, source)
            elif invalid == "fifo":
                os.mkfifo(source)

        trial.restart()
        self.assertEqual(report.read_bytes(), OLD)
        self.assertTrue(staged.is_file())
        self.assertIsNone(trial.publication())
        self.assertEqual(
            trial.store.get_job(trial.job_id)["error_code"], "source_changed"
        )
        attempt, steps = trial.steps()
        self.assertEqual(
            (attempt["id"], attempt["status"], steps["report"]["status"]),
            (pending["run_id"], "failed", "failed"),
        )
        trial.assert_report_status(409)
        trial.restart()
        self.assertEqual(trial.steps()[0], attempt)
        self.assertIsNone(trial.store.claim_next_job())
        trial.assert_report_status(409)

    def test_startup_rejects_source_substitution_during_hash_or_before_commit(self):
        for during_hash in (True, False):
            with self.subTest(during_hash=during_hash):
                self.assert_startup_rejects_substituted_source(during_hash)

    def assert_startup_rejects_substituted_source(self, during_hash):
        trial = self.new_job()
        report = report_path(trial)
        source = report.with_name(SOURCE_FILE)
        replacement = source.with_suffix(".substitute")
        replacement.write_bytes(source.read_bytes())
        pending_before_rename(trial)
        copy_digest = files._copy_digest
        verify_report = files.matches_report_publication

        def replace_during_hash(stream, *args):
            if descriptor_path(stream.fileno()) == source:
                os.replace(replacement, source)
            return copy_digest(stream, *args)

        def replace_after_report_check(*args, **kwargs):
            result = verify_report(*args, **kwargs)
            self.assertTrue(result)
            os.replace(replacement, source)
            return result

        fault = (
            patch.object(files, "_copy_digest", side_effect=replace_during_hash)
            if during_hash
            else patch.object(
                jobs,
                "matches_report_publication",
                side_effect=replace_after_report_check,
            )
        )
        with fault:
            trial.restart()
        self.assertFalse(replacement.exists())
        self.assertIsNone(trial.publication())
        self.assertEqual(trial.store.get_job(trial.job_id)["status"], "failed")
        trial.assert_report_status(409)

    def test_large_source_is_hashed_once_outside_the_writer_lock_during_recovery(self):
        trial = self.new_job()
        source = report_path(trial).with_name(SOURCE_FILE)
        size = 12 * 1024 * 1024 + 17
        with source.open("wb") as stream:
            stream.truncate(size)
        snapshot = self.set_pinned_source_hash(trial, files.file_hash(source))
        pending = pending_before_rename(trial)
        regular_file = files._regular_file
        limits = []

        @contextmanager
        def observe_open(parent, name, **options):
            with regular_file(parent, name, **options) as stream:
                if name != SOURCE_FILE:
                    yield stream
                    return

                def read(limit):
                    if not limits:
                        # A distinct connection can write while the source is hashed.
                        with closing(
                            sqlite3.connect(trial.store.db_path, timeout=0)
                        ) as con:
                            con.execute("BEGIN IMMEDIATE")
                            con.rollback()
                    limits.append(limit)
                    return stream.read(limit)

                yield SimpleNamespace(fileno=stream.fileno, read=read)

        calls, models = list(trial.calls), list(trial.models)
        with patch.object(files, "_regular_file", side_effect=observe_open):
            trial.restart()
            trial.restart()
        self.assertEqual(limits, [1024 * 1024] * 12 + [17, 1])
        trial.assert_done()
        trial.assert_report_status(200)
        self.assertEqual(trial.store.attempt_count(trial.job_id), 1)
        self.assertEqual(
            trial.store.load_attempt_config(trial.job_id, pending["run_id"]), snapshot
        )
        self.assertEqual((trial.calls, trial.models), (calls, models))

    def test_worker_recovery_rejects_source_changed_after_the_attempt_started(self):
        trial = self.new_job()
        report = report_path(trial)
        source = report.with_name(SOURCE_FILE)
        error = OSError(errno.ENOSPC, "failed rename")

        def change_source(_job, _name):
            source.write_bytes(b"%PDF-changed-after-start")
            raise error

        with patch.object(pipeline, "install_staged_report", side_effect=change_source):
            self.assertIs(trial.execute_observing_error(), error)
        self.assertFalse(report.exists())
        self.assertIsNone(trial.publication())
        self.assertEqual(trial.store.get_job(trial.job_id)["status"], "failed")
        self.assertEqual(
            trial.store.get_job(trial.job_id)["error_code"], "source_changed"
        )
        self.assertEqual(trial.steps()[0]["status"], "failed")
        self.assertEqual(trial.store.attempt_count(trial.job_id), 1)
        trial.assert_report_status(409)

    def test_archive_and_report_sync_order_and_scoped_wal_commits(self):
        for existing_archive in (False, True):
            with self.subTest(existing_archive=existing_archive):
                self.assert_archive_and_report_sync_order(existing_archive)

    def assert_archive_and_report_sync_order(self, existing_archive):
        fsync, link, rename = os.fsync, os.link, os.replace
        verify = files._matches_report_file
        trial = self.new_job()
        report = report_path(trial)
        job = report.parent
        archive = job / "previous_reports"
        report.write_bytes(OLD)
        if existing_archive:
            archive.mkdir()
            (archive / ARCHIVE_NAME).write_bytes(OLD)
        reader = JobStore(trial.store.data_dir)
        self.addCleanup(reader.close)
        with trial.store.connect() as original:
            self.assertEqual(synchronous(original), 1)

        events, ordinary_policies, staged_bytes = [], [], []

        def sync(descriptor):
            path = descriptor_path(descriptor)
            if path.parent == archive:
                self.assertEqual(path.read_bytes(), OLD)
                label = (
                    "archive bytes"
                    if path.name.startswith(".archive-")
                    else "existing archive bytes"
                )
            elif path.name.startswith(files._REPORT_STAGE_PREFIX):
                staged_bytes.append(path.read_bytes())
                label = "staged bytes"
            else:
                label = path.name if path != job else "job directory"
            fsync(descriptor)
            events.append(label)

        def link_archive(source, destination, **kwargs):
            events.append("archive link")
            return link(source, destination, **kwargs)

        def install(source, destination, **kwargs):
            if destination == REPORT_FILE:
                self.assertEqual(reader.get_job(trial.job_id)["status"], "running")
                self.assertEqual(report.read_bytes(), OLD)
                with reader.connect() as con:
                    row = con.execute(
                        "SELECT staging_name FROM report_publications"
                    ).fetchone()
                self.assertEqual(row["staging_name"], source)
            result = rename(source, destination, **kwargs)
            if destination == REPORT_FILE:
                events.append("install")
            return result

        def verify_report(*args, **kwargs):
            self.assertEqual(reader.get_job(trial.job_id)["status"], "running")
            verified = verify(*args, **kwargs)
            self.assertTrue(verified)
            events.append("verify")
            return verified

        def commit(con, finish):
            policy = synchronous(con)
            if policy == 2:
                self.assertEqual(reader.get_job(trial.job_id)["status"], "running")
                result = finish()
                events.append(("commit", policy))
                return result
            ordinary_policies.append(policy)
            return finish()

        with (
            patch.object(os, "fsync", side_effect=sync),
            patch.object(os, "link", side_effect=link_archive),
            patch.object(os, "replace", side_effect=install),
            patch.object(files, "_matches_report_file", side_effect=verify_report),
            patch.object(
                jobs, "source_file_state", wraps=files.source_file_state
            ) as check_source,
            observe_commits(commit),
        ):
            trial.assert_calls(trial.execute(), section=8, merge=2, final=1)
        check_source.assert_not_called()
        self.assertEqual(staged_bytes, [report.read_bytes()])
        self.assertEqual((archive / ARCHIVE_NAME).read_bytes(), OLD)
        self.assertEqual(
            events,
            ["archive bytes", "archive link"]
            + (["existing archive bytes"] if existing_archive else [])
            + [
                "previous_reports",
                "job directory",
                "jobs",
                "data",
                "staged bytes",
                "job directory",
                ("commit", 2),
                "install",
                "job directory",
                "verify",
                ("commit", 2),
            ],
        )
        self.assertTrue(ordinary_policies)
        self.assertEqual(set(ordinary_policies), {1})
        with trial.store.connect() as restored:
            self.assertIs(restored, original)
            self.assertEqual(synchronous(restored), 1)
        trial.assert_done()
        trial.assert_report_status(200)
        self.assertIsNone(trial.publication())

    def test_sync_failures_before_intent_leave_previous_report_and_clean_stage(self):
        for failure in (
            "archive bytes",
            "archive directory",
            "staged bytes",
            "stage directory",
        ):
            with self.subTest(failure=failure):
                self.assert_pre_intent_sync_failure(failure)

    def assert_pre_intent_sync_failure(self, failure):
        fsync = os.fsync
        trial = self.new_job()
        report = report_path(trial)
        report.write_bytes(OLD)
        error = OSError(errno.EIO, "simulated report sync error")

        def sync(descriptor):
            path = descriptor_path(descriptor)
            if path.name.startswith(".archive-"):
                kind = "archive bytes"
            elif path.name == "previous_reports":
                kind = "archive directory"
            elif path.name.startswith(files._REPORT_STAGE_PREFIX):
                kind = "staged bytes"
            elif path == report.parent and list(
                path.glob(f"{files._REPORT_STAGE_PREFIX}*.tmp")
            ):
                kind = "stage directory"
            else:
                kind = None
            if kind == failure:
                raise error
            fsync(descriptor)

        with patch.object(os, "fsync", side_effect=sync):
            self.assertIs(trial.execute_observing_error(), error)
        self.assertEqual(report.read_bytes(), OLD)
        self.assertEqual(list(report.parent.rglob("*.tmp")), [])
        self.assertIsNone(trial.publication())
        self.assertEqual(trial.store.get_job(trial.job_id)["status"], "failed")
        self.assertEqual(trial.steps()[1]["report"]["status"], "failed")
        trial.assert_report_status(409)

    def test_failed_rename_sync_models_filesystem_loss_before_terminal_commit(self):
        trial = self.new_job(maximum=2)
        trial.failure = ("final", 1, "output_limit")
        trial.assert_calls(trial.execute(), section=8, merge=2, final=1)
        prior_attempt = trial.steps()[0]
        trial.resume(final_tokens=512)
        report = report_path(trial)
        report.write_bytes(OLD)
        previous_inode = report.stat().st_ino
        snapshot = trial.store.load_config(trial.job_id)
        old_entry = report.with_name("model-old-entry")
        fsync, rename = os.fsync, os.replace
        error = OSError(errno.EIO, "simulated post-rename directory sync error")

        def remember_old_entry(source, destination, **kwargs):
            if destination == REPORT_FILE:
                report.rename(old_entry)
            return rename(source, destination, **kwargs)

        def sync(descriptor):
            if descriptor_path(descriptor) == report.parent and old_entry.exists():
                raise error
            fsync(descriptor)

        with (
            patch.object(os, "replace", side_effect=remember_old_entry),
            patch.object(os, "fsync", side_effect=sync),
        ):
            self.assertIs(trial.execute_observing_error(), error)
        pending = trial.assert_publication_pending(phase=REPORT_RECOVERY_REQUIRED)
        published = report.read_bytes()
        published_inode = report.stat().st_ino
        self.assertNotEqual(published, OLD)
        self.assertEqual(
            (report.parent / "previous_reports" / ARCHIVE_NAME).read_bytes(), OLD
        )

        # Model storage retaining the pre-rename directory and SQLite retaining
        # its latest commit. Keep both original inodes, as a crash would.
        staged = report.with_name(pending["staging_name"])
        report.rename(staged)
        old_entry.rename(report)
        self.assertEqual(
            (report.read_bytes(), report.stat().st_ino), (OLD, previous_inode)
        )
        self.assertEqual(
            (staged.read_bytes(), staged.stat().st_ino), (published, published_inode)
        )
        trial.assert_report_status(409)
        calls, models = list(trial.calls), list(trial.models)

        def fail_recovery_sync(descriptor):
            if descriptor_path(descriptor) == report.parent:
                raise error
            fsync(descriptor)

        with (
            patch.object(os, "fsync", side_effect=fail_recovery_sync),
            self.assertRaises(OSError),
        ):
            trial.store.initialize()
        self.assertEqual(
            tuple(trial.assert_publication_pending(phase=REPORT_RECOVERY_REQUIRED)),
            tuple(pending),
        )
        self.assertEqual(report.stat().st_ino, published_inode)
        self.assertFalse(staged.exists())

        trial.restart()
        trial.assert_done()
        self.assertEqual(
            (report.read_bytes(), report.stat().st_ino), (published, published_inode)
        )
        self.assertFalse(staged.exists())
        with trial.client.get(f"/api/jobs/{trial.job_id}/report") as response:
            self.assertEqual((response.status_code, response.data), (200, published))
        completed, historical = trial.store.metrics(trial.job_id)["runs"]
        self.assertEqual(
            (completed["id"], historical), (pending["run_id"], prior_attempt)
        )
        self.assertEqual(
            trial.store.load_attempt_config(trial.job_id, completed["id"]), snapshot
        )
        self.assertEqual(trial.store.attempt_count(trial.job_id), 2)
        self.assertEqual((trial.calls, trial.models), (calls, models))
        self.assertIsNone(trial.publication())

    def test_modeled_database_loss_without_intent_keeps_surviving_report_private(self):
        trial = self.new_job()
        before_intent = trial.root / "before-intent.sqlite3"
        prepare = Recorder.prepare_report

        def snapshot_then_prepare(recorder, *args, **kwargs):
            with (
                closing(sqlite3.connect(trial.store.db_path)) as source,
                closing(sqlite3.connect(before_intent)) as target,
            ):
                source.backup(target)
            return prepare(recorder, *args, **kwargs)

        with (
            patch.object(Recorder, "prepare_report", snapshot_then_prepare),
            patch.object(
                trial.store, "complete_report", side_effect=resume.PublicationCrash
            ),
            self.assertRaises(resume.PublicationCrash),
        ):
            trial.execute()
        pending = trial.assert_publication_pending()
        report = report_path(trial)
        self.assertEqual(
            files.report_file_identity(report.stat()), pending["file_identity"]
        )
        trial.store.close()
        # Deliberately roll SQLite back past a durable intent. This state models
        # the audit's independent SQL loss, outside SQLite's durability contract.
        os.replace(before_intent, trial.store.db_path)
        trial.restart()
        self.assertIsNone(trial.publication())
        self.assertEqual(
            files.report_file_identity(report.stat()), pending["file_identity"]
        )
        self.assertEqual(trial.store.get_job(trial.job_id)["status"], "queued")
        self.assertEqual(trial.steps()[0]["status"], "interrupted")
        trial.assert_report_status(409)
        self.assertEqual(trial.execute(), [])
        self.assertEqual(trial.store.get_job(trial.job_id)["error_code"], "retry_limit")
        self.assertEqual(trial.store.attempt_count(trial.job_id), 1)
        trial.assert_report_status(409)

    def test_intent_terminal_and_recovery_commit_failures(self):
        for failing_commit in (1, 2):
            with self.subTest(failing_commit=failing_commit):
                self.assert_recoverable_commit_failure(failing_commit)

    def assert_recoverable_commit_failure(self, failing_commit):
        trial = self.new_job()
        report = report_path(trial)
        report.write_bytes(OLD)
        policies, failed_connections = [], []

        def fail_at_commit(con, finish):
            policy = synchronous(con)
            if policy == 2:
                policies.append(policy)
                if (
                    len(policies) == failing_commit
                    or failing_commit == 2
                    and len(policies) == 3
                ):
                    failed_connections.append(con)
                    try:
                        return deny_commit(con, finish)
                    finally:
                        self.assertFalse(con.in_transaction)
            return finish()

        with observe_commits(fail_at_commit):
            self.assertIsInstance(
                trial.execute_observing_error(), sqlite3.DatabaseError
            )
        self.assertEqual(policies, [2] * (1 if failing_commit == 1 else 4))
        with self.assertRaises(sqlite3.ProgrammingError):
            failed_connections[0].execute("SELECT 1")
        with trial.store.connect() as con:
            self.assertIsNot(con, failed_connections[0])
            self.assertEqual(synchronous(con), 1)
        if failing_commit == 1:
            self.assertEqual(report.read_bytes(), OLD)
            self.assertEqual(
                list(report.parent.glob(f"{files._REPORT_STAGE_PREFIX}*.tmp")), []
            )
            self.assertIsNone(trial.publication())
            self.assertEqual(trial.store.get_job(trial.job_id)["status"], "failed")
            trial.assert_report_status(409)
            return

        pending = trial.assert_publication_pending(phase=REPORT_RECOVERY_REQUIRED)
        expected = report.read_bytes()
        self.assertNotEqual(expected, OLD)
        startup_policies = []

        def fail_recovery(con, finish):
            startup_policies.append(synchronous(con))
            return deny_commit(con, finish)

        with observe_commits(fail_recovery), self.assertRaises(sqlite3.DatabaseError):
            trial.store.initialize()
        self.assertEqual(startup_policies, [2])
        self.assertEqual(
            tuple(trial.assert_publication_pending(phase=REPORT_RECOVERY_REQUIRED)),
            tuple(pending),
        )
        calls, models = list(trial.calls), list(trial.models)
        trial.restart()
        trial.assert_done()
        self.assertEqual(report.read_bytes(), expected)
        self.assertEqual(trial.store.attempt_count(trial.job_id), 1)
        self.assertEqual((trial.calls, trial.models), (calls, models))
        self.assertIsNone(trial.publication())
        with trial.store.connect() as con:
            self.assertEqual(synchronous(con), 1)

    def test_uncertain_intent_commit_retains_the_exact_stage_for_recovery(self):
        trial = self.new_job()
        report = report_path(trial)
        error = sqlite3.OperationalError("simulated error reported after commit")
        commit_reported_error = False

        def report_error_after_commit(con, finish):
            nonlocal commit_reported_error
            result = finish()
            if not commit_reported_error and synchronous(con) == 2:
                commit_reported_error = True
                raise error
            return result

        # Keep the stage after the failed immediate recovery so startup can
        # exercise the same durable intent left by the ambiguous commit.
        with (
            observe_commits(report_error_after_commit),
            patch.object(
                files,
                "install_staged_report",
                side_effect=OSError(errno.ENOSPC, "no space"),
            ),
        ):
            self.assertIs(trial.execute_observing_error(), error)
        pending = trial.assert_publication_pending(phase=REPORT_RECOVERY_REQUIRED)
        staged = report.with_name(pending["staging_name"])
        expected = staged.read_bytes()
        self.assertFalse(report.exists())
        trial.restart()
        trial.assert_done()
        self.assertEqual(report.read_bytes(), expected)
        self.assertFalse(staged.exists())
        self.assertIsNone(trial.publication())
        self.assertEqual(trial.store.attempt_count(trial.job_id), 1)

    def test_worker_closes_rename_failure_with_an_unverifiable_stage(self):
        for invalid in ("missing", "wrong digest"):
            with self.subTest(invalid=invalid):
                self.assert_worker_closes_unverifiable_stage(invalid)

    def assert_worker_closes_unverifiable_stage(self, invalid):
        trial = self.new_job(maximum=3)
        trial.execute()
        report = report_path(trial)
        previous, inode = report.read_bytes(), report.stat().st_ino
        trial.store.update_job(trial.job_id, status="failed")
        trial.retry()
        error = OSError(errno.ENOSPC, "no space before replacement")

        def fail(_job, name):
            stage = report.with_name(name)
            self.assertEqual(stage.read_bytes(), previous)
            if invalid == "missing":
                stage.unlink()
            else:
                info = stage.stat()
                stage.write_bytes(b"!" + previous[1:])
                os.utime(stage, ns=(info.st_atime_ns, info.st_mtime_ns))
            raise error

        with patch.object(pipeline, "install_staged_report", side_effect=fail):
            self.assertIs(trial.execute_observing_error(), error)
        self.assertIsNone(trial.publication())
        self.assertEqual((report.read_bytes(), report.stat().st_ino), (previous, inode))
        archived = (
            report.parent
            / "previous_reports"
            / (hashlib.sha256(previous).hexdigest() + ".md")
        )
        self.assertEqual(archived.read_bytes(), previous)
        self.assertEqual(trial.store.get_job(trial.job_id)["status"], "failed")
        run, steps = trial.steps()
        self.assertEqual(
            (run["status"], steps["report"]["status"]), ("failed", "failed")
        )
        self.assertEqual(steps["report"]["metrics"]["error_code"], "report_save_failed")
        self.assertIsNone(trial.store.claim_next_job())
        trial.assert_report_status(409)
        trial.retry()

    def test_worker_recovers_staged_or_installed_report_at_last_allowance(self):
        for after_rename in (False, True):
            with self.subTest(after_rename=after_rename):
                self.assert_worker_recovers_report(after_rename)

    def assert_worker_recovers_report(self, after_rename):
        trial = self.new_job()
        report = report_path(trial)
        report.write_bytes(OLD)
        expected = []
        error = OSError(errno.ENOSPC, "ambiguous replacement")
        rename = os.replace

        def fail_once(source, destination, **kwargs):
            if destination == REPORT_FILE and not expected:
                staged = report.with_name(source)
                expected.append((staged.read_bytes(), staged.stat().st_ino))
                if after_rename:
                    rename(source, destination, **kwargs)
                raise error
            return rename(source, destination, **kwargs)

        with patch.object(os, "replace", side_effect=fail_once):
            self.assertIs(trial.execute_observing_error(), error)
        self.assertEqual([(report.read_bytes(), report.stat().st_ino)], expected)
        self.assertEqual(
            (report.parent / "previous_reports" / ARCHIVE_NAME).read_bytes(), OLD
        )
        trial.assert_done()
        trial.assert_report_status(200)
        self.assertIsNone(trial.publication())
        self.assertEqual(len(trial.calls), 11)
        self.assertEqual(len(trial.models), 1)
        self.assertEqual(trial.store.attempt_count(trial.job_id), 1)
        metrics = trial.store.metrics(trial.job_id)
        trial.restart()
        self.assertEqual(trial.store.metrics(trial.job_id), metrics)

    def test_cancel_during_or_after_bounded_recovery_preserves_files(self):
        for cancel_during_failure in (False, True):
            with self.subTest(cancel_during_failure=cancel_during_failure):
                self.assert_cancel_pending_report(cancel_during_failure)

    def assert_cancel_pending_report(self, cancel_during_failure):
        trial = self.new_job(maximum=2)
        report = report_path(trial)
        report.write_bytes(OLD)
        base = f"/api/jobs/{trial.job_id}"
        error = OSError(errno.ENOSPC, "persistent storage failure")

        def fail_rename(source, destination, **kwargs):
            if destination == REPORT_FILE:
                if cancel_during_failure:
                    self.assertEqual(
                        trial.client.post(f"{base}/cancel").status_code, 202
                    )
                raise error
            return rename(source, destination, **kwargs)

        rename = os.replace
        with patch.object(os, "replace", side_effect=fail_rename) as install:
            self.assertIs(trial.execute_observing_error(), error)
        report_renames = [
            call for call in install.call_args_list if call.args[1] == REPORT_FILE
        ]
        self.assertEqual(len(report_renames), 1 if cancel_during_failure else 2)
        stage = report.with_name(report_renames[0].args[0])
        if not cancel_during_failure:
            pending = trial.assert_publication_pending(phase=REPORT_RECOVERY_REQUIRED)
            self.assertEqual(pending["staging_name"], stage.name)
            self.assertEqual(
                trial.client.get(base).json["phase_code"], REPORT_RECOVERY_REQUIRED
            )
            for endpoint in ("retry", "resume", "delete"):
                response = trial.client.post(
                    f"{base}/{endpoint}",
                    json={"final_tokens": 512} if endpoint == "resume" else None,
                )
                self.assertEqual(response.status_code, 409)
            self.assertIsNone(trial.store.claim_next_job())
            response = trial.client.post(f"{base}/cancel")
            self.assertEqual(
                (response.status_code, response.json["status"]), (202, "cancelled")
            )
        self.assertEqual(trial.client.post(f"{base}/cancel").status_code, 200)
        self.assertEqual(report.read_bytes(), OLD)
        self.assertTrue(stage.is_file())
        self.assertEqual(
            (report.parent / "previous_reports" / ARCHIVE_NAME).read_bytes(), OLD
        )
        self.assertIsNone(trial.publication())
        run, steps = trial.steps()
        self.assertEqual(
            (run["status"], steps["report"]["status"]), ("cancelled", "cancelled")
        )
        trial.restart()
        self.assertEqual(trial.store.get_job(trial.job_id)["status"], "cancelled")
        trial.assert_report_status(409)

    def test_exception_after_terminal_commit_cannot_reopen_success(self):
        trial = self.new_job()
        finish = trial.store.complete_report
        error = OSError("after terminal commit")

        def complete_then_raise(*args):
            finish(*args)
            raise error

        with (
            patch.object(
                trial.store, "complete_report", side_effect=complete_then_raise
            ),
            self.assertLogs("document-processor", level="ERROR") as logs,
        ):
            self.assertIs(trial.execute_observing_error(), error)
        self.assertIn("report_publication_error", "\n".join(logs.output))
        self.assertNotIn("job_failed", "\n".join(logs.output))
        trial.assert_done()
        trial.assert_report_status(200)
        self.assertIsNone(trial.publication())
        self.assertEqual(trial.store.attempt_count(trial.job_id), 1)

    def test_recovery_installs_the_new_inode_even_when_the_previous_bytes_match(self):
        trial = self.new_job(maximum=2)
        trial.assert_calls(trial.execute(), section=8, merge=2, final=1)
        report = report_path(trial)
        previous, old_inode = report.read_bytes(), report.stat().st_ino
        trial.store.update_job(trial.job_id, status="failed")
        trial.retry()
        pending = pending_before_rename(trial)
        staged = report.with_name(pending["staging_name"])
        self.assertEqual(staged.read_bytes(), previous)
        new_inode = staged.stat().st_ino
        self.assertNotEqual(new_inode, old_inode)
        self.assertEqual(report.stat().st_ino, old_inode)
        calls, models = list(trial.calls), list(trial.models)
        trial.restart()
        trial.assert_done()
        trial.assert_report_status(200)
        self.assertEqual(
            (report.read_bytes(), report.stat().st_ino), (previous, new_inode)
        )
        self.assertEqual(trial.steps()[0]["id"], pending["run_id"])
        self.assertFalse(staged.exists())
        self.assertEqual(trial.store.attempt_count(trial.job_id), 2)
        self.assertEqual((trial.calls, trial.models), (calls, models))

    def test_invalid_staging_name_file_destination_or_ownership_cannot_install(self):
        for invalid in (
            "path",
            "unrecorded",
            "copy",
            "digest",
            "symlink",
            "hardlink",
            "destination link",
            "attempt",
            "cancelled",
        ):
            with self.subTest(invalid=invalid):
                self.assert_stage_rejected(invalid)

    def assert_stage_rejected(self, invalid):
        trial = self.new_job()
        report = report_path(trial)
        report.write_bytes(OLD)
        pending = pending_before_rename(trial)
        staged = report.with_name(pending["staging_name"])
        if invalid == "path":
            with trial.store.connect() as con:
                con.execute(
                    "UPDATE report_publications SET staging_name=?",
                    (f"./{staged.name}",),
                )
        elif invalid == "unrecorded":
            staged.rename(
                report.with_name(f"{files._REPORT_STAGE_PREFIX}{'0' * 32}.tmp")
            )
        elif invalid == "copy":
            moved = staged.rename(report.with_name("moved-stage"))
            staged.write_bytes(moved.read_bytes())
        elif invalid == "digest":
            info = staged.stat()
            staged.write_bytes(b"!" + staged.read_bytes()[1:])
            os.utime(staged, ns=(info.st_atime_ns, info.st_mtime_ns))
            self.assertEqual(
                files.report_file_identity(staged.stat()), pending["file_identity"]
            )
        elif invalid == "symlink":
            moved = staged.rename(report.with_name("moved-stage"))
            staged.symlink_to(moved)
        elif invalid == "hardlink":
            os.link(staged, report.with_name("linked-stage"))
        elif invalid == "destination link":
            moved = report.rename(report.with_name("moved-current"))
            report.symlink_to(moved)
        elif invalid == "attempt":
            trial.store.start_attempt(trial.job_id, "").finish("failed")
        else:
            response = trial.client.post(f"/api/jobs/{trial.job_id}/cancel")
            self.assertEqual(response.status_code, 202)
        original_entry = report.lstat().st_ino
        with patch.object(
            files, "install_staged_report", wraps=files.install_staged_report
        ) as install:
            trial.restart()
        install.assert_not_called()
        self.assertEqual(report.lstat().st_ino, original_entry)
        self.assertEqual(report.read_bytes(), OLD)
        self.assertIsNone(trial.publication())
        outcome = {"cancelled": "cancelled", "path": "failed"}.get(invalid, "queued")
        self.assertEqual(trial.store.get_job(trial.job_id)["status"], outcome)
        trial.assert_report_status(409)

    def test_stage_creation_refuses_a_preexisting_private_name(self):
        trial = self.new_job()
        report = report_path(trial)
        external = trial.root / "external.txt"
        external.write_bytes(OLD)
        token = "0" * 32
        collision = report.with_name(f"{files._REPORT_STAGE_PREFIX}{token}.tmp")
        collision.symlink_to(external)
        with patch.object(files.secrets, "token_hex", return_value=token):
            self.assertIsInstance(trial.execute_observing_error(), FileExistsError)
        self.assertTrue(collision.is_symlink())
        self.assertEqual(external.read_bytes(), OLD)
        self.assertFalse(report.exists())
        self.assertIsNone(trial.publication())
        trial.assert_report_status(409)

    def test_v8_pending_rows_survive_migration_and_use_only_the_current_name(self):
        v8 = database.MIGRATIONS[:8]
        for published in (False, True):
            with self.subTest(published=published):
                with patch.object(database, "MIGRATIONS", v8):
                    trial = self.new_job()
                self.assertEqual(trial.store.claim_next_job(), trial.job_id)
                recorder = trial.store.start_attempt(trial.job_id, "")
                step, _ = recorder.start("saving", "report")
                report = report_path(trial)
                report.write_bytes(OLD)
                text = "# Version 8 report\n"
                with files.stage_report(report.parent, text) as (job, name, info):
                    with trial.store.connect() as con:
                        con.execute(
                            "INSERT INTO report_publications VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?, '{}', 0, 0)",
                            (
                                trial.job_id,
                                recorder.run_id,
                                step,
                                trial.original_root.name,
                                "historic.md",
                                files.report_file_identity(info),
                                info.st_size,
                                hashlib.sha256(text.encode()).hexdigest(),
                            ),
                        )
                    if published:
                        files.install_staged_report(job, name)
                historical = dict(trial.publication())

                def break_migration(con):
                    database._add_report_staging_name(con)
                    raise sqlite3.OperationalError(
                        "simulated error after staging-name DDL"
                    )

                with (
                    patch.object(database, "MIGRATIONS", v8 + ((9, break_migration),)),
                    self.assertRaises(sqlite3.OperationalError),
                ):
                    database.initialize(trial.store.db_path)
                self.assertEqual(dict(trial.publication()), historical)
                with trial.store.connect() as con:
                    self.assertEqual(
                        con.execute(
                            "SELECT MAX(version) FROM schema_migrations"
                        ).fetchone()[0],
                        8,
                    )

                database.initialize(trial.store.db_path)
                self.assertEqual(
                    dict(trial.publication()), {**historical, "staging_name": None}
                )
                trial.restart()
                expected = (
                    ("done", "done", 200, text.encode())
                    if published
                    else ("queued", "interrupted", 409, OLD)
                )
                self.assertEqual(
                    trial.store.get_job(trial.job_id)["status"], expected[0]
                )
                self.assertEqual(trial.steps()[0]["status"], expected[1])
                trial.assert_report_status(expected[2])
                metrics = trial.client.get(f"/api/jobs/{trial.job_id}/metrics")
                self.assertEqual(metrics.status_code, 200)
                self.assertEqual(metrics.json["runs"][0]["provenance"], {})
                self.assertEqual(report.read_bytes(), expected[3])
                self.assertEqual(report.with_name(name).exists(), not published)
                self.assertEqual(trial.store.attempt_count(trial.job_id), 1)
                self.assertIsNone(trial.publication())

    def test_abrupt_exit_before_and_after_each_durable_publication_boundary(self):
        phases = (
            "archive link",
            "staged file sync",
            "before intent commit",
            "after intent commit",
            "rename",
            "directory sync",
            "before terminal commit",
            "after terminal commit",
        )
        repo = Path(__file__).resolve().parents[1]
        for index, boundary in enumerate(phases):
            with (
                self.subTest(boundary=boundary),
                tempfile.TemporaryDirectory() as temporary,
            ):
                root = Path(temporary)
                child = subprocess.run(
                    [sys.executable, __file__, "--crash", str(root), boundary],
                    cwd=repo,
                    env={**os.environ, "PYTHONPATH": str(repo)},
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
                self.assertEqual(child.returncode, 79, child.stderr)
                data_dir, job_id = json.loads((root / "location.json").read_text())
                store = JobStore(data_dir)
                with closing(store):
                    report = store.job_dir(job_id) / REPORT_FILE
                    archive = report.parent / "previous_reports" / ARCHIVE_NAME
                    old_entry = report.read_bytes() == OLD
                    self.assertEqual(old_entry, index < 4)
                    with store.connect() as con:
                        records = con.execute(
                            "SELECT * FROM report_publications"
                        ).fetchall()
                    self.assertEqual(len(records), int(3 <= index < 7))
                    if records:
                        pending = records[0]
                        expected_file = (
                            report.with_name(pending["staging_name"])
                            if old_entry
                            else report
                        )
                        self.assertEqual(
                            files.report_file_identity(expected_file.stat()),
                            pending["file_identity"],
                        )
                    self.assertEqual(
                        store.get_job(job_id)["status"],
                        "done" if index == 7 else "running",
                    )
                    self.assertEqual(archive.read_bytes(), OLD)
                    store.initialize()
                    job_status = "queued" if index < 3 else "done"
                    run_status = "interrupted" if index < 3 else "done"
                    self.assertEqual(store.get_job(job_id)["status"], job_status)
                    self.assertEqual(report.read_bytes() == OLD, index < 3)
                    self.assertEqual(store.attempt_count(job_id), 1)
                    metrics = store.metrics(job_id)
                    self.assertEqual(metrics["runs"][0]["status"], run_status)
                    self.assertEqual(metrics["steps"][0]["status"], run_status)
                    store.initialize()
                    self.assertEqual(store.metrics(job_id), metrics)
                    self.assertEqual(archive.read_bytes(), OLD)
                    if boundary == "archive link":
                        self.assert_interrupted_archive_cleanup(store, job_id, archive)

    def assert_interrupted_archive_cleanup(self, store, job_id, archive):
        [temporary] = archive.parent.glob(".archive-*.tmp")
        original = archive.stat()
        self.assertEqual(original.st_nlink, 2)
        self.assertEqual(temporary.stat().st_ino, original.st_ino)
        self.assertEqual(store.request_cancel(job_id), ("cancelled", "cancelled"))
        self.assertIsNone(store.delete_job(job_id))

        sync = os.fsync

        def fail_archive_sync(descriptor):
            if descriptor_path(descriptor) == archive.parent:
                raise OSError(errno.EIO, "Archive directory sync failed")
            sync(descriptor)

        with patch.object(files.os, "fsync", side_effect=fail_archive_sync):
            self.assertEqual(store.remove_files(job_id), "delete_files_failed")
        self.assertTrue(temporary.exists())
        self.assertEqual(archive.stat().st_nlink, 2)

        # A later cleanup failure leaves the recovered archive available with
        # its original bytes and inode. Repeating cleanup is safe.
        with patch.object(jobs.shutil, "rmtree", side_effect=PermissionError) as remove:
            remove.avoids_symlink_attacks = True
            for _ in range(2):
                self.assertEqual(store.remove_files(job_id), "delete_files_failed")
                self.assertEqual(list(archive.parent.iterdir()), [archive])
                self.assertEqual(archive.read_bytes(), OLD)
                current = archive.stat()
                self.assertEqual(current.st_nlink, 1)
                self.assertEqual(current.st_ino, original.st_ino)
                self.assertEqual(current.st_mtime_ns, original.st_mtime_ns)
        self.assertIsNone(store.remove_files(job_id))
        self.assertFalse(archive.parent.parent.exists())


def crash_at_boundary(root, boundary):
    """Stop a worker process without closing SQLite or running Python cleanup."""
    logging.disable(logging.CRITICAL)
    tempfile.tempdir = str(root)
    trial = new_trial()
    report = report_path(trial)
    report.write_bytes(OLD)
    (root / "location.json").write_text(
        json.dumps((str(trial.store.data_dir), trial.job_id))
    )
    fsync, link, rename = os.fsync, os.link, os.replace
    commit_count = 0

    def stop(label):
        if label == boundary:
            os._exit(79)

    def sync(descriptor):
        fsync(descriptor)
        path = descriptor_path(descriptor)
        if path.name.startswith(files._REPORT_STAGE_PREFIX):
            stop("staged file sync")
        if path == report.parent and report.read_bytes() != OLD:
            stop("directory sync")

    def publish_archive(*args, **kwargs):
        result = link(*args, **kwargs)
        stop("archive link")
        return result

    def publish_report(source, destination, **kwargs):
        result = rename(source, destination, **kwargs)
        if destination == REPORT_FILE:
            stop("rename")
        return result

    def commit(con, finish):
        nonlocal commit_count
        if synchronous(con) != 2:
            return finish()
        commit_count += 1
        transaction = "intent" if commit_count == 1 else "terminal"
        stop(f"before {transaction} commit")
        result = finish()
        stop(f"after {transaction} commit")
        return result

    with (
        patch.object(os, "fsync", side_effect=sync),
        patch.object(os, "link", side_effect=publish_archive),
        patch.object(os, "replace", side_effect=publish_report),
        observe_commits(commit),
    ):
        trial.execute()
    raise AssertionError(f"Process-exit boundary was not reached: {boundary}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--crash":
        crash_at_boundary(Path(sys.argv[2]), sys.argv[3])
    else:
        unittest.main()
