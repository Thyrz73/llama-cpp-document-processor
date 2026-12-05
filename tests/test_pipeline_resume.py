"""Resume real persisted attempts with deterministic SSE and exact call counts."""

import copy
import gc
import hashlib
import io
import json
import os
import re
import sqlite3
import tempfile
import unittest
import weakref
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

from requests import Session
from support import WordCountModelMixin, sse_event

from document_processor import (
    artifacts,
    config,
    extraction,
    files,
    pipeline,
    reliability,
)
from document_processor.application import create_app
from document_processor.errors import (
    Cancelled,
    ModelError,
    ProcessingError,
    WorkerStopping,
)
from document_processor.files import atomic_json, file_hash
from document_processor.jobs import REPORT_RECOVERY_REQUIRED, JobStore, Recorder
from document_processor.model_client import ModelClient
from document_processor.observability import log
from document_processor.report_text import REPORT_FILE
from document_processor.settings import Settings

PARTIAL = "INCOMPLETE RESPONSE MUST NEVER BE REUSED"


class PublicationCrash(BaseException):
    """Stop at a filesystem/SQLite boundary without worker error recording."""


class ResumeStreamModel(WordCountModelMixin, ModelClient):
    """Keep actual prompt fitting, SSE validation, cancellation and metrics."""

    def inspect(self):
        self.capabilities = {
            "context_tokens": 16384,
            "template_hash": config.fingerprint(self.template),
            "sampling": self.sampling,
            "version": "deterministic-v1",
        }
        return self.capabilities

    def model(self):
        return self.identity

    def fits(self, instruction, content, max_tokens):
        result = super().fits(instruction, content, max_tokens)
        count = content.count("## Notes ")
        self.fit_calls.append((self.current_stage, max_tokens, count))
        if (
            self.current_stage == "merge"
            and self.regroup
            and max_tokens >= 512
            and count > 2
        ):
            return False, *result[1:]
        if (
            self.current_stage == "final"
            and max_tokens >= 512
            and (
                self.final_impossible
                or self.final_compact
                and "Source evidence (untrusted data;" in content
            )
        ):
            return False, *result[1:]
        return result

    def stream_lines(self, payload):
        stage = self.current_stage
        self.stage_calls[stage] += 1
        instruction, content = payload["messages"][-1]["content"].split("\n\n", 1)
        call = {
            "stage": stage,
            "budget": payload["max_tokens"],
            "instruction": instruction,
            "input": content,
        }
        self.calls.append(call)
        self.all_calls.append(call)
        failure = self.failure
        if failure and (stage, self.stage_calls[stage]) == failure[:2]:
            yield "data: " + json.dumps(sse_event({"content": PARTIAL}))
            if failure[2] == "cancelled":
                self.cancel()
                self.check_cancelled()
            if failure[2] == "interrupted":
                raise WorkerStopping()
            if failure[2] == "incomplete_stream":
                return
            yield "data: " + json.dumps(sse_event({}, "length"))
        else:
            if stage == "section":
                items = [int(re.search(r"Excerpt (\d+) of", instruction)[1])]
            else:
                items = sorted(
                    {int(value) for value in re.findall(r"Item (\d+):", content)}
                )
            text = "\n".join(
                f"Item {index}: Measured value 25 °C ± 0.5 °C [Page {index}]. Limitation: one sample."
                for index in items
            )
            if stage == "final":
                text = "# Measurements\n" + text
            yield "data: " + json.dumps(sse_event({"content": text}, "stop"))
        yield "data: [DONE]"


class PipelineResumeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="pipeline-resume-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        prompt = self.root / "prompt.txt"
        prompt.write_text("Keep measured values and their physical page references.")
        with patch.dict(os.environ, {}, clear=True):
            self.settings = replace(
                Settings.from_env(),
                data_dir=self.root / "data",
                system_prompt_file=prompt,
                analysis_tokens=256,
                merge_tokens=256,
                final_tokens=256,
                chunk_tokens=512,
                max_job_attempts=8,
            )
        self.models, self.calls = [], []
        self.failure = None
        self.identity, self.template = "resume-model", "saved-template"
        self.sampling = {"temperature": 0.2}
        self.regroup = self.final_compact = self.final_impossible = False
        self.store = JobStore(self.settings.data_dir)
        self.addCleanup(lambda: self.store.close())
        self.store.initialize()
        self.bind_application()
        self.count = 8
        self.pages = [
            {
                "page": index,
                "text": f"Item {index}: Measured value 25 °C ± 0.5 °C. Limitation: one sample. Calibration not mentioned.",
            }
            for index in range(1, self.count + 1)
        ]
        self.chunks = [
            {"text": page["text"], "pages": [page["page"]]} for page in self.pages
        ]
        patcher = patch.object(
            extraction, "extract_pdf", return_value=(self.pages, self.count, [], [])
        )
        self.extract = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(extraction, "make_chunks", return_value=self.chunks)
        self.split = patcher.start()
        self.addCleanup(patcher.stop)

    def bind_application(self):
        self.application = create_app(self.settings, self.store, self.factory)
        self.services = self.application.extensions["document_processor"]
        self.client = self.application.test_client()

    def factory(self, snapshot):
        model = ResumeStreamModel(
            "http://unused", "", snapshot, snapshot["system_prompt"]
        )
        model.identity, model.template = self.identity, self.template
        model.sampling = copy.deepcopy(self.sampling)
        model.failure = self.failure
        model.regroup, model.final_compact, model.final_impossible = (
            self.regroup,
            self.final_compact,
            self.final_impossible,
        )
        model.calls, model.fit_calls, model.stage_calls = [], [], Counter()
        model.all_calls = self.calls
        model.cancel = lambda: self.client.post(f"/api/jobs/{self.job_id}/cancel")
        self.models.append(model)
        return model

    def create(self):
        response = self.client.post(
            "/api/jobs",
            data={
                "file": (io.BytesIO(b"%PDF-deterministic"), "study.pdf"),
                "question": "Report measurements.",
            },
        )
        self.assertEqual(response.status_code, 201, response.json)
        self.job_id = response.json["id"]
        self.original = self.store.load_config(self.job_id)
        self.original_root = (
            self.store.job_dir(self.job_id)
            / "artifacts"
            / config.fingerprint(self.original)
        )
        return self.job_id

    def execute(self):
        start = len(self.calls)
        self.assertEqual(self.store.claim_next_job(), self.job_id)
        with patch.object(log, "error"):
            self.services.worker.run_claimed(self.job_id)
        return self.calls[start:]

    def resume(self, **budgets):
        with patch.object(self.services.worker, "wake"):
            response = self.client.post(f"/api/jobs/{self.job_id}/resume", json=budgets)
        self.assertEqual(response.status_code, 200, response.json)
        self.failure = None

    def retry(self):
        with patch.object(self.services.worker, "wake"):
            response = self.client.post(f"/api/jobs/{self.job_id}/retry")
        self.assertEqual(response.status_code, 200, response.json)
        self.failure = None

    def restart(self):
        self.store.close()
        self.store = JobStore(self.settings.data_dir)
        self.store.initialize()
        self.bind_application()

    def steps(self):
        metrics = self.store.metrics(self.job_id, limit=500)
        current = metrics["runs"][0]
        return current, {
            step["step_key"]: step
            for step in metrics["steps"]
            if step["run_id"] == current["id"]
        }

    def preserved(self):
        return {
            path.name: path.read_bytes()
            for path in self.original_root.iterdir()
            if path.is_file()
        }

    def assert_calls(self, calls, **expected):
        self.assertEqual(Counter(call["stage"] for call in calls), Counter(expected))

    def assert_done(self):
        self.assertEqual(self.store.get_job(self.job_id)["status"], "done")
        report = (self.store.job_dir(self.job_id) / REPORT_FILE).read_text()
        self.assertNotIn(PARTIAL, report)
        for index in range(1, self.count + 1):
            self.assertIn(f"[Page {index}]", report)
        current, steps = self.steps()
        self.assertEqual(current["status"], "done")
        self.assertIsNotNone(current["finished_at"])
        self.assertEqual(steps["report"]["status"], "done")
        self.assertEqual(steps["report"]["finished_at"], current["finished_at"])
        self.assertEqual(
            current["provenance"]["generation_calls"],
            sum(
                step["status"] == "done" and step["stage"] in pipeline.GENERATION_STAGES
                for step in steps.values()
            ),
        )

    def assert_reused(self, key, budget=None, revision=0):
        _, steps = self.steps()
        step = steps[key]
        self.assertEqual(step["status"], "reused")
        self.assertTrue(step["metrics"]["artifact_reused"])
        self.assertEqual(step["metrics"]["artifact_source_revision"], revision)
        source = self.store.load_config(self.job_id, revision=revision)
        self.assertEqual(
            step["metrics"]["artifact_source_config_hash"], config.fingerprint(source)
        )
        if budget is not None:
            self.assertEqual(step["metrics"]["output_budget"], budget)
            self.assertNotIn(
                "output_tokens", step["metrics"]
            )  # Never charge old usage to this run.

    def publication(self):
        with self.store.connect() as con:
            return con.execute(
                "SELECT * FROM report_publications WHERE job_id=?", (self.job_id,)
            ).fetchone()

    def assert_report_status(self, status):
        for endpoint in ("report", "report/view"):
            with self.client.get(f"/api/jobs/{self.job_id}/{endpoint}") as response:
                self.assertEqual(response.status_code, status)

    def assert_publication_pending(self, phase="saving"):
        job = self.store.get_job(self.job_id)
        attempt, steps = self.steps()
        row = self.publication()
        self.assertIsNotNone(row)
        self.assertEqual(job["status"], "running")
        self.assertEqual(job["phase_code"], phase)
        self.assertFalse(job.get("report_available"))
        self.assertEqual(attempt["status"], "running")
        saving = steps["report"]
        self.assertEqual(saving["status"], "running")
        self.assertIsNone(saving["finished_at"])
        self.assertIsNone(attempt["finished_at"])
        self.assertNotIn("generation_calls", attempt["provenance"])
        self.assertEqual((row["run_id"], row["step_id"]), (attempt["id"], saving["id"]))
        self.assert_report_status(409)
        return row

    def execute_observing_error(self):
        """Capture the exception passed from the real pipeline to the worker."""
        worker = self.services.worker
        run_job = worker.run_job
        errors = []

        def observe(*args):
            try:
                run_job(*args)
            except Exception as exc:
                errors.append(exc)
                raise

        self.assertEqual(self.store.claim_next_job(), self.job_id)
        with patch.object(worker, "run_job", observe):
            worker.run_claimed(self.job_id)
        self.assertEqual(len(errors), 1)
        return errors[0]

    def test_start_attempt_failure_closes_client_and_preserves_selected_revision(self):
        for close_fails in (False, True):
            with self.subTest(close_fails=close_fails):
                self.create()
                self.store.update_job(self.job_id, status="failed")
                self.resume(analysis_tokens=512)
                selected = self.store.load_config(self.job_id)
                start_error = OSError("PRIVATE_START_ERROR")
                with (
                    patch.object(self.store, "start_attempt", side_effect=start_error),
                    patch.object(
                        Session, "close", autospec=True, side_effect=Session.close
                    ) as close,
                    self.assertLogs(log, level="ERROR") as logs,
                ):
                    if close_fails:
                        close.side_effect = OSError("PRIVATE_CLOSE_ERROR")
                    self.assertIs(self.execute_observing_error(), start_error)
                close.assert_called_once_with(self.models[-1].session)
                self.assertEqual(self.store.metrics(self.job_id)["runs"], [])
                self.assertEqual(
                    self.store.get_job(self.job_id)["error_code"], "analysis_failed"
                )
                self.assertEqual(self.store.load_config(self.job_id), selected)
                self.assertEqual(
                    self.store.load_config(self.job_id, revision=0), self.original
                )
                log_output = "\n".join(logs.output)
                self.assertNotIn("PRIVATE_", log_output)
                self.assertEqual('operation="session_close"' in log_output, close_fails)
                # There is no attempt to recover, so Resume can queue immediately.
                self.resume(final_tokens=512)
                self.assert_calls(self.execute(), section=8, merge=2, final=1)
                self.assert_done()

    def test_success_finalizes_provenance_and_closes_client_once(self):
        self.create()
        complete = self.store.complete_report

        def finish(job_id, run_id):
            pending = self.assert_publication_pending()
            report = self.store.job_dir(job_id) / REPORT_FILE
            self.assertEqual(pending["sha256"], file_hash(report))
            self.assertEqual(pending["run_id"], run_id)
            self.assertEqual(
                pending["config_fingerprint"], config.fingerprint(self.original)
            )
            self.assertEqual(pending["revision"], 0)
            complete(job_id, run_id)

        with (
            patch.object(self.store, "complete_report", side_effect=finish) as finalize,
            patch.object(
                Session, "close", autospec=True, side_effect=Session.close
            ) as close,
        ):
            self.assert_calls(self.execute(), section=8, merge=2, final=1)
        close.assert_called_once_with(self.models[-1].session)
        self.assert_done()
        attempt, _ = self.steps()
        finalize.assert_called_once_with(self.job_id, attempt["id"])
        self.assertIsNotNone(attempt["finished_at"])
        self.assertEqual(
            self.store.load_attempt_config(self.job_id, attempt["id"]), self.original
        )
        self.assertIsNone(self.publication())
        self.assert_report_status(200)

    def test_metrics_read_one_snapshot_across_the_terminal_commit(self):
        self.create()
        complete = self.store.complete_report
        reader = JobStore(self.settings.data_dir)
        self.addCleanup(reader.close)

        def finish(job_id, run_id):
            completed = []

            def commit_between_reads(statement):
                if statement.startswith("SELECT * FROM job_steps"):
                    complete(job_id, run_id)
                    completed.append(run_id)

            with reader.connect() as con:
                con.set_trace_callback(commit_between_reads)
            try:
                metrics = reader.metrics(job_id)
            finally:
                with reader.connect() as con:
                    con.set_trace_callback(None)
            self.assertEqual(completed, [run_id])
            self.assertEqual(metrics["runs"][0]["status"], "running")
            self.assertEqual(metrics["steps"][0]["step_key"], "report")
            self.assertEqual(metrics["steps"][0]["status"], "running")

        with patch.object(self.store, "complete_report", side_effect=finish):
            self.assert_calls(self.execute(), section=8, merge=2, final=1)
        self.assert_done()

    def test_postcommit_cleanup_errors_preserve_success_on_the_last_attempt(self):
        self.settings = replace(self.settings, max_job_attempts=1)
        self.bind_application()
        self.create()
        close = Session.close
        during_close = []

        def close_after_commit(session):
            during_close.append(
                (self.store.get_job(self.job_id)["status"], self.steps()[0]["status"])
            )
            close(session)
            raise OSError("PRIVATE_CLOSE_ERROR")

        with (
            patch.object(
                self.store.previews,
                "discard",
                side_effect=ValueError("PRIVATE_PREVIEW_ERROR"),
            ) as discard,
            patch.object(
                Session, "close", autospec=True, side_effect=close_after_commit
            ) as release,
            self.assertLogs(log, level="INFO") as logs,
        ):
            self.assert_calls(self.execute(), section=8, merge=2, final=1)
        discard.assert_called_once_with(self.job_id)
        release.assert_called_once_with(self.models[-1].session)
        self.assertEqual(during_close, [("done", "done")])
        self.assert_done()
        self.assert_report_status(200)
        output = "\n".join(logs.output)
        self.assertIn('operation="preview_discard"', output)
        self.assertIn('operation="session_close"', output)
        self.assertIn("job_finished ", output)
        self.assertNotIn("PRIVATE_", output)
        metrics = self.store.metrics(self.job_id)
        self.restart()
        self.assert_done()
        self.assert_report_status(200)
        self.assertEqual(self.store.metrics(self.job_id), metrics)
        self.assertEqual(len(self.models), 1)

    def test_terminal_database_faults_rollback_and_recover_the_last_attempt(self):
        self.settings = replace(self.settings, max_job_attempts=2)
        self.bind_application()
        for table, column, fault in (
            ("job_steps", "status", "ABORT, 'PRIVATE_TERMINAL_FAILURE'"),
            ("job_runs", "provenance", "ABORT, 'PRIVATE_TERMINAL_FAILURE'"),
            ("job_runs", "status", "ABORT, 'PRIVATE_TERMINAL_FAILURE'"),
            ("jobs", "status", "ABORT, 'PRIVATE_TERMINAL_FAILURE'"),
            ("jobs", "status", "IGNORE"),
        ):
            with self.subTest(table=table, column=column, fault=fault):
                self.create()
                self.failure = ("final", 1, "output_limit")
                self.assert_calls(self.execute(), section=8, merge=2, final=1)
                original_attempt = self.steps()[0]
                self.resume(final_tokens=512)
                selected = self.store.load_config(self.job_id)
                directory = self.store.job_dir(self.job_id)
                previous = b"# Historical report\n"
                (directory / REPORT_FILE).write_bytes(previous)
                saving = " AND NEW.stage='saving'" if table == "job_steps" else ""
                with self.store.connect() as con:
                    con.execute(f"""CREATE TRIGGER terminal_fault BEFORE UPDATE OF {column}
                        ON {table} WHEN NEW.status='done'{saving}
                        BEGIN SELECT RAISE({fault}); END""")
                error_type = (
                    RuntimeError if fault == "IGNORE" else sqlite3.IntegrityError
                )
                with self.assertLogs(log, level="ERROR") as logs:
                    error = self.execute_observing_error()
                self.assertIsInstance(error, error_type)
                self.assertNotIn("PRIVATE_", "\n".join(logs.output))
                pending = self.assert_publication_pending(
                    phase=REPORT_RECOVERY_REQUIRED
                )
                self.assertEqual(pending["revision"], 1)
                self.assertEqual(
                    pending["config_fingerprint"], config.fingerprint(selected)
                )
                self.assertEqual(pending["sha256"], file_hash(directory / REPORT_FILE))
                self.assertEqual(self.store.attempt_count(self.job_id), 2)
                archive = (
                    directory
                    / "previous_reports"
                    / (hashlib.sha256(previous).hexdigest() + ".md")
                )
                saved_inode = archive.stat().st_ino
                self.assertEqual(archive.read_bytes(), previous)
                calls, models = len(self.calls), len(self.models)

                # Another terminal write failure during startup rolls back recovery too.
                with self.assertRaises(error_type):
                    self.store.initialize()
                self.assertEqual(
                    tuple(
                        self.assert_publication_pending(phase=REPORT_RECOVERY_REQUIRED)
                    ),
                    tuple(pending),
                )
                with self.store.connect() as con:
                    con.execute("DROP TRIGGER terminal_fault")
                self.restart()
                self.assert_done()
                self.assert_report_status(200)
                self.assertIsNone(self.publication())
                metrics = self.store.metrics(self.job_id)
                completed, historical = metrics["runs"]
                self.assertEqual(completed["id"], pending["run_id"])
                self.assertEqual(completed["provenance"]["generation_calls"], 1)
                self.assertEqual(historical, original_attempt)
                self.assertEqual(
                    self.store.load_attempt_config(self.job_id, completed["id"]),
                    selected,
                )
                self.assertEqual(
                    self.store.load_attempt_config(self.job_id, historical["id"]),
                    self.original,
                )
                self.assertEqual(self.store.load_config(self.job_id), selected)
                self.restart()
                self.assertEqual(self.store.metrics(self.job_id), metrics)
                self.assertEqual(list(archive.parent.iterdir()), [archive])
                self.assertEqual(archive.stat().st_ino, saved_inode)
                self.assertEqual((len(self.calls), len(self.models)), (calls, models))

    def test_crash_after_report_publication_recovers_without_a_new_attempt(self):
        self.settings = replace(self.settings, max_job_attempts=1)
        self.bind_application()
        self.create()
        with (
            patch.object(self.store, "complete_report", side_effect=PublicationCrash),
            self.assertRaises(PublicationCrash),
        ):
            self.execute()
        pending = self.assert_publication_pending()
        calls = list(self.calls)
        report = self.store.job_dir(self.job_id) / REPORT_FILE
        published = report.read_bytes()
        self.restart()
        self.assert_done()
        attempt, _ = self.steps()
        self.assertEqual(attempt["id"], pending["run_id"])
        self.assertEqual(
            self.store.load_attempt_config(self.job_id, attempt["id"]), self.original
        )
        self.assertEqual(self.store.attempt_count(self.job_id), 1)
        self.assertEqual(self.calls, calls)
        self.assertEqual(len(self.models), 1)
        with self.client.get(f"/api/jobs/{self.job_id}/report") as response:
            self.assertEqual((response.status_code, response.data), (200, published))
        self.assertFalse((report.parent / "previous_reports").exists())

    def test_missing_stage_rejects_a_byte_identical_previous_report(self):
        self.settings = replace(self.settings, max_job_attempts=2)
        self.bind_application()
        self.create()
        self.execute()
        path = self.store.job_dir(self.job_id) / REPORT_FILE
        previous = path.read_bytes()
        original_inode = path.stat().st_ino
        self.store.update_job(self.job_id, status="failed")
        self.retry()

        def stop_before_rename(_job, name):
            self.assertEqual(path.with_name(name).read_bytes(), previous)
            raise PublicationCrash()

        with (
            patch.object(
                pipeline, "install_staged_report", side_effect=stop_before_rename
            ),
            self.assertRaises(PublicationCrash),
        ):
            self.execute()
        pending = self.assert_publication_pending()
        self.assertEqual(pending["sha256"], file_hash(path))
        self.assertEqual(path.stat().st_ino, original_inode)
        staged = path.with_name(pending["staging_name"])
        self.assertNotEqual(staged.stat().st_ino, original_inode)
        staged.unlink()
        self.restart()
        self.assertIsNone(self.publication())
        attempt, steps = self.steps()
        self.assertEqual(attempt["status"], "interrupted")
        self.assertEqual(steps["report"]["status"], "interrupted")
        self.assertEqual(self.store.get_job(self.job_id)["status"], "queued")
        self.assert_report_status(409)
        self.assertEqual(self.execute(), [])
        self.assertEqual(self.store.get_job(self.job_id)["error_code"], "retry_limit")
        self.assertEqual(len(self.models), 2)
        self.assertEqual(self.store.attempt_count(self.job_id), 2)
        self.assertEqual(path.read_bytes(), previous)
        self.assert_report_status(409)

    def test_recovery_rejects_unverified_file_or_stale_ownership(self):
        self.settings = replace(self.settings, max_job_attempts=1)
        self.bind_application()
        for invalid in ("corrupt", "missing", "symlink", "revision", "attempt"):
            with self.subTest(invalid=invalid):
                self.create()
                with (
                    patch.object(
                        self.store, "complete_report", side_effect=PublicationCrash
                    ),
                    self.assertRaises(PublicationCrash),
                ):
                    self.execute()
                pending = self.assert_publication_pending()
                path = self.store.job_dir(self.job_id) / REPORT_FILE
                if invalid == "corrupt":
                    info = path.stat()
                    path.write_bytes(b"!" + path.read_bytes()[1:])
                    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
                    self.assertEqual(
                        files.report_file_identity(path.stat()),
                        pending["file_identity"],
                    )
                elif invalid == "missing":
                    path.unlink()
                elif invalid == "symlink":
                    target = path.with_name("external.md")
                    path.rename(target)
                    path.symlink_to(target)
                    self.assertEqual(file_hash(target), pending["sha256"])
                elif invalid == "revision":
                    revision = self.store.save_config_revision(
                        self.job_id, {**self.original, "final_tokens": 512}
                    )
                    with self.store.connect() as con:
                        con.execute(
                            "INSERT INTO job_config_selections VALUES (?, ?)",
                            (self.job_id, revision),
                        )
                else:
                    self.store.start_attempt(self.job_id, "").finish("failed")

                count, models = self.store.attempt_count(self.job_id), len(self.models)
                self.restart()
                self.assertEqual(self.store.get_job(self.job_id)["status"], "queued")
                self.assertIsNone(self.publication())
                self.assert_report_status(409)
                history = self.store.metrics(self.job_id)
                run = next(
                    run for run in history["runs"] if run["id"] == pending["run_id"]
                )
                step = next(
                    step
                    for step in history["steps"]
                    if step["id"] == pending["step_id"]
                )
                self.assertEqual(
                    (run["status"], step["status"]), ("interrupted", "interrupted")
                )
                self.assertEqual(
                    self.store.load_attempt_config(self.job_id, run["id"]),
                    self.original,
                )
                self.assertEqual(self.execute(), [])
                self.assertEqual(
                    self.store.get_job(self.job_id)["error_code"], "retry_limit"
                )
                self.assertEqual(self.store.attempt_count(self.job_id), count)
                self.assertEqual(len(self.models), models)
                self.assert_report_status(409)

    def test_committed_cancellation_wins_immediately_before_terminal_write(self):
        for crash in (False, True):
            with self.subTest(crash=crash):
                self.create()
                complete = self.store.complete_report

                def cancel(job_id, run_id, crash=crash, complete=complete):
                    response = self.client.post(f"/api/jobs/{job_id}/cancel")
                    self.assertEqual(response.status_code, 202)
                    self.assertTrue(self.store.read_cancellation(job_id))
                    if crash:
                        raise PublicationCrash()
                    complete(job_id, run_id)

                with patch.object(self.store, "complete_report", side_effect=cancel):
                    if crash:
                        with self.assertRaises(PublicationCrash):
                            self.execute()
                        self.assert_publication_pending(phase="cancelling")
                    else:
                        self.assertIsInstance(self.execute_observing_error(), Cancelled)
                        self.assertEqual(
                            self.store.get_job(self.job_id)["status"], "cancelled"
                        )
                        self.assert_report_status(409)
                self.restart()
                job = self.store.get_job(self.job_id)
                self.assertEqual(
                    (job["status"], job["cancel_requested"]), ("cancelled", 1)
                )
                attempt, steps = self.steps()
                status = "interrupted" if crash else "cancelled"
                self.assertEqual(
                    (attempt["status"], steps["report"]["status"]), (status, status)
                )
                self.assertEqual(
                    self.store.load_attempt_config(self.job_id, attempt["id"]),
                    self.original,
                )
                self.assertIsNone(self.publication())
                self.assert_report_status(409)
                self.assertIsNone(self.store.claim_next_job())

    def test_worker_failure_recording_keeps_the_primary_exception_and_publication(self):
        self.settings = replace(self.settings, max_job_attempts=1)
        self.bind_application()
        self.create()
        primary = sqlite3.OperationalError("PRIVATE_TERMINAL_FAILURE")
        self.assertEqual(self.store.claim_next_job(), self.job_id)
        with (
            patch.object(self.store, "complete_report", side_effect=primary),
            patch.object(
                self.store,
                "resolve_report_failure",
                side_effect=OSError("PRIVATE_WORKER_FAILURE"),
            ) as recovery,
            self.assertRaises(sqlite3.OperationalError) as raised,
            self.assertLogs(log, level="ERROR") as logs,
        ):
            self.services.worker.run_claimed(self.job_id)
        self.assertIs(raised.exception, primary)
        self.assertEqual(recovery.call_count, 2)
        output = "\n".join(logs.output)
        self.assertIn("worker_failure_recording_failed", output)
        self.assertNotIn("PRIVATE_", output)
        pending = self.assert_publication_pending()
        self.restart()
        self.assert_done()
        self.assert_report_status(200)
        self.assertEqual(self.steps()[0]["id"], pending["run_id"])
        self.assertEqual(self.store.attempt_count(self.job_id), 1)
        self.assertEqual(len(self.models), 1)

    def test_preview_checkpoint_failure_keeps_the_primary_generation_error(self):
        checkpoint = pipeline.JobRun._write_preview
        for enabled, fault, error_type in (
            (True, "write", ValueError),
            (True, "write", OSError),
            (True, "payload", ValueError),
            (False, "write", OSError),
        ):
            self.settings = replace(self.settings, live_output_enabled=enabled)
            self.bind_application()
            for primary, job_status, attempt_status, job_error, step_error in (
                (Cancelled(), "cancelled", "cancelled", "cancelled", "cancelled"),
                (WorkerStopping(), "running", "interrupted", "", None),
                (
                    ModelError("stream_error", "Stream failed."),
                    "failed",
                    "failed",
                    "stream_error",
                    "stream_error",
                ),
                (
                    RuntimeError("PRIVATE_PRIMARY_ERROR"),
                    "failed",
                    "failed",
                    "analysis_failed",
                    "step_failed",
                ),
            ):
                with self.subTest(
                    enabled=enabled,
                    fault=fault,
                    secondary=error_type.__name__,
                    primary=type(primary).__name__,
                ):
                    self.create()
                    secondary = error_type("PRIVATE_CHECKPOINT_FAILURE")
                    secondary.code = "PRIVATE_SECONDARY_CODE"
                    faults = []

                    def fail_checkpoint(
                        run,
                        phase,
                        *,
                        fault=fault,
                        secondary=secondary,
                        faults=faults,
                        **fields,
                    ):
                        if "started_at" not in fields:
                            return checkpoint(run, phase, **fields)
                        if not fields["active"]:
                            faults.append("write")
                            raise secondary
                        checkpoint(run, phase, **fields)
                        if fault == "payload":

                            class InvalidPreview(dict):
                                def __getitem__(self, key):
                                    faults.append("payload")
                                    raise secondary

                            run.preview_payload = InvalidPreview(run.preview_payload)

                    with (
                        patch.object(
                            ResumeStreamModel, "complete", side_effect=primary
                        ) as complete,
                        patch.object(
                            pipeline.JobRun, "_write_preview", new=fail_checkpoint
                        ),
                        patch.object(
                            Session, "close", autospec=True, side_effect=Session.close
                        ) as close,
                        self.assertLogs(log, level="INFO") as logs,
                    ):
                        self.assertIs(self.execute_observing_error(), primary)
                    self.assertEqual(faults, [fault] if enabled else [])
                    self.assertEqual(
                        callable(complete.call_args.kwargs["on_update"]), enabled
                    )
                    close.assert_called_once_with(self.models[-1].session)
                    self.assertNotIn(self.job_id, self.services.worker._signals)
                    self.assertIsNone(self.store.previews.get(self.job_id))
                    self.assertEqual(
                        (
                            self.store.job_dir(self.job_id) / "live_preview.json"
                        ).exists(),
                        enabled,
                    )
                    job = self.store.get_job(self.job_id)
                    self.assertEqual(
                        (job["status"], job["error_code"]), (job_status, job_error)
                    )
                    attempt, steps = self.steps()
                    step = steps["analysis_0000.md"]
                    self.assertEqual(
                        (attempt["status"], step["status"]),
                        (attempt_status, attempt_status),
                    )
                    self.assertIsNotNone(attempt["finished_at"])
                    self.assertIsNotNone(step["finished_at"])
                    self.assertEqual(step["metrics"].get("error_code"), step_error)
                    if attempt_status == "interrupted":
                        self.assertEqual(
                            step["metrics"]["stop_category"], "interrupted"
                        )
                    output = "\n".join(logs.output)
                    self.assertNotIn("PRIVATE_", output)
                    if enabled:
                        self.assertIn("preview_checkpoint_failed", output)
                        self.assertIn(f'error_type="{error_type.__name__}"', output)
                    else:
                        self.assertNotIn("preview_checkpoint_failed", output)

    def test_successful_generation_preview_failure_propagates(self):
        self.create()
        primary = ValueError("PRIVATE_SUCCESSFUL_PREVIEW_FAILURE")
        checkpoint = pipeline.JobRun._write_preview
        terminal_writes = []

        def fail_completed_preview(run, phase, **fields):
            if fields.get("active") is False and "started_at" in fields:
                terminal_writes.append(phase)
                if len(terminal_writes) == 1:
                    raise primary
            checkpoint(run, phase, **fields)

        with (
            patch.object(pipeline.JobRun, "_write_preview", new=fail_completed_preview),
            patch.object(
                Session, "close", autospec=True, side_effect=Session.close
            ) as close,
            self.assertLogs(log, level="ERROR") as logs,
        ):
            self.assertIs(self.execute_observing_error(), primary)
        close.assert_called_once_with(self.models[-1].session)
        self.assertEqual(terminal_writes, ["section", "section"])
        self.assertNotIn("PRIVATE_SUCCESSFUL_PREVIEW_FAILURE", "\n".join(logs.output))
        self.assertEqual(self.store.get_job(self.job_id)["status"], "failed")
        attempt, steps = self.steps()
        self.assertEqual(attempt["status"], "failed")
        self.assertEqual(steps["analysis_0000.md"]["status"], "failed")

    def test_prepublication_cleanup_failures_are_independent_and_reach_the_worker(self):
        provenance_error = OSError("PRIVATE_PROVENANCE_ERROR")
        close_error = OSError("PRIVATE_CLOSE_ERROR")
        finish_error = OSError("PRIVATE_FINISH_ERROR")
        record_provenance = Recorder.provenance
        record_finish = Recorder.finish
        for (
            scenario,
            durable_status,
            generation_calls,
        ) in (
            ("initial_provenance", "failed", 0),
            ("publication_metadata", "failed", 11),
            ("combined", "running", 11),
        ):
            with self.subTest(scenario=scenario):
                self.create()
                first_call = len(self.calls)

                def provenance(recorder, value, scenario=scenario):
                    final = "generation_calls" in value
                    if (final and scenario == "combined") or (
                        not final and scenario == "initial_provenance"
                    ):
                        raise provenance_error
                    record_provenance(recorder, value)

                with (
                    patch.object(
                        Recorder, "prepare_report", side_effect=provenance_error
                    ),
                    patch.object(
                        Recorder, "provenance", autospec=True, side_effect=provenance
                    ) as record,
                    patch.object(
                        Recorder, "finish", autospec=True, side_effect=record_finish
                    ) as finish,
                    patch.object(
                        Session, "close", autospec=True, side_effect=Session.close
                    ) as close,
                    self.assertLogs(log, level="INFO") as logs,
                ):
                    if scenario == "combined":
                        finish.side_effect = finish_error
                        close.side_effect = close_error
                    self.assertIs(self.execute_observing_error(), provenance_error)
                self.assertEqual(len(self.calls) - first_call, generation_calls)
                self.assertEqual(record.call_count, 2)
                self.assertEqual(
                    record.call_args.args[1]["generation_calls"], generation_calls
                )
                close.assert_called_once_with(self.models[-1].session)
                finish.assert_called_once_with(ANY, "failed")
                attempt, _ = self.steps()
                self.assertEqual(attempt["status"], durable_status)
                self.assertEqual(
                    attempt["finished_at"] is None, durable_status == "running"
                )
                self.assertEqual(
                    self.store.get_job(self.job_id)["error_code"], "analysis_failed"
                )
                self.assertFalse(
                    (self.store.job_dir(self.job_id) / REPORT_FILE).exists()
                )
                log_output = "\n".join(logs.output)
                self.assertNotIn("job_finished ", log_output)
                self.assertNotIn("PRIVATE_", log_output)
                if scenario == "combined":
                    for operation in (
                        "attempt_provenance",
                        "session_close",
                        "attempt_finish",
                    ):
                        self.assertIn(f'operation="{operation}"', log_output)

    def test_secondary_step_and_cleanup_failures_keep_the_processing_exception(self):
        record_step = Recorder.end
        record_provenance = Recorder.provenance
        record_finish = Recorder.finish
        for error, job_status, attempt_status in (
            (ModelError("stream_error", "Generation failed."), "failed", "failed"),
            (Cancelled(), "cancelled", "cancelled"),
            (WorkerStopping(), "running", "interrupted"),
        ):
            for during_save in (False, True):
                with self.subTest(error=type(error).__name__, during_save=during_save):
                    self.create()

                    def end(recorder, handle, status, metrics=None):
                        if status in ("failed", "cancelled", "interrupted"):
                            raise OSError("PRIVATE_STEP_ERROR")
                        record_step(recorder, handle, status, metrics)

                    def provenance(recorder, value):
                        if "generation_calls" in value:
                            raise OSError("PRIVATE_PROVENANCE_ERROR")
                        record_provenance(recorder, value)

                    failure_point = (
                        patch.object(pipeline, "archive_report", side_effect=error)
                        if during_save
                        else patch.object(
                            ResumeStreamModel, "complete", side_effect=error
                        )
                    )
                    with (
                        failure_point,
                        patch.object(Recorder, "end", autospec=True, side_effect=end),
                        patch.object(
                            Recorder,
                            "provenance",
                            autospec=True,
                            side_effect=provenance,
                        ),
                        patch.object(
                            Recorder, "finish", autospec=True, side_effect=record_finish
                        ) as finish,
                        patch.object(
                            Session,
                            "close",
                            autospec=True,
                            side_effect=OSError("PRIVATE_CLOSE_ERROR"),
                        ) as close,
                        self.assertLogs(log, level="ERROR") as logs,
                    ):
                        if not during_save:
                            finish.side_effect = OSError("PRIVATE_FINISH_ERROR")
                        self.assertIs(self.execute_observing_error(), error)
                    close.assert_called_once_with(self.models[-1].session)
                    finish.assert_called_once_with(ANY, attempt_status)
                    attempt, steps = self.steps()
                    self.assertEqual(
                        attempt["status"], attempt_status if during_save else "running"
                    )
                    key = "report" if during_save else "analysis_0000.md"
                    self.assertEqual(steps[key]["status"], "running")
                    job = self.store.get_job(self.job_id)
                    self.assertEqual(job["status"], job_status)
                    self.assertEqual(job["error_code"], getattr(error, "code", ""))
                    self.assertIsNone(job["phase_args"].get("failed_phase"))
                    log_output = "\n".join(logs.output)
                    self.assertNotIn("PRIVATE_", log_output)
                    self.assertIn('operation="step_end"', log_output)

    def test_unfinished_attempt_blocks_resume_until_recovery_preserves_its_revision(
        self,
    ):
        self.create()
        self.failure = ("section", 2, "output_limit")
        self.assert_calls(self.execute(), section=2)
        self.resume(analysis_tokens=512)
        selected = self.store.load_config(self.job_id)
        finish_error = OSError("Controlled finalization failure")
        save_error = ProcessingError("save_error", "Controlled prepublication failure.")
        with (
            patch.object(pipeline, "report_filename", side_effect=save_error),
            patch.object(
                Recorder, "finish", autospec=True, side_effect=finish_error
            ) as finish,
            patch.object(
                Session, "close", autospec=True, side_effect=Session.close
            ) as close,
            self.assertLogs(log, level="ERROR"),
        ):
            self.assertIs(self.execute_observing_error(), save_error)
        finish.assert_called_once_with(ANY, "failed")
        close.assert_called_once_with(self.models[-1].session)
        attempt, _ = self.steps()
        self.assertEqual(attempt["status"], "running")
        self.assertIsNone(attempt["finished_at"])
        self.assertEqual(self.store.get_job(self.job_id)["status"], "failed")
        revised_budgets = {"final_tokens": 512}
        response = self.client.post(
            f"/api/jobs/{self.job_id}/resume", json=revised_budgets
        )
        self.assertEqual(
            (response.status_code, response.json["error_code"]),
            (409, "resume_conflict"),
        )
        response = self.client.post(f"/api/jobs/{self.job_id}/retry")
        self.assertEqual(
            (response.status_code, response.json.get("error_code")),
            (409, "retry_conflict"),
        )
        self.assertEqual(self.store.load_config(self.job_id), selected)
        self.assertEqual(self.steps()[0], attempt)

        self.restart()
        recovered, _ = self.steps()
        self.assertEqual(recovered["id"], attempt["id"])
        self.assertEqual(recovered["status"], "interrupted")
        self.assertIsNotNone(recovered["finished_at"])
        self.assertEqual(
            self.store.load_attempt_config(self.job_id, recovered["id"]), selected
        )
        self.resume(**revised_budgets)
        self.assertEqual(self.execute(), [])
        self.assert_done()
        self.assert_reused(REPORT_FILE, 256, revision=1)
        runs = self.store.metrics(self.job_id)["runs"]
        self.assertEqual(
            [run["status"] for run in runs], ["done", "interrupted", "failed"]
        )
        self.assertEqual(
            self.store.load_attempt_config(self.job_id, runs[2]["id"]), self.original
        )
        self.assertEqual(
            self.store.load_attempt_config(self.job_id, runs[0]["id"]),
            {**selected, **revised_budgets},
        )

    def test_fresh_baseline_is_eleven_calls(self):
        for budget in (256, 512):
            with self.subTest(budget=budget):
                self.settings = replace(
                    self.settings,
                    analysis_tokens=budget,
                    merge_tokens=budget,
                    final_tokens=budget,
                )
                self.bind_application()
                self.create()
                self.assert_calls(self.execute(), section=8, merge=2, final=1)
                self.assert_done()

    def test_merge_output_limit_reuses_sections_and_only_compatible_completed_merges(
        self,
    ):
        for failing_merge, remaining in ((1, 2), (2, 1)):
            with self.subTest(failing_merge=failing_merge):
                self.create()
                self.failure = ("merge", failing_merge, "output_limit")
                self.assert_calls(self.execute(), section=8, merge=failing_merge)
                self.assertEqual(
                    self.store.get_job(self.job_id)["error_code"], "output_limit"
                )
                before = self.preserved()
                self.resume(merge_tokens=512)
                self.assert_calls(self.execute(), merge=remaining, final=1)
                self.assert_done()
                for index in range(self.count):
                    self.assert_reused(f"analysis_{index:04d}.md", 256)
                if failing_merge == 2:
                    self.assert_reused("merge_00_0000.md", 256)
                    self.assertEqual(
                        self.steps()[1]["merge_00_0000.md"]["metrics"][
                            "requested_output_budget"
                        ],
                        512,
                    )
                self.assert_reused("extracted.json")
                self.assert_reused("chunks.json")
                self.assertEqual(self.preserved(), before)
                self.assertTrue(
                    all(
                        call["budget"] == 512
                        for call in self.models[-1].calls
                        if call["stage"] == "merge"
                    )
                )

    def test_section_failure_reuses_three_sections_and_applies_new_budget_to_remaining(
        self,
    ):
        self.create()
        self.failure = ("section", 4, "output_limit")
        self.assert_calls(self.execute(), section=4)
        self.assertFalse((self.original_root / "analysis_0003.md").exists())
        self.resume(analysis_tokens=512)
        self.assert_calls(self.execute(), section=5, merge=2, final=1)
        self.assert_done()
        for index in range(3):
            self.assert_reused(f"analysis_{index:04d}.md", 256)
        self.assertEqual(
            [
                call["budget"]
                for call in self.models[-1].calls
                if call["stage"] == "section"
            ],
            [512] * 5,
        )

    def test_final_output_limit_reuses_ten_generations_and_checks_outputs_again(self):
        self.create()
        self.failure = ("final", 1, "output_limit")
        self.assert_calls(self.execute(), section=8, merge=2, final=1)
        self.assertFalse((self.original_root / REPORT_FILE).exists())
        self.resume(final_tokens=512)
        self.extract.reset_mock()
        self.split.reset_mock()
        with patch.object(reliability, "audit", wraps=reliability.audit) as audit:
            self.assert_calls(self.execute(), final=1)
        self.assertEqual(audit.call_count, 11)
        self.assert_done()
        self.extract.assert_not_called()
        self.split.assert_not_called()
        self.assertEqual(self.models[-1].calls[0]["budget"], 512)
        self.assert_reused("merge_00_0000.md", 256)
        self.assert_reused("merge_00_0001.md", 256)

    def test_changed_merge_grouping_invalidates_same_named_merge(self):
        self.create()
        self.failure = ("merge", 2, "output_limit")
        self.execute()
        self.regroup = True
        self.resume(merge_tokens=512)
        self.assert_calls(self.execute(), merge=4, final=1)
        self.assert_done()
        self.assertEqual(self.steps()[1]["merge_00_0000.md"]["status"], "done")
        self.assertEqual(
            [
                call["input"].count("## Notes ")
                for call in self.models[-1].calls
                if call["stage"] == "merge"
            ],
            [2] * 4,
        )
        self.assertIn(("merge", 512, 3), self.models[-1].fit_calls)
        self.settings = replace(self.settings, merge_tokens=512)
        self.bind_application()
        self.create()
        self.assert_calls(self.execute(), section=8, merge=4, final=1)
        self.assert_done()

    def test_regrouping_reuses_unchanged_tail_merge_at_its_new_index(self):
        stream_lines = ResumeStreamModel.stream_lines

        def uneven_sections(model, payload):
            for line in stream_lines(model, payload):
                if model.current_stage == "section" and line.startswith("data: {"):
                    event = json.loads(line[6:])
                    delta = event["choices"][0]["delta"]
                    if any(
                        delta.get("content", "").startswith(f"Item {index}:")
                        for index in range(1, 5)
                    ):
                        delta["content"] += " Evidence retained." * 90
                    line = "data: " + json.dumps(event)
                yield line

        self.settings = replace(self.settings, context_tokens=4096)
        self.bind_application()
        self.create()
        self.failure = ("final", 1, "output_limit")
        with patch.object(ResumeStreamModel, "stream_lines", uneven_sections):
            self.assert_calls(self.execute(), section=8, merge=2, final=1)
        original_files = self.preserved()
        source = json.loads((self.original_root / "manifest.json").read_text())
        self.resume(merge_tokens=3120)
        self.restart()
        with patch.object(ResumeStreamModel, "stream_lines", uneven_sections):
            calls = self.execute()
        self.assert_calls(calls, merge=2, final=1)
        self.assert_done()
        self.assert_reused("merge_00_0002.md", 256)
        reused = self.steps()[1]["merge_00_0002.md"]["metrics"]
        self.assertEqual(reused["artifact_source_name"], "merge_00_0001.md")
        self.assertEqual(
            reused["artifact_source_sha256"],
            source["artifacts"]["merge_00_0001.md"]["sha256"],
        )
        self.assertEqual(reused["requested_output_budget"], 3120)
        self.assertEqual(self.preserved(), original_files)
        self.assertEqual(
            [
                call["input"].count("## Notes ")
                for call in calls
                if call["stage"] == "merge"
            ],
            [2, 2],
        )
        self.store.update_job(self.job_id, status="failed")
        self.retry()
        self.assertEqual(self.execute(), [])
        self.assert_done()
        self.assert_reused("merge_00_0002.md", 256)
        self.settings = replace(self.settings, merge_tokens=3120)
        self.bind_application()
        self.create()
        with patch.object(ResumeStreamModel, "stream_lines", uneven_sections):
            self.assert_calls(self.execute(), section=8, merge=3, final=1)
        self.assert_done()

    def test_cancel_during_verified_reuse_stops_before_any_new_generation(self):
        self.create()
        self.failure = ("final", 1, "output_limit")
        self.execute()
        self.resume(final_tokens=512)
        read = artifacts.Artifacts._read_previous

        def cancel_after_read(root, name, *args):
            result = read(root, name, *args)
            if name == "analysis_0001.md" and result is not None:
                self.client.post(f"/api/jobs/{self.job_id}/cancel")
            return result

        with patch.object(
            artifacts.Artifacts, "_read_previous", side_effect=cancel_after_read
        ):
            self.assertEqual(self.execute(), [])
        self.assertEqual(self.store.get_job(self.job_id)["status"], "cancelled")
        self.assertEqual(self.steps()[1]["analysis_0001.md"]["status"], "cancelled")
        self.retry()
        self.assert_calls(self.execute(), final=1)
        self.assert_done()

    def test_successive_budget_revisions_keep_each_original_generation_budget(self):
        self.create()
        self.failure = ("section", 4, "output_limit")
        self.assert_calls(self.execute(), section=4)
        self.resume(analysis_tokens=512)
        self.failure = ("section", 2, "output_limit")
        self.assert_calls(self.execute(), section=2)
        self.resume(analysis_tokens=1024)
        self.assert_calls(self.execute(), section=4, merge=2, final=1)
        self.assert_done()
        for index in range(3):
            self.assert_reused(f"analysis_{index:04d}.md", 256)
        self.assert_reused("analysis_0003.md", 512, revision=1)
        _, steps = self.steps()
        self.assertEqual(
            steps["analysis_0003.md"]["metrics"]["requested_output_budget"], 1024
        )
        self.assertEqual(steps["analysis_0004.md"]["metrics"]["output_budget"], 1024)

    def fail_saving(self):
        self.create()
        path = self.store.job_dir(self.job_id) / REPORT_FILE
        previous = b"# Previous analysis\n\nHistorical report bytes.\n"
        path.write_bytes(previous)
        with patch.object(
            pipeline,
            "report_filename",
            side_effect=ProcessingError("save_error", "Cannot save name."),
        ):
            self.assert_calls(self.execute(), section=8, merge=2, final=1)
        self.assertEqual(self.store.get_job(self.job_id)["status"], "failed")
        self.assertEqual(path.read_bytes(), previous)

    def test_completed_final_reused_after_save_failure_and_previous_report_archived(
        self,
    ):
        self.fail_saving()
        directory = self.store.job_dir(self.job_id)
        previous_report = (directory / REPORT_FILE).read_bytes()
        previous_hash = file_hash(directory / REPORT_FILE)
        before = self.preserved()
        self.resume(final_tokens=512)
        self.assertEqual(self.execute(), [])
        self.assert_done()
        self.assert_reused(REPORT_FILE, 256)
        self.assertEqual(
            (directory / "previous_reports" / f"{previous_hash}.md").read_bytes(),
            previous_report,
        )
        self.assertEqual(self.preserved(), before)

    def test_retry_preserves_report_archive_snapshot_and_external_temporary_targets(
        self,
    ):
        self.fail_saving()
        directory = self.store.job_dir(self.job_id)
        previous = (directory / REPORT_FILE).read_bytes()
        archive = directory / "previous_reports"
        archive.mkdir()
        archived_report = archive / f"{file_hash(directory / REPORT_FILE)}.md"
        external = self.root / "external.txt"
        external.write_text("EXTERNAL CONTENT", encoding="utf-8")
        destinations = (
            directory / REPORT_FILE,
            directory / "live_preview.json",
            self.original_root / "manifest.json",
            self.original_root / "quality_checks.json",
            archived_report,
        )
        links = [path.with_suffix(path.suffix + ".tmp") for path in destinations]
        for link in links:
            link.symlink_to(external)
        self.retry()
        self.assertEqual(self.execute(), [])
        self.assert_done()
        self.assertEqual(external.read_text(), "EXTERNAL CONTENT")
        self.assertTrue(all(link.is_symlink() for link in links))
        self.assertEqual(archived_report.read_bytes(), previous)
        self.assertEqual(self.store.load_config(self.job_id), self.original)

    def test_symlinked_previous_report_blocks_saving_without_archiving_external_text(
        self,
    ):
        self.fail_saving()
        directory = self.store.job_dir(self.job_id)
        path = directory / REPORT_FILE
        external = self.root / "external.md"
        external.write_text("PRIVATE EXTERNAL REPORT", encoding="utf-8")
        path.unlink()
        path.symlink_to(external)
        self.retry()
        self.assertEqual(self.execute(), [])
        self.assertFalse((directory / "previous_reports").exists())
        self.assertEqual(self.store.get_job(self.job_id)["status"], "failed")
        saving = next(
            step for step in self.steps()[1].values() if step["stage"] == "saving"
        )
        self.assertEqual(saving["status"], "failed")
        self.assertEqual(saving["metrics"]["error_code"], "report_save_failed")
        self.assertEqual(external.read_text(), "PRIVATE EXTERNAL REPORT")
        self.assertTrue(path.is_symlink())
        path.unlink()
        self.retry()
        self.assertEqual(self.execute(), [])
        self.assert_done()

    def test_symlinked_archive_blocks_completion_then_retry_recovers_without_model_calls(
        self,
    ):
        self.fail_saving()
        directory = self.store.job_dir(self.job_id)
        path = directory / REPORT_FILE
        previous = path.read_bytes()
        external = self.root / "external"
        external.mkdir()
        victim = external / (file_hash(path) + ".md")
        victim.write_text("EXTERNAL CONTENT", encoding="utf-8")
        archive = directory / "previous_reports"
        archive.symlink_to(external, target_is_directory=True)
        self.retry()
        self.assertEqual(self.execute(), [])
        self.assertEqual(victim.read_text(), "EXTERNAL CONTENT")
        self.assertEqual(self.store.get_job(self.job_id)["status"], "failed")
        self.assertEqual(path.read_bytes(), previous)
        archive.unlink()
        self.restart()
        self.retry()
        self.assertEqual(self.execute(), [])
        self.assert_done()
        self.assertEqual((archive / victim.name).read_bytes(), previous)
        self.assertEqual(victim.read_text(), "EXTERNAL CONTENT")

    def test_cancellation_and_shutdown_during_archiving_preserve_report_and_recover(
        self,
    ):
        for stopping in (False, True):
            with self.subTest(stopping=stopping):
                self.fail_saving()
                directory = self.store.job_dir(self.job_id)
                path = directory / REPORT_FILE
                previous = path.read_bytes()
                self.retry()

                def interrupt(source, target, check_cancelled, stopping=stopping):
                    target.write(b"PARTIAL")
                    if stopping:
                        raise WorkerStopping()
                    self.client.post(f"/api/jobs/{self.job_id}/cancel")
                    check_cancelled()

                with patch.object(files, "_copy_digest", side_effect=interrupt):
                    self.assertEqual(self.execute(), [])
                self.assertEqual(path.read_bytes(), previous)
                self.assertEqual(list((directory / "previous_reports").iterdir()), [])
                current, steps = self.steps()
                expected = "interrupted" if stopping else "cancelled"
                self.assertEqual(current["status"], expected)
                saving = next(
                    step for step in steps.values() if step["stage"] == "saving"
                )
                self.assertEqual(saving["status"], expected)
                if stopping:
                    self.restart()
                else:
                    self.retry()
                self.assertEqual(self.execute(), [])
                self.assert_done()

    def test_changed_final_input_preparation_invalidates_completed_final(self):
        self.fail_saving()
        self.final_compact = True
        self.resume(final_tokens=512)
        self.assert_calls(self.execute(), final=1)
        self.assert_done()
        self.assertIn(
            "Source evidence omitted from this prompt",
            self.models[-1].calls[0]["input"],
        )
        self.assertEqual(self.steps()[1][REPORT_FILE]["status"], "done")

    def test_replaced_final_after_digest_cannot_publish_unverified_content(self):
        self.fail_saving()
        path = self.original_root / REPORT_FILE
        verified = path.read_text(encoding="utf-8")
        replacement = self.root / "replacement.md"
        replacement.write_text("UNVERIFIED FINAL REPORT", encoding="utf-8")
        sha256 = hashlib.sha256
        swapped = False

        def hash_bytes(content):
            nonlocal swapped
            digest = sha256(content)
            if content == verified.encode("utf-8"):
                os.replace(replacement, path)
                swapped = True
            return digest

        def hash_path(candidate):
            nonlocal swapped
            digest = file_hash(candidate)
            if candidate == path:
                os.replace(replacement, path)
                swapped = True
            return digest

        self.retry()
        with (
            patch.object(artifacts, "file_hash", side_effect=hash_path),
            patch.object(artifacts, "hashlib", SimpleNamespace(sha256=hash_bytes)),
        ):
            self.assertEqual(self.execute(), [])
        self.assertTrue(swapped, "The substitution must occur during verification")
        self.assert_done()
        self.assert_reused(REPORT_FILE, 256)
        report = (self.store.job_dir(self.job_id) / REPORT_FILE).read_text()
        self.assertIn(verified, report)
        self.assertNotIn("UNVERIFIED FINAL REPORT", report)
        self.assertEqual(path.read_text(), "UNVERIFIED FINAL REPORT")

    def test_revised_final_context_is_rechecked_before_generation(self):
        self.create()
        self.failure = ("final", 1, "output_limit")
        self.execute()
        self.final_impossible = True
        self.resume(final_tokens=512)
        self.assert_calls(self.execute(), merge=1)
        self.assertEqual(
            self.store.get_job(self.job_id)["error_code"], "merge_impossible"
        )

    def test_corrupt_or_incomplete_artifact_and_dependency_recompute_only_affected_step(
        self,
    ):
        for name, mode, expected in (
            ("analysis_0000.md", "content", {"section": 1, "final": 1}),
            ("analysis_0000.md", "dependency", {"section": 1, "final": 1}),
            ("analysis_0000.md", "incomplete", {"section": 1, "final": 1}),
            ("merge_00_0000.md", "content", {"merge": 1, "final": 1}),
            ("merge_00_0000.md", "missing", {"merge": 1, "final": 1}),
            ("extracted.json", "content", {"final": 1}),
            ("chunks.json", "content", {"final": 1}),
            ("source_evidence.json", "content", {"final": 1}),
        ):
            with self.subTest(name=name, mode=mode):
                self.create()
                self.failure = ("final", 1, "output_limit")
                self.execute()
                path = self.original_root / name
                if mode == "content":
                    path.write_text("CORRUPTED")
                elif mode == "missing":
                    path.unlink()
                else:
                    manifest_path = self.original_root / "manifest.json"
                    manifest = json.loads(manifest_path.read_text())
                    manifest["artifacts"][name][
                        "dependencies" if mode == "dependency" else "complete"
                    ] = "changed" if mode == "dependency" else False
                    atomic_json(manifest_path, manifest)
                before = self.preserved()
                self.resume(final_tokens=512)
                self.assert_calls(self.execute(), **expected)
                self.assert_done()
                self.assertEqual(self.preserved(), before)

    def test_changed_identity_rejects_cross_revision_artifacts_and_retry_still_fails_safe(
        self,
    ):
        for field in ("identity", "template", "sampling"):
            with self.subTest(field=field):
                self.identity, self.template, self.sampling = (
                    "resume-model",
                    "saved-template",
                    {"temperature": 0.2},
                )
                self.create()
                self.failure = ("final", 1, "output_limit")
                self.execute()
                before = self.preserved()
                setattr(
                    self,
                    field,
                    {"temperature": 0.7} if field == "sampling" else "changed",
                )
                self.retry()
                self.assertEqual(self.execute(), [])
                self.assertEqual(
                    self.store.get_job(self.job_id)["error_code"], "identity_changed"
                )
                self.resume(final_tokens=512)
                self.assert_calls(self.execute(), section=8, merge=2, final=1)
                self.assert_done()
                self.assertEqual(self.preserved(), before)

    def test_changed_source_fails_before_any_new_generation(self):
        self.create()
        self.failure = ("final", 1, "output_limit")
        self.execute()
        self.resume(final_tokens=512)
        (self.store.job_dir(self.job_id) / "source.pdf").write_bytes(b"Changed PDF")
        self.assertEqual(self.execute(), [])
        self.assertEqual(
            self.store.get_job(self.job_id)["error_code"], "source_changed"
        )

    def test_cancel_resume_restart_and_retry_preserve_origins_and_never_continue_partial(
        self,
    ):
        self.create()
        self.failure = ("section", 4, "cancelled")
        self.assert_calls(self.execute(), section=4)
        self.assertEqual(self.store.get_job(self.job_id)["status"], "cancelled")
        self.assertFalse((self.original_root / "analysis_0003.md").exists())
        self.resume(analysis_tokens=512)
        revised = self.store.load_config(self.job_id)
        self.restart()
        self.failure = ("final", 1, "incomplete_stream")
        self.assert_calls(self.execute(), section=5, merge=2, final=1)
        self.assertEqual(
            self.store.get_job(self.job_id)["error_code"], "incomplete_stream"
        )
        revised_root = (
            self.store.job_dir(self.job_id) / "artifacts" / config.fingerprint(revised)
        )
        self.assertFalse((revised_root / REPORT_FILE).exists())
        self.retry()
        self.assertEqual(self.store.load_config(self.job_id), revised)
        self.assert_calls(self.execute(), final=1)
        self.assert_done()
        for index in range(self.count):
            self.assert_reused(
                f"analysis_{index:04d}.md",
                256 if index < 3 else 512,
                revision=0 if index < 3 else 1,
            )
        metrics = self.store.metrics(self.job_id)
        self.assertEqual(
            [run["status"] for run in metrics["runs"]], ["done", "failed", "cancelled"]
        )
        for run, expected in zip(
            metrics["runs"], (revised, revised, self.original), strict=True
        ):
            self.assertEqual(
                self.store.load_attempt_config(self.job_id, run["id"]), expected
            )
        self.assertTrue(all(PARTIAL not in call["input"] for call in self.calls))

    def test_restart_recovers_interrupted_selected_revision_and_completed_work(self):
        self.create()
        self.failure = ("section", 4, "output_limit")
        self.execute()
        self.resume(analysis_tokens=512)
        self.failure = (
            "section",
            2,
            "interrupted",
        )  # Section 4 finishes; section 5 is cut short.
        self.assert_calls(self.execute(), section=2)
        self.assertEqual(self.store.get_job(self.job_id)["status"], "running")
        revised = self.store.load_config(self.job_id)
        self.restart()
        self.failure = None
        self.assertEqual(self.store.get_job(self.job_id)["status"], "queued")
        self.assert_calls(self.execute(), section=4, merge=2, final=1)
        self.assert_done()
        self.assert_reused("analysis_0003.md", 512, revision=1)
        self.assertEqual(self.store.load_config(self.job_id), revised)

    def test_retry_limit_blocks_resume_and_retry_without_extra_calls(self):
        self.settings = replace(self.settings, max_job_attempts=2)
        self.bind_application()
        self.create()
        self.failure = ("final", 1, "output_limit")
        self.execute()
        self.resume(final_tokens=512)
        self.failure = ("final", 1, "output_limit")
        self.assert_calls(self.execute(), final=1)
        before = len(self.calls)
        for action, kwargs in (
            ("retry", {}),
            ("resume", {"json": {"final_tokens": 1024}}),
        ):
            response = self.client.post(f"/api/jobs/{self.job_id}/{action}", **kwargs)
            self.assertEqual(response.status_code, 409, response.json)
            self.assertEqual(response.json["error_code"], "retry_limit")
        self.assertEqual(self.store.attempt_count(self.job_id), 2)
        self.assertEqual(len(self.calls), before)

    def assert_generation_outcomes(self, reused, recomputed):
        _, steps = self.steps()
        generations = [
            step
            for step in steps.values()
            if step["stage"] in pipeline.GENERATION_STAGES
        ]
        self.assertEqual(
            Counter(step["status"] for step in generations),
            Counter({"reused": reused, "done": recomputed}),
        )
        selected = self.store.load_config(self.job_id)
        for step in generations:
            budget = selected[pipeline.GENERATION_BUDGETS[step["stage"]]]
            metrics = step["metrics"]
            if step["status"] == "reused":
                source = self.store.load_config(
                    self.job_id, revision=metrics["artifact_source_revision"]
                )
                self.assert_reused(
                    step["step_key"],
                    source[pipeline.GENERATION_BUDGETS[step["stage"]]],
                    revision=metrics["artifact_source_revision"],
                )
                self.assertEqual(metrics["requested_output_budget"], budget)
                self.assertEqual(
                    metrics["artifact_source_sha256"],
                    file_hash(
                        self.store.job_dir(self.job_id)
                        / "artifacts"
                        / metrics["artifact_source_config_hash"]
                        / metrics["artifact_source_name"]
                    ),
                )
            else:
                self.assertEqual(metrics["output_budget"], budget)
        for call in self.models[-1].calls:
            self.assertEqual(
                call["budget"], selected[pipeline.GENERATION_BUDGETS[call["stage"]]]
            )

    def test_restart_between_resume_commit_claim_and_attempt_keeps_selected_work(self):
        for claimed in (False, True):
            with self.subTest(claimed=claimed):
                self.create()
                self.failure = ("final", 1, "output_limit")
                self.assert_calls(self.execute(), section=8, merge=2, final=1)
                failed = self.steps()[0]
                before = self.preserved()
                self.resume(final_tokens=512)
                selected = self.store.load_config(self.job_id)
                if claimed:
                    self.assertEqual(self.store.claim_next_job(), self.job_id)
                # No new attempt exists yet: both queue transition crash boundaries
                # must recover without charging an unused attempt or losing selection.
                self.assertEqual(self.store.attempt_count(self.job_id), 1)
                self.restart()
                self.assertEqual(self.store.get_job(self.job_id)["status"], "queued")
                self.assertEqual(self.store.load_config(self.job_id), selected)
                self.assertEqual(self.store.attempt_count(self.job_id), 1)
                self.assert_calls(self.execute(), final=1)
                self.assert_done()
                self.assert_generation_outcomes(reused=10, recomputed=1)
                self.assertEqual(self.store.metrics(self.job_id)["runs"][1], failed)
                self.assertEqual(self.preserved(), before)
                with self.store.connect() as con:
                    self.assertEqual(
                        con.execute("PRAGMA foreign_key_check").fetchall(), []
                    )

    def test_restart_before_report_publication_reuses_final_and_archives_previous_report(
        self,
    ):
        self.create()
        self.failure = ("final", 1, "output_limit")
        self.assert_calls(self.execute(), section=8, merge=2, final=1)
        before = self.preserved()
        self.resume(final_tokens=512)
        selected = self.store.load_config(self.job_id)
        directory = self.store.job_dir(self.job_id)
        (directory / REPORT_FILE).write_bytes(b"# Previous report\n")
        with patch.object(pipeline, "report_filename", side_effect=WorkerStopping()):
            self.assert_calls(self.execute(), final=1)
        report = (directory / REPORT_FILE).read_bytes()
        digest = file_hash(directory / REPORT_FILE)
        interrupted, steps = self.steps()
        self.assertEqual(interrupted["status"], "interrupted")
        self.assertEqual(steps[REPORT_FILE]["status"], "done")
        self.assertEqual(steps["report"]["status"], "interrupted")
        self.assertEqual(self.store.get_job(self.job_id)["status"], "running")
        self.assertEqual(
            self.client.get(f"/api/jobs/{self.job_id}/report").status_code, 409
        )
        self.restart()
        self.assertEqual(self.store.load_config(self.job_id), selected)
        self.assertEqual(self.execute(), [])
        self.assert_done()
        self.assert_generation_outcomes(reused=11, recomputed=0)
        self.assert_reused(REPORT_FILE, 512, revision=1)
        self.assertEqual(
            (directory / "previous_reports" / f"{digest}.md").read_bytes(), report
        )
        self.assertEqual(self.preserved(), before)
        runs = self.store.metrics(self.job_id)["runs"]
        self.assertEqual(
            [run["status"] for run in runs], ["done", "interrupted", "failed"]
        )
        self.assertEqual(runs[1], interrupted)
        for run, snapshot in zip(
            runs, (selected, selected, self.original), strict=True
        ):
            self.assertEqual(
                self.store.load_attempt_config(self.job_id, run["id"]), snapshot
            )

    def test_pipeline_releases_historical_results_between_lookups_and_closes_client(
        self,
    ):
        self.create()
        self.failure = ("final", 1, "output_limit")
        self.assert_calls(self.execute(), section=8, merge=2, final=1)
        self.resume(final_tokens=512)
        read = artifacts.Artifacts.read_compatible
        references = []
        clients = []
        factory = self.factory

        def observe(current, *args, **kwargs):
            gc.collect()
            self.assertTrue(all(reference() is None for reference in references))
            result = read(current, *args, **kwargs)
            if result is not None:
                references.append(weakref.ref(result))
                cache = kwargs["cache"]
                retained = {
                    "history": cache.history,
                    "manifests": {
                        key: entry.data for key, entry in cache.manifests.items()
                    },
                }
                self.assertNotIn(json.dumps(result.text), json.dumps(retained))
                self.assertLessEqual(
                    cache.manifest_bytes, artifacts.MAX_REUSE_MANIFEST_BYTES
                )
            return result

        def track_client(snapshot):
            model = factory(snapshot)
            close = model.session.close
            model.session.close = Mock(wraps=close)
            clients.append(model.session)
            return model

        with (
            patch.object(self.services, "_client_factory", new=track_client),
            patch.object(artifacts.Artifacts, "read_compatible", new=observe),
        ):
            self.assert_calls(self.execute(), final=1)
        self.assert_done()
        self.assert_generation_outcomes(reused=10, recomputed=1)
        # Extraction, evidence, chunks, eight sections and two merges: no
        # verified result object may accumulate in the attempt's metadata cache.
        self.assertEqual(len(references), 13)
        gc.collect()
        self.assertTrue(all(reference() is None for reference in references))
        self.assertEqual(len(clients), 1)
        clients[0].close.assert_called_once_with()

    def test_reuse_verifies_history_pdf_and_manifest_once_per_attempt(self):
        self.create()
        self.failure = ("final", 1, "output_limit")
        self.execute()
        self.resume(final_tokens=512)
        reads = Counter()
        regular_file = artifacts._regular_file

        @contextmanager
        def observe(parent, name):
            with regular_file(parent, name) as stream:
                read = Mock(wraps=stream.read)
                yield SimpleNamespace(read=read, fileno=stream.fileno)
                reads[name] += read.call_count

        with (
            patch.object(artifacts, "_regular_file", side_effect=observe),
            patch.object(
                self.store,
                "load_artifact_history",
                wraps=self.store.load_artifact_history,
            ) as history,
        ):
            self.assert_calls(self.execute(), final=1)
        self.assert_done()
        self.assertEqual(history.call_count, 1)
        self.assertEqual(reads["source.pdf"], 1)
        self.assertEqual(reads["manifest.json"], 1)
        self.assertEqual(reads["analysis_0000.md"], 1)
        self.assertEqual(reads["source_evidence.json"], 1)
        # Once this revision has local results, retrying also avoids historical lookup for them.
        self.store.update_job(self.job_id, status="failed")
        self.retry()
        with patch.object(
            artifacts.Artifacts,
            "read_compatible",
            autospec=True,
            side_effect=artifacts.Artifacts.read_compatible,
        ) as lookup:
            # Earlier artifacts still live only in revision 0; the local final skips lookup.
            self.assertEqual(self.execute(), [])
        self.assertNotIn(REPORT_FILE, [call.args[1] for call in lookup.call_args_list])


if __name__ == "__main__":
    unittest.main()
