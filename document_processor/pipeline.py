"""Analyze one job: extract its PDF, write notes per section, merge them, save the report.

JobRun.execute() runs these steps in order:

1. prepare  check the llama.cpp backend and bind its identity to the artifacts;
2. extract  read the PDF text, with OCR when needed (extraction.py);
3. split    group the pages into sections that fit the section token budget;
4. analyze  ask the model for factual notes on each section;
5. merge    consolidate notes, level by level, until they fit the final prompt;
6. write    ask the model for the final Markdown report;
7. save     publish the report, then commit the job and attempt outcomes together.

Steps 2 to 6 save their results as verified artifacts (artifacts.py), so a
retry reuses finished work instead of calling the model again. Mechanical
checks (reliability.py) run on every generated text, including reused ones.
"""

import copy
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Literal

from . import extraction, prompts, reliability
from .artifacts import ArtifactReuseCache, Artifacts
from .config import fingerprint
from .contracts import AnalysisNote, Chunk, ExtractionResult, JobSnapshot
from .errors import Cancelled, ProcessingError, WorkerStopping
from .files import (
    archive_report,
    atomic_json,
    file_hash,
    install_staged_report,
    stage_report,
)
from .jobs import PREVIEW_FILE, SOURCE_FILE, JobStore, now
from .model_client import ModelClient
from .observability import event, log
from .previews import CHECKPOINT_SECONDS
from .report_text import REPORT_FILE
from .reports import report_filename

# Stages that call the model. Their artifacts also depend on the text transport
# and reliability versions, so fixing either forces a fresh generation.
GENERATION_STAGES = ("section", "merge", "final")
GENERATION_BUDGETS: dict[
    str, Literal["analysis_tokens", "merge_tokens", "final_tokens"]
] = {
    "section": "analysis_tokens",
    "merge": "merge_tokens",
    "final": "final_tokens",
}
# Name of the final report artifact; reliability.report_warnings() reads its checks.
FINAL_ARTIFACT = REPORT_FILE
# A merge consolidates at most this many neighbouring notes.
MERGE_GROUP_SIZE = 4
# The final prompt receives at most this many notes.
MAX_FINAL_NOTES = 4
# Every merge level must reduce the number of notes, so this limit is only a
# safety net: 32 levels of groups of 4 already exceed any realistic PDF.
MAX_MERGE_LEVELS = 32
# Ordinary extraction updates share one persistence budget (SQLite, preview and logs).
EXTRACTION_PROGRESS_SECONDS = 1.0
# Any number in raw text, for the historical "missing numeric items" counter.
RAW_NUMBER = re.compile(r"(?<!\w)[+-]?\d+(?:[.,]\d+)?")


@dataclass(frozen=True)
class Runtime:
    """Everything the pipeline needs from the application.

    app.analyze_job() builds one for each run from the deployment settings;
    tests can build their own to run the pipeline without the web app.
    """

    store: JobStore
    # Creates a configuration snapshot for jobs saved before snapshots existed.
    new_snapshot: Callable[[dict[str, object]], JobSnapshot]
    # Returns a client for the deployment's llama.cpp server, bound to a job configuration.
    model_client: Callable[[JobSnapshot], ModelClient]
    # Tells whether the job's cancellation was requested; called very often.
    cancellation_requested: Callable[[str], bool]
    # Whether to write live_preview.json, and how many characters each channel keeps.
    live_output: bool
    preview_chars: int


def plan_groups(notes, fits, max_group=MERGE_GROUP_SIZE):
    """Partition in order, never silently dropping a note that does not fit.

    A singleton may pass through unchanged, but at least one group must reduce
    the note count. The caller enforces a level/call budget as a second guard.
    """
    groups: list[list[Any]] = []
    current: list[Any] = []
    for note in notes:
        candidate = current + [note]
        if current and (len(candidate) > max_group or not fits(candidate)):
            groups.append(current)
            current = [note]
        else:
            current = candidate
    if current:
        groups.append(current)
    if not any(len(group) > 1 for group in groups):
        raise ProcessingError(
            "merge_impossible",
            "Notes cannot be merged within the context budget. Start a new job with adjusted budgets.",
        )
    return groups


