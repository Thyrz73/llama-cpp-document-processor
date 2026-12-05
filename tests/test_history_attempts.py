"""Verify the SQLite history query and the Flask responses used by browser tests."""

import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from document_processor import config, database, jobs
from document_processor.application import create_app
from document_processor.settings import Settings

TIMESTAMP = "2026-01-01T00:00:00+00:00"
JOB_ID = f"{100:032x}"
LEGACY_ID = f"{99:032x}"
FIXTURE = Path(__file__).parent / "fixtures" / "history_attempts.json"


class HistoryAttemptTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        with patch.dict(os.environ, {}, clear=True):
            settings = replace(
                Settings.from_env(), data_dir=Path(temporary.name), max_job_attempts=4
            )
        self.store = jobs.JobStore(settings.data_dir)
        self.addCleanup(self.store.close)
        self.store.initialize()
        application = create_app(settings, self.store)
        services = application.extensions["document_processor"]
        self.browser = application.test_client()
        self.other_browser = application.test_client()
        for owner, name, value in (
            (jobs, "utcnow", lambda: TIMESTAMP),
            (jobs, "now", lambda: TIMESTAMP),
            (jobs, "time", SimpleNamespace(monotonic=lambda: 1.0)),
            (services.worker, "wake", lambda: None),
        ):
            change = patch.object(owner, name, value)
            change.start()
            self.addCleanup(change.stop)
        self.snapshot = {
            **config.resolve(settings.job_defaults()),
            "system_prompt": "PRIVATE_SNAPSHOT",
        }
        self.store.create_job(
            JOB_ID, "study.pdf", "Measure the samples.", 1, self.snapshot
        )

    def history(self):
        response = self.browser.get("/api/jobs")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def detail(self, identifier=JOB_ID):
        response = self.browser.get(f"/api/jobs/{identifier}")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def metrics(self, identifier=JOB_ID):
        response = self.browser.get(f"/api/jobs/{identifier}/metrics")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def add_legacy_jobs(self, identifiers):
        with self.store.connect() as con:
            con.executemany(
                "INSERT INTO jobs (id, filename, question, status, created_at, updated_at) "
                "VALUES (?, 'legacy.pdf', 'Analyze', 'failed', ?, ?)",
                ((identifier, TIMESTAMP, TIMESTAMP) for identifier in identifiers),
            )

    def record_failure(self, *, finish=True):
        self.assertEqual(self.store.claim_next_job(), JOB_ID)
        attempt = self.store.start_attempt(JOB_ID, None)
        step = attempt.start("section", "analysis")
        attempt.end(step, "failed", {"error_code": "stream_error"})
        # Also represent history written when a terminal job could precede run
        # finalization. This lets the test change only the attempt's status.
        if finish:
            attempt.finish("failed")
        self.store.update_job(
            JOB_ID,
            status="failed",
            stage="Failed",
            phase_code="failed",
            error="Backend unavailable.",
            error_code="stream_error",
        )
        return attempt

    def detail_across_resume(self, merge_tokens, *, start_attempt=False):
        before = self.detail()
        config_read = threading.Event()
        release_read = threading.Event()
        execute = database._Connection.execute
        reader = None
        selects = 0

        def pause_before_config(con, sql, *args):
            nonlocal selects
            if threading.current_thread() is reader and sql.startswith("SELECT "):
                selects += 1
                if selects == 2:
                    config_read.set()
                    if not release_read.wait(5):
                        raise TimeoutError("Detail configuration read was not released")
            return execute(con, sql, *args)

        def read_detail():
            nonlocal reader
            reader = threading.current_thread()
            try:
                with self.browser.application.test_client() as client:
                    response = client.get(f"/api/jobs/{JOB_ID}")
                    self.assertEqual(response.status_code, 200)
                    return response.get_json()
            finally:
                self.store.close(checkpoint=False)

        with (
            patch.object(database._Connection, "execute", pause_before_config),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            started = None
            result = pool.submit(read_detail)
            try:
                self.assertTrue(config_read.wait(5))
                resumed = self.other_browser.post(
                    f"/api/jobs/{JOB_ID}/resume", json={"merge_tokens": merge_tokens}
                )
                self.assertEqual(resumed.status_code, 200)
                if start_attempt:
                    self.assertEqual(self.store.claim_next_job(), JOB_ID)
                    started = self.store.start_attempt(JOB_ID, TIMESTAMP)
            finally:
                release_read.set()
            during = result.result(timeout=5)
        self.assertEqual(during, before)
        self.assertNotIn("PRIVATE_", json.dumps(during))
        after = self.detail()
        self.assertEqual(after["configuration"], resumed.json["configuration"])
        self.assertEqual(after["status"], "running" if started else "queued")
        self.assertEqual(
            (after["latest_attempt_id"], after["latest_attempt_status"]),
            (started.run_id, "running")
            if started
            else (before["latest_attempt_id"], before["latest_attempt_status"]),
        )
        return before, after

    def test_detail_keeps_original_config_when_resume_commits_between_reads(self):
        self.record_failure()
        before, _ = self.detail_across_resume(self.snapshot["merge_tokens"] + 256)
        self.assertEqual(before["configuration"], config.public_config(self.snapshot))
        self.assertEqual(before["status"], "failed")

    def test_detail_keeps_prior_revision_and_attempt_across_resume_and_claim(self):
        first_budget = self.snapshot["merge_tokens"] + 256
        self.record_failure()
        first = self.other_browser.post(
            f"/api/jobs/{JOB_ID}/resume", json={"merge_tokens": first_budget}
        )
        self.assertEqual(first.status_code, 200)
        previous = self.record_failure()
        before, after = self.detail_across_resume(
            first_budget + 256, start_attempt=True
        )
        self.assertEqual(before["configuration"], first.json["configuration"])
        self.assertEqual(
            (before["latest_attempt_id"], before["latest_attempt_status"]),
            (previous.run_id, "failed"),
        )
        self.assertNotEqual(before["latest_attempt_id"], after["latest_attempt_id"])
        self.assertNotIn("PRIVATE_", json.dumps(after))

    def test_detail_verifies_selected_snapshot_even_when_history_is_cached(self):
        self.record_failure()
        resumed = self.other_browser.post(
            f"/api/jobs/{JOB_ID}/resume",
            json={"merge_tokens": self.snapshot["merge_tokens"] + 256},
        )
        self.assertEqual(resumed.status_code, 200)
        self.assertEqual(
            self.history()["jobs"][0]["configuration"], resumed.json["configuration"]
        )
        with self.store.connect() as con:
            con.execute(
                "UPDATE job_config_revisions SET snapshot=? WHERE job_id=?",
                ('{"system_prompt":"PRIVATE_CORRUPT"}', JOB_ID),
            )
        with self.assertLogs("document-processor", level="ERROR") as logs:
            response = self.browser.get(f"/api/jobs/{JOB_ID}")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json["error_code"], "http_500")
        self.assertNotIn(
            "PRIVATE_", response.get_data(as_text=True) + "\n".join(logs.output)
        )

    def detail_queries(self, identifier):
        statements = []
        with self.store.connect() as con:
            con.set_trace_callback(statements.append)
        try:
            response = self.browser.get(f"/api/jobs/{identifier}")
        finally:
            with self.store.connect() as con:
                con.set_trace_callback(None)
        selects = [sql for sql in statements if sql.startswith("SELECT ")]
        self.assertEqual(statements, ["BEGIN", *selects, "COMMIT"])
        return response, selects

    def test_detail_uses_two_indexed_reads_with_legacy_and_missing_fallbacks(self):
        self.add_legacy_jobs([LEGACY_ID])
        original, original_reads = self.detail_queries(JOB_ID)
        legacy, legacy_reads = self.detail_queries(LEGACY_ID)
        missing, missing_reads = self.detail_queries("f" * 32)
        self.assertEqual(
            (original.status_code, legacy.status_code, missing.status_code),
            (200, 200, 404),
        )
        self.assertEqual(
            (len(original_reads), len(legacy_reads), len(missing_reads)), (2, 2, 1)
        )
        self.assertEqual(
            original.json["configuration"], config.public_config(self.snapshot)
        )
        self.assertNotIn("configuration", legacy.json)
        self.assertIsNone(legacy.json["latest_attempt_id"])
        self.assertIsNone(legacy.json["latest_attempt_status"])
        self.record_failure()
        revised = self.other_browser.post(
            f"/api/jobs/{JOB_ID}/resume",
            json={"merge_tokens": self.snapshot["merge_tokens"] + 256},
        )
        self.assertEqual(revised.status_code, 200)
        response, revised_reads = self.detail_queries(JOB_ID)
        self.assertEqual(response.json["configuration"], revised.json["configuration"])
        self.assertEqual(len(revised_reads), 2)

        with self.store.connect() as con:
            plan = " ".join(
                row["detail"]
                for sql in [*original_reads, revised_reads[1]]
                for row in con.execute("EXPLAIN QUERY PLAN " + sql)
            )
        self.assertIn("SEARCH jobs USING INDEX sqlite_autoindex_jobs_1", plan)
        self.assertIn("SEARCH attempt USING INTEGER PRIMARY KEY", plan)
        self.assertRegex(
            plan, r"SEARCH job_runs USING COVERING INDEX job_runs_(by_job|identity)"
        )
        self.assertIn(
            "SEARCH selected USING INDEX sqlite_autoindex_job_config_selections_1", plan
        )
        self.assertIn(
            "SEARCH job_configs USING INDEX sqlite_autoindex_job_configs_1", plan
        )
        self.assertIn(
            "SEARCH job_config_revisions USING INDEX sqlite_autoindex_job_config_revisions_1",
            plan,
        )
        self.assertNotIn("SCAN ", plan)
        self.assertNotIn("USE TEMP B-TREE", plan)

    def test_browser_contract_fixture_matches_real_api_responses(self):
        self.add_legacy_jobs([LEGACY_ID])
        self.record_failure()
        first = self.history()
        first_metrics = self.metrics()
        legacy_metrics = self.metrics(LEGACY_ID)

        retry = self.other_browser.post(f"/api/jobs/{JOB_ID}/retry")
        self.assertEqual(retry.status_code, 200)
        queued_retry = self.history()
        self.record_failure()
        second = self.history()
        second_metrics = self.metrics()
        self.assertEqual(
            [run["started_at"] for run in second_metrics["runs"]], [TIMESTAMP] * 2
        )
        self.assertEqual(
            [run["finished_at"] for run in second_metrics["runs"]], [TIMESTAMP] * 2
        )

        increases = {"merge_tokens": self.snapshot["merge_tokens"] + 256}
        resume = self.browser.post(f"/api/jobs/{JOB_ID}/resume", json=increases)
        self.assertEqual(resume.status_code, 200)
        queued_resume = self.history()
        attempt = self.record_failure(finish=False)
        finishing = self.history()
        finishing_metrics = self.metrics()
        attempt.finish("failed")
        finished = self.history()
        finished_metrics = self.metrics()
        for job in finished["jobs"]:
            detail = self.browser.get(f"/api/jobs/{job['id']}")
            self.assertEqual(detail.status_code, 200)
            self.assertEqual(detail.get_json(), job)

        # Store only changed fields of the study row. Every other job and the
        # complete response envelope are checked against the real API below.
        study = first["jobs"][0]
        changes = {}
        for name, response in (
            ("queued_retry", queued_retry),
            ("second", second),
            ("queued_resume", queued_resume),
            ("finishing", finishing),
            ("finished", finished),
        ):
            job = response["jobs"][0]
            changes[name] = {
                key: value for key, value in job.items() if study[key] != value
            }
            self.assertEqual(
                response,
                {
                    "jobs": [study | changes[name], first["jobs"][1]],
                    "has_active_jobs": name.startswith("queued_"),
                },
            )
        self.assertEqual(set(changes["second"]), {"latest_attempt_id"})
        self.assertEqual(
            {
                key
                for key, value in finished["jobs"][0].items()
                if finishing["jobs"][0][key] != value
            },
            {"latest_attempt_status"},
        )

        # Fill the other 98 visible slots with real legacy rows.
        filler_ids = [f"{number:032x}" for number in range(98, 0, -1)]
        self.add_legacy_jobs(filler_ids)
        self.assertEqual(
            self.history(),
            {
                "jobs": [
                    *finished["jobs"],
                    *(
                        first["jobs"][1] | {"id": identifier}
                        for identifier in filler_ids
                    ),
                ],
                "has_active_jobs": False,
            },
        )

        # A retry can record a failed attempt before any step starts.
        self.assertEqual(
            self.other_browser.post(f"/api/jobs/{LEGACY_ID}/retry").status_code, 200
        )
        self.assertEqual(self.store.claim_next_job(), LEGACY_ID)
        self.store.start_attempt(LEGACY_ID, None).finish("failed")
        self.store.update_job(LEGACY_ID, status="failed")
        runs_only = self.metrics(LEGACY_ID)

        actual = {
            "first": first,
            "changes": changes,
            "retry": retry.get_json(),
            "resume": resume.get_json(),
            "increases": increases,
            "metrics": {
                "first": first_metrics,
                "second": second_metrics,
                "finishing": finishing_metrics,
                "finished": finished_metrics,
                "legacy": legacy_metrics,
                "runs_only": runs_only,
            },
        }
        self.assertEqual(actual, json.loads(FIXTURE.read_text(encoding="utf-8")))

    def history_queries(self):
        statements = []
        with self.store.connect() as con:
            con.set_trace_callback(statements.append)
        try:
            history = self.history()
        finally:
            with self.store.connect() as con:
                con.set_trace_callback(None)
        return history, [sql for sql in statements if sql.startswith("SELECT ")]

    def test_history_reads_use_bounded_indexed_lookups_and_constant_query_counts(self):
        self.record_failure()
        self.assertEqual(len(self.history_queries()[1]), 3)
        self.assertEqual(len(self.history_queries()[1]), 2)

        for number in range(1, 100):
            identifier = f"{number:032x}"
            self.store.create_job(identifier, "study.pdf", "Analyze", 1, self.snapshot)
            self.store.update_job(identifier, status="failed")
        self.store.create_job("0" * 32, "older.pdf", "Analyze", 1, self.snapshot)
        with self.store.connect() as con:
            con.executemany(
                "INSERT INTO job_runs (job_id, started_at, status, provenance) VALUES (?, ?, 'interrupted', ?)",
                [(JOB_ID, "2000-01-01T00:00:00+00:00", '{"private":"PRIVATE_RUN"}')]
                * 150,
            )
        cold, cold_queries = self.history_queries()
        warm, warm_queries = self.history_queries()
        self.assertEqual((len(cold_queries), len(warm_queries)), (3, 2))
        self.assertEqual(cold, warm)
        self.assertEqual(len(warm["jobs"]), 100)
        self.assertTrue(
            warm["has_active_jobs"], "Include the job outside the history limit"
        )
        study = warm["jobs"][0]
        self.assertEqual(
            (study["latest_attempt_id"], study["latest_attempt_status"]),
            (151, "interrupted"),
        )
        self.assertNotIn("PRIVATE_", json.dumps(warm))

        with self.store.connect() as con:
            plan = " ".join(
                row["detail"]
                for row in con.execute("EXPLAIN QUERY PLAN " + warm_queries[0])
            )
        self.assertIn("USING INDEX jobs_by_created", plan)
        self.assertRegex(
            plan, r"SEARCH job_runs USING COVERING INDEX job_runs_(by_job|identity)"
        )
        self.assertIn("SEARCH attempt USING INTEGER PRIMARY KEY", plan)
        self.assertNotIn("SCAN job_runs", plan)
        self.assertNotIn("USE TEMP B-TREE", plan)
