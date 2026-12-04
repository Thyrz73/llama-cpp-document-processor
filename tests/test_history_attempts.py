"""Verify the SQLite history query and the Flask responses used by browser tests."""

import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from document_processor import config, jobs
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