def run(job_id: str, runtime: Runtime) -> None:
    """Analyze job_id with the services provided by runtime (see Runtime)."""
    JobRun(job_id, runtime).execute()


class JobRun:
    """One attempt to analyze one job."""

    config_revision = 0

    def __init__(self, job_id: str, runtime: Runtime) -> None:
        """Load the job and refuse runs that cannot succeed before recording an attempt."""
        self.job_id = job_id
        self.runtime = runtime
        self.store = runtime.store
        self.directory = self.store.job_dir(job_id)
        self.job = self.store.get_job(job_id)
        self.question = self.job["question"].strip()
        self.config = self._load_config()
        if self.config.get("pipeline_version") != 2:
            raise ProcessingError(
                "pipeline_incompatible",
                "This job requires a different pipeline version. Start a new analysis.",
            )
        if file_hash(self.directory / SOURCE_FILE) != self.config["source_hash"]:
            raise ProcessingError(
                "source_changed", "The source PDF changed. Start a new analysis."
            )
        if self.store.attempt_count(job_id) >= self.config["max_attempts"]:
            raise ProcessingError(
                "retry_limit", "The retry limit was reached. Start a new analysis."
            )
        self.artifacts = Artifacts(self.directory, self.config)
        self._artifact_cache = ArtifactReuseCache()
        self.preview_path = self.directory / PREVIEW_FILE
        self.preview_payload: dict[str, Any] | None = None
        self.preview_persisted_at = float("-inf")
        self.calls = 0
        self.saving_step: tuple[int, float] | None = None
        self.report_prepared = False
        self.last_percent: int | None = None
        self.extraction_phase: str | None = None
        self.extraction_persisted_at = float("-inf")
        self.phase_args: dict[str, Any] = {}
        # Last stage label written by _phase(); previews reuse it without a database read.
        self.phase_label = self.job["stage"]
        self.quality: dict[str, Any] = {"version": reliability.VERSION, "steps": {}}
        self.identity: dict[str, Any] | None = None  # set by _prepare()
        self.evidence: dict[str, Any] | None = None  # set by _extract()
        self._prepared_evidence: reliability.PreparedEvidence | None = None
        self._generation_audit: (
            tuple[str, tuple[int, ...], int, dict | None, dict] | None
        ) = None

        # A factory failure must leave no attempt. Until the recorder is
        # acquired, initialization owns the client and closes it on failure.
        self.model = runtime.model_client(self.config)
        try:
            self.model.cancel_check = lambda: runtime.cancellation_requested(job_id)
            self.recorder = self.store.start_attempt(
                job_id, self.job.get("queued_at") or self.job["created_at"]
            )
            self.config_revision = self.recorder.config_revision
        except BaseException:
            self._cleanup("session_close", lambda: self.model.session.close())
            raise

    def execute(self):
        """Run each step and hand successful completion to the job store."""
        try:
            self._prepare()
            extracted = self._extract()
            chunks = self._split(extracted)
            notes = self._analyze_sections(chunks)
            final_instruction = prompts.instruction(
                self.config,
                "final",
                self.question,
                f"Pages with insufficient extracted/OCR text: {extracted['missing']}. "
                f"OCR pages: {extracted['ocr_pages']}.",
            )
            notes, final_text, evidence_limit = self._merge_until_final_fits(
                notes, final_instruction
            )
            final = self._write_final(
                notes, final_text, evidence_limit, final_instruction, len(chunks)
            )
            self._save_report(final, extracted, len(chunks))
            self.model.check_cancelled()
            self.store.complete_report(self.job_id, self.recorder.run_id)
        except BaseException as exc:
            self._record_unfinished_attempt(exc)
            raise
        finally:
            self._cleanup(
                "preview_discard", lambda: self.store.previews.discard(self.job_id)
            )
            self._cleanup("session_close", lambda: self.model.session.close())
        log.info(
            "job_finished job_id=%s pages=%d chunks=%d calls=%d",
            self.job_id,
            extracted["page_count"],
            len(chunks),
            self.calls,
        )

    def _cleanup(self, operation: str, action: Callable[[], None]) -> None:
        """Attempt one cleanup action without logging private exception details."""
        try:
            action()
        except BaseException as exc:
            event(
                "job_cleanup_failed",
                logging.ERROR,
                job_id=self.job_id,
                operation=operation,
                error_type=type(exc).__name__,
            )

    def _record_unfinished_attempt(self, exc: BaseException) -> None:
        """Retain pending publications for recovery and record other failures."""
        if isinstance(exc, Cancelled):
            status, metrics = "cancelled", {"error_code": "cancelled"}
        elif self.report_prepared:
            # Keep the saving step and attempt available for recovery of the
            # exact staged or published inode.
            return
        elif isinstance(exc, WorkerStopping):
            status, metrics = "interrupted", {"stop_category": "interrupted"}
        else:
            status, metrics = "failed", {"error_code": "report_save_failed"}
        handle = self.saving_step
        if handle is not None:
            self._cleanup(
                "step_end", lambda: self.recorder.end(handle, status, metrics)
            )
        self._cleanup(
            "attempt_provenance", lambda: self.recorder.provenance(self._provenance())
        )
        self._cleanup("attempt_finish", lambda: self.recorder.finish(status))

    def _provenance(self) -> dict:
        model = self.model
        return {
            **model.capabilities,
            "tokenization_calls": model.tokenization_calls,
            "tokenization_ms": model.tokenization_ms,
            "tokenization_cache_hits": model.tokenization_cache_hits,
            "generation_calls": self.calls,
        }

    # Steps --------------------------------------------------------------------

    def _load_config(self) -> JobSnapshot:
        """Return the job's snapshot, creating one with current settings for older jobs."""
        config: JobSnapshot | None = self.store.load_config(self.job_id)
        if config is None:
            # Historic artifacts remain untouched. Their original settings are unknowable.
            config = self.runtime.new_snapshot({})
            config["warnings"].append("legacy_recomputed")
            config["source_hash"] = file_hash(self.directory / SOURCE_FILE)
            self.store.save_config(self.job_id, config)
        return config

    def _prepare(self):
        """Inspect the backend and refuse to reuse notes written by another model."""
        self._phase("preparing", "Preparing document", 2)
        capabilities = self.model.inspect_identity()
        event(
            "backend_checked",
            job_id=self.job_id,
            status=capabilities.get("status", "unknown"),
        )
        self.recorder.provenance(capabilities)
        # A name is only a weak identity. Unknown fields remain unknown in diagnostics.
        self.identity = {
            "model_id_hash": fingerprint(self.model.model()),
            "template_hash": capabilities.get("template_hash"),
            "engine_sampling_hash": fingerprint(capabilities["sampling"])
            if capabilities.get("sampling")
            else None,
            "version": capabilities.get("version"),
        }
        self.artifacts.bind_identity(self.identity)

    def _extract(self) -> ExtractionResult:
        """Read the PDF text (or reuse it) and build the source evidence ledger."""

        def extract():
            pages, count, missing, ocr = extraction.extract_pdf(
                self.directory / SOURCE_FILE,
                self.config["extraction"],
                progress=self._extraction_progress,
            )
            return json.dumps(
                {
                    "pages": pages,
                    "page_count": count,
                    "missing": missing,
                    "ocr_pages": ocr,
                },
                ensure_ascii=False,
            )

        extracted: ExtractionResult = json.loads(
            self._step(
                "extracted.json",
                "extraction",
                {
                    "source": self.config["source_hash"],
                    "extraction": self.config["extraction"],
                },
                extract,
            )
        )
        evidence_dependencies = {
            "extraction": fingerprint(extracted),
            "version": reliability.VERSION,
        }
        evidence_json, _ = self._read_artifact(
            "source_evidence.json", evidence_dependencies
        )
        if evidence_json is None:
            evidence = reliability.build_evidence(
                extracted["pages"],
                extracted["page_count"],
                extracted["missing"],
                extracted["ocr_pages"],
            )
            evidence_json = json.dumps(evidence, ensure_ascii=False)
            self.artifacts.write(
                "source_evidence.json", evidence_json, evidence_dependencies
            )
        self.evidence = json.loads(evidence_json)
        self.store.update_job(self.job_id, pages=extracted["page_count"])
        return extracted

    def _extraction_progress(self, label: str) -> None:
        """Persist page progress at most once per second, except at phase boundaries.

        Keep every callback cancellable, even when its writes and logs are skipped.
        The first/last page and every extraction/OCR transition bypass the timer.
        """
        matched = re.search(r"page (\d+)/(\d+)", label)
        args = {"index": int(matched[1]), "total": int(matched[2])} if matched else {}
        code = "ocr" if label.startswith("OCR") else "extraction"
        current = time.monotonic()
        last_page = bool(args) and args["index"] == args["total"]
        if (
            code == self.extraction_phase
            and not last_page
            and current - self.extraction_persisted_at < EXTRACTION_PROGRESS_SECONDS
        ):
            self.model.check_cancelled()
            return
        percent = 2 + round(5 * args.get("index", 0) / max(1, args.get("total", 1)))
        self._phase(code, label, max(self.last_percent or 0, percent), **args)
        self.extraction_phase = code
        self.extraction_persisted_at = current

    def _split(self, extracted: ExtractionResult) -> list[Chunk]:
        """Group the pages into sections that fit the section token budget."""
        self._phase("chunking", "Splitting document", 7)
        budget = self.config["chunk_tokens"]
        chunks: list[Chunk] = json.loads(
            self._step(
                "chunks.json",
                "chunking",
                {
                    "extracted": fingerprint(extracted),
                    "budget": budget,
                    "identity": self.identity,
                    "chunk_format_version": 3,
                },
                lambda: json.dumps(
                    extraction.make_chunks(extracted["pages"], self.model, budget),
                    ensure_ascii=False,
                ),
            )
        )
        if not chunks:
            raise ProcessingError(
                "empty_document", "Document contains no analyzable text."
            )
        self.store.update_job(
            self.job_id, total_chunks=len(chunks), progress_percent=10
        )
        event("sections_ready", job_id=self.job_id, total_chunks=len(chunks))
        return chunks

    def _analyze_sections(self, chunks: Sequence[Chunk]) -> list[AnalysisNote]:
        """Ask the model for factual notes on each section, in document order."""
        notes: list[AnalysisNote] = []
        total = len(chunks)
        # _step invokes these callbacks synchronously before the next iteration.
        for index, chunk in enumerate(chunks):
            self._phase(
                "section",
                f"Analyzing section {index + 1}/{total}",
                10 + round(70 * index / total),
                index=index + 1,
                total=total,
                pages=chunk["pages"],
            )
            instruction = prompts.instruction(
                self.config,
                "section",
                self.question,
                f"Excerpt {index + 1} of {total}. Physical PDF pages: {chunk['pages']}. "
                "Page references inside source prose are not extraction metadata.",
            )
            name = f"analysis_{index:04d}.md"
            answer = self._step(
                name,
                "section",
                {
                    "chunk": fingerprint(chunk),
                    "instruction": fingerprint(instruction),
                    "identity": self.identity,
                },
                lambda: self._generate(
                    "section",
                    instruction,  # noqa: B023
                    chunk["text"],  # noqa: B023
                    self.config["analysis_tokens"],
                    chunk["pages"],  # noqa: B023
                ),
            )
            check = self._check(name, answer, chunk["pages"], [index])
            notes.append(
                reliability.note(
                    answer,
                    chunk["pages"],
                    [index],
                    (issue["code"] for issue in check["issues"]),
                )
            )
            self.store.update_job(
                self.job_id,
                done_chunks=index + 1,
                progress_percent=10 + round(70 * (index + 1) / total),
            )
        return notes

    def _merge_until_final_fits(self, notes, final_instruction):
        """Merge notes level by level until the final prompt fits them.

        Return (notes, final_text, final_evidence_limit). The loop ends as soon
        as at most MAX_FINAL_NOTES notes fit the final prompt. It cannot run
        forever: every level must reduce the number of notes (see
        _merge_level) and MAX_MERGE_LEVELS bounds the number of levels.
        """
        merge_instruction = prompts.instruction(self.config, "merge", self.question)
        level = 0
        while True:
            self.model.current_stage = "final"
            self.model.check_cancelled()
            # More notes require a merge regardless of final prompt size.
            if len(notes) <= MAX_FINAL_NOTES:
                final_text, final_fits, final_evidence_limit = (
                    reliability.prepare_input(
                        notes,
                        self.evidence,
                        lambda text: self.model.fits(
                            final_instruction, text, self.config["final_tokens"]
                        )[0],
                    )
                )
                if final_fits:
                    return notes, final_text, final_evidence_limit
            if len(notes) < 2 or level >= MAX_MERGE_LEVELS:
                raise ProcessingError(
                    "merge_impossible",
                    "The final report cannot fit the configured context.",
                )
            notes = self._merge_level(notes, level, merge_instruction)
            level += 1

    def _merge_level(self, notes, level, merge_instruction):
        """Consolidate neighbouring notes once; return the shorter list of notes."""
        self.model.current_stage = "merge"
        evidence_limits = {}

        def group_fits(group):
            """Tell plan_groups whether a group fits the merge prompt; remember its evidence limit."""
            _, fits, limit = reliability.prepare_input(
                group,
                self.evidence,
                lambda text: self.model.fits(
                    merge_instruction, text, self.config["merge_tokens"]
                )[0],
            )
            evidence_limits[fingerprint(group)] = limit
            return fits

        groups = plan_groups(notes, group_fits)
        reduced = []
        # _step invokes these callbacks synchronously before the next iteration.
        for index, group in enumerate(groups):
            if len(group) == 1:
                reduced.append(group[0])
                continue
            self._phase(
                "merge",
                f"Merging level {level + 1}, group {index + 1}/{len(groups)}",
                min(94, 81 + level * 4),
                level=level + 1,
                index=index + 1,
                total=len(groups),
            )
            evidence_limit = evidence_limits[fingerprint(group)]
            text = reliability.combined(group, self.evidence, evidence_limit)
            name = f"merge_{level:02d}_{index:04d}.md"
            source_pages = sorted({page for item in group for page in item["pages"]})
            answer = self._step(
                name,
                "merge",
                {
                    "notes": fingerprint(group),
                    "input": fingerprint(text),
                    "instruction": fingerprint(merge_instruction),
                    "identity": self.identity,
                },
                lambda: self._generate(
                    "merge",
                    merge_instruction,
                    text,  # noqa: B023
                    self.config["merge_tokens"],
                    source_pages,  # noqa: B023
                ),
            )
            merged = reliability.merge_note(answer, group)
            check = self._check(
                name, answer, merged["pages"], merged["sections"], evidence_limit
            )
            merged["warning_codes"] = sorted(
                set(merged["warning_codes"])
                | {issue["code"] for issue in check["issues"]}
            )
            reduced.append(merged)
        if len(reduced) >= len(notes):
            raise ProcessingError(
                "merge_impossible", "The merge plan did not reduce its input."
            )
        return reduced

    def _write_final(
        self, notes, final_text, evidence_limit, final_instruction, chunk_count
    ):
        """Ask the model for the final Markdown report (or reuse it) and check it."""
        self._phase("final", "Writing final report", 95)
        source_pages = sorted({page for item in notes for page in item["pages"]})
        final = self._step(
            FINAL_ARTIFACT,
            "final",
            {
                "notes": fingerprint(notes),
                "input": fingerprint(final_text),
                "instruction": fingerprint(final_instruction),
                "identity": self.identity,
            },
            lambda: self._generate(
                "final",
                final_instruction,
                final_text,
                self.config["final_tokens"],
                source_pages,
            ),
        )
        self._check(
            FINAL_ARTIFACT, final, source_pages, range(chunk_count), evidence_limit
        )
        return final

    def _save_report(self, final, extracted, chunk_count):
        """Archive the previous report and publish the new file with recovery metadata."""
        self._phase("saving", "Saving report", 99)
        handle = self.recorder.start("saving", "report")
        self.saving_step = handle
        header = prompts.report_header(
            self.config,
            self.job["filename"],
            extracted["page_count"],
            chunk_count,
            extracted["missing"],
            extracted["ocr_pages"],
        )
        report_text = (
            header
            + final
            + "\n"
            + reliability.report_warnings(
                self.quality, prompts.deterministic_language(self.config)
            )
        )
        name = report_filename(final, self.job["filename"])
        digest = hashlib.sha256(report_text.encode("utf-8")).hexdigest()
        archive_report(self.directory, self.model.check_cancelled)

        with stage_report(self.directory, report_text) as (job, staging_name, staged):
            try:
                self.model.check_cancelled()
                # Retain the file unless a failed prepare can be shown to have
                # left no intent. An exception can arrive after the commit.
                self.report_prepared = True
                self.recorder.prepare_report(
                    handle,
                    name=name,
                    digest=digest,
                    staged=staged,
                    staging_name=staging_name,
                    config_hash=self.artifacts.config_hash,
                    provenance=self._provenance(),
                )
            except BaseException:
                if self.report_prepared:
                    with suppress(sqlite3.Error):
                        self.report_prepared = self.recorder.has_report_intent(
                            staging_name
                        )
                raise
            finally:
                if not self.report_prepared:
                    self._cleanup(
                        "report_stage_discard",
                        lambda: os.unlink(staging_name, dir_fd=job),
                    )
            install_staged_report(job, staging_name)

    # Helpers ------------------------------------------------------------------

    def _read_artifact(
        self, name: str, dependencies: Mapping[str, object], stage: str | None = None
    ) -> tuple[str | None, dict[str, Any]]:
        """Prefer this configuration, then verified history; retain generation origin."""
        cached = self.artifacts.read(name, dependencies)
        budget_key = GENERATION_BUDGETS.get(stage or "")
        provenance: dict[str, Any] = {"artifact_reused": True}
        if cached is not None:
            provenance.update(
                artifact_source_name=name,
                artifact_source_revision=self.config_revision,
                artifact_source_config_hash=self.artifacts.config_hash,
                artifact_source_sha256=self.artifacts.manifest["artifacts"][name][
                    "sha256"
                ],
            )
            if budget_key is not None:
                provenance["output_budget"] = self.config.get(budget_key)
        elif self.config_revision:
            reused = self.artifacts.read_compatible(
                name,
                dependencies,
                store=self.store,
                job_id=self.job_id,
                revision=self.config_revision,
                cache=self._artifact_cache,
                budget_key=budget_key,
                check_cancelled=self.model.check_cancelled,
            )
            if reused is not None:
                cached = reused.text
                provenance.update(
                    artifact_source_name=reused.name,
                    artifact_source_revision=reused.source_revision,
                    artifact_source_config_hash=reused.source_config_hash,
                    artifact_source_sha256=reused.sha256,
                )
                if budget_key is not None:
                    provenance["output_budget"] = reused.generation_budget
        if cached is not None:
            self.model.check_cancelled()
            if budget_key is not None:
                provenance["requested_output_budget"] = self.config.get(budget_key)
        return cached, provenance

    def _phase(self, code, label, percent=None, **args):
        """Persist stable phase identifiers alongside the historical English label."""
        self.model.check_cancelled()
        self.phase_args, self.phase_label = args, label
        values = {"stage": label, "phase_code": code, "phase_args": json.dumps(args)}
        if percent is not None and percent != self.last_percent:
            values["progress_percent"] = percent
            self.last_percent = percent
        self.store.update_job(self.job_id, **values)
        # Page extraction can be frequent: phase changes belong in INFO, page detail in DEBUG.
        event(
            "job_phase",
            logging.DEBUG if code in ("extraction", "ocr") else logging.INFO,
            job_id=self.job_id,
            stage=code,
            progress_percent=percent,
            **args,
        )
        if code != "saving":
            self._write_preview(
                code,
                force=code not in ("extraction", "ocr")
                or bool(args)
                and args.get("index") == args.get("total"),
                content="",
                reasoning="",
                active=False,
                metrics={},
            )

    def _write_preview(self, phase_code, *, force=False, **fields):
        """Refresh memory immediately; checkpoint boundaries and active text every 20s."""
        if not self.runtime.live_output:
            return
        payload = {
            "phase": self.phase_label,
            "phase_code": phase_code,
            "phase_args": self.phase_args,
            "updated_at": now(),
            "_attempt_id": self.recorder.run_id,
            **fields,
        }
        for field in ("content", "reasoning"):
            payload[field] = payload.get(field, "")[-self.runtime.preview_chars :]
        previous = self.preview_payload or {}
        boundary = any(
            payload.get(key) != previous.get(key)
            for key in ("phase_code", "active", "started_at")
        )
        current = time.monotonic()
        checkpoint = (
            payload.get("active")
            and (payload["content"] or payload["reasoning"])
            and current - self.preview_persisted_at >= CHECKPOINT_SECONDS
        )
        # Cache owns a copy of the bounded payload, including nested metrics.
        self.store.previews.put(self.job_id, payload, self.runtime.preview_chars)
        self.preview_payload = payload
        if force or boundary or checkpoint:
            atomic_json(self.preview_path, payload)
            self.preview_persisted_at = current

    def _step(
        self,
        name: str,
        stage: str,
        dependencies: Mapping[str, object],
        compute: Callable[[], str],
    ) -> str:
        """Reuse a verified artifact, or run compute() and save its text.

        Every outcome (reused, done, failed or cancelled) is recorded with its
        measurements, so failed attempts remain visible in the metrics.
        """
        model = self.model
        model.check_cancelled()
        generation = stage in GENERATION_STAGES
        if generation:
            # Reused artifacts must be audited in this attempt, even if their text
            # happens to match a generation from an earlier step.
            self._generation_audit = None
            model.current_metrics = {}
            # Pre-fix artifacts may contain Latin-1-decoded UTF-8 even when
            # their file hashes are valid. Recompute on an explicit retry;
            # never try to repair their Unicode strings heuristically.
            dependencies = {
                **dependencies,
                "text_transport_version": 1,
                "reliability_version": reliability.VERSION,
            }
        handle = self.recorder.start(stage, name)
        before_calls, before_ms = model.tokenization_calls, model.tokenization_ms
        before_hits = model.tokenization_cache_hits
        try:
            cached, provenance = self._read_artifact(name, dependencies, stage)
            if cached is not None:
                self.recorder.end(handle, "reused", provenance)
                if generation:
                    self._write_preview(
                        stage,
                        force=True,
                        content=cached[-self.runtime.preview_chars :],
                        content_chars=len(cached),
                        reasoning="",
                        reasoning_chars=0,
                        active=False,
                        metrics=provenance,
                    )
                return cached
            result = compute()
            model.check_cancelled()
            self.artifacts.write(name, result, dependencies)
            measurements = dict(model.current_metrics) if generation else {}
            if generation:
                measurements["output_budget"] = self.config[GENERATION_BUDGETS[stage]]
            measurements.update(
                tokenization_calls=model.tokenization_calls - before_calls,
                tokenization_ms=model.tokenization_ms - before_ms,
                tokenization_cache_hits=model.tokenization_cache_hits - before_hits,
            )
            self.recorder.end(handle, "done", measurements)
            return result
        except Exception as exc:
            measurements = dict(model.current_metrics) if generation else {}
            if isinstance(exc, WorkerStopping):
                status = "interrupted"
                measurements["stop_category"] = "interrupted"
            else:
                status = "cancelled" if isinstance(exc, Cancelled) else "failed"
                measurements["error_code"] = getattr(exc, "code", "step_failed")
            self._cleanup(
                "step_end", lambda: self.recorder.end(handle, status, measurements)
            )
            raise

    def _generate(
        self,
        stage: str,
        instruction: str,
        text: str,
        budget: int,
        source_pages: Sequence[int],
    ) -> str:
        """Call the model once within the call budget, publishing bounded previews."""
        self._generation_audit = None
        if self.calls >= self.config["max_calls"]:
            raise ProcessingError(
                "call_limit", "The job exceeded its generation-call limit."
            )
        self.calls += 1
        model = self.model
        model.current_stage = stage
        started, started_at = time.monotonic(), now()
        model.current_metrics = {}
        limit = self.runtime.preview_chars

        def live(content, reasoning, completed):
            """Write a cheap public preview, keeping useful text and reasoning separate."""
            if not self.runtime.live_output:
                return
            stats = dict(model.current_metrics)
            self._write_preview(
                stage,
                force=completed,
                content=content[-limit:],
                reasoning=reasoning[-limit:],
                content_chars=stats.get("content_chars", len(content)),
                reasoning_chars=stats.get("reasoning_chars", len(reasoning)),
                active=not completed,
                started_at=started_at,
                elapsed_seconds=round(time.monotonic() - started, 1),
                metrics=stats,
            )

        live("", "", False)
        try:
            answer = model.complete(
                instruction,
                text,
                budget,
                on_update=live if self.runtime.live_output else None,
            )
        except Exception:
            # The stream need not emit a final callback on failure, cancellation or shutdown.
            # Flush the last useful bounded text, retaining the original processing error.
            if self.runtime.live_output and self.preview_payload is not None:
                try:
                    fields = {
                        key: self.preview_payload[key]
                        for key in (
                            "content",
                            "reasoning",
                            "content_chars",
                            "reasoning_chars",
                            "started_at",
                            "elapsed_seconds",
                        )
                        if key in self.preview_payload
                    }
                    self._write_preview(
                        stage,
                        force=True,
                        **fields,
                        active=False,
                        metrics=dict(model.current_metrics),
                    )
                except BaseException as exc:
                    event(
                        "preview_checkpoint_failed",
                        logging.ERROR,
                        job_id=self.job_id,
                        error_type=type(exc).__name__,
                    )
            raise
        # Public metrics contain counts only; detailed source values stay local.
        source_pages = tuple(sorted(set(source_pages)))
        check = self._audit(answer, source_pages)
        self._generation_audit = (
            answer,
            source_pages,
            reliability.VERSION,
            self.evidence,
            check,
        )
        # Retain historical recall counters for benchmark/API compatibility.
        # These raw-string differences are not numerical or citation validation.
        references = set(reliability.PAGE_REFERENCE.findall(text))
        output_references = set(reliability.PAGE_REFERENCE.findall(answer))
        numbers = set(RAW_NUMBER.findall(text))
        output_numbers = set(RAW_NUMBER.findall(answer))
        model.current_metrics["quality_checks"] = {
            "source": "mechanical_warning_only",
            "semantic_validation": False,
            "warnings": len(check["issues"]),
            "numeric_checks": check["numeric"]["checked"],
            "missing_page_references": len(references - output_references),
            "unseen_page_references": len(output_references - references),
            "missing_numeric_items": len(numbers - output_numbers),
        }
        return answer

    def _audit(self, text, source_pages):
        """Share only normalization of this attempt's unchanged source evidence."""
        self._prepared_evidence = reliability.prepare_evidence(
            self.evidence, self._prepared_evidence
        )
        return reliability.audit(
            text, self.evidence, source_pages, prepared=self._prepared_evidence
        )

    def _check(self, name, text, source_pages, sections, evidence_limit=None):
        """Run the reliability checks on a generated text, new or reused, and save the results.

        The results, with the pages and sections the step covered, go to
        quality_checks.json rather than into the Markdown text.
        """
        source_pages = tuple(sorted(set(source_pages)))
        pending, self._generation_audit = self._generation_audit, None
        if (
            pending is not None
            and pending[:3] == (text, source_pages, reliability.VERSION)
            and pending[3] is self.evidence
        ):
            check = copy.deepcopy(pending[4])
        else:
            check = self._audit(text, source_pages)
        check.update(
            input_pages=sorted(set(source_pages)), source_sections=sorted(set(sections))
        )
        if evidence_limit is not None:
            check["evidence_prompt_limit"] = evidence_limit
        self.quality["steps"][name] = check
        atomic_json(
            self.artifacts.root / "quality_checks.json", self.quality, compact=True
        )
        return check
