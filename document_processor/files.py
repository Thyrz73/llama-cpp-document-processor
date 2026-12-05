"""Small file helpers shared by the job store, the artifacts and the pipeline."""

import errno
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import BinaryIO, TypeGuard

from .observability import current_job_id, event
from .report_text import REPORT_FILE

REPORT_ARCHIVE_DIR = "previous_reports"
_ARCHIVE_TEMP_PREFIX = ".archive-"
_ARCHIVE_TEMP_NAME = re.compile(
    rf"{re.escape(_ARCHIVE_TEMP_PREFIX)}[0-9a-f]{{32}}\.tmp"
)
_ARCHIVE_REPORT_NAME = re.compile(r"[0-9a-f]{64}\.md")
_REPORT_STAGE_PREFIX = f".{REPORT_FILE}."
_REPORT_STAGE_NAME = re.compile(
    rf"{re.escape(_REPORT_STAGE_PREFIX)}[0-9a-f]{{32}}\.tmp"
)
_UNVERIFIABLE_PATH = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENXIO)


def is_report_staging_name(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _REPORT_STAGE_NAME.fullmatch(value) is not None


def atomic_text(path, text):
    """Replace path with UTF-8 text atomically: readers never see a partial file.

    A private, exclusively created temporary in the destination directory is
    closed before replacement. Its context owns cleanup on exceptions; existing
    temporary names are never opened or removed. Python 3.12+ keeps cleanup
    active after close with delete_on_close=False.

    The destination's parents must exist and remain application-controlled and
    stable during creation, replacement and cleanup. This does not protect
    against an actor who can concurrently rename those directories or entries.
    Replacement is atomic on the same filesystem, without a power-loss fsync
    guarantee. I/O errors are logged, then raised.
    """
    path = Path(path)
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete_on_close=False,
        ) as tmp:
            tmp.write(text)
            tmp.close()
            os.replace(tmp.name, path)
    except OSError as exc:
        event(
            "artifact_write_failed",
            logging.ERROR,
            artifact=path.name,
            job_id=current_job_id(),
            error_type=type(exc).__name__,
        )
        raise


def atomic_json(path, data, *, compact=False):
    """Write UTF-8 JSON atomically; compact metadata preserves insertion order."""
    if compact:
        text = json.dumps(
            data,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    else:
        text = json.dumps(data, ensure_ascii=False, indent=2)
    atomic_text(path, text)


def file_hash(path):
    """Hash a file incrementally so an uploaded PDF is not duplicated in memory."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


@contextmanager
def _directory(path: str | Path, parent: int | None = None) -> Iterator[int]:
    """Anchor each directory component without following symlinks."""
    descriptor = os.open(
        path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
    )
    try:
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def _regular_file(
    parent: int, name: str, *, single_link: bool = True
) -> Iterator[BinaryIO]:
    descriptor = os.open(
        name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
    )
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or (single_link and info.st_nlink != 1):
            raise ValueError("Unverifiable artifact file.")
        yield stream


def _file_state(stream: BinaryIO) -> tuple[int, ...]:
    return _stat_state(os.fstat(stream.fileno()))


def _stat_state(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_nlink,
    )


def _copy_digest(
    source: BinaryIO,
    destination: BinaryIO | None,
    check_cancelled: Callable[[], None],
) -> str:
    """Hash the exact bytes copied, in one size-bounded pass over a stable file."""
    before = _file_state(source)
    remaining = before[2]
    digest = hashlib.sha256()
    while remaining:
        check_cancelled()
        content = source.read(min(1024 * 1024, remaining))
        if not content:
            raise ValueError("Report changed during archiving.")
        digest.update(content)
        if destination is not None:
            destination.write(content)
        remaining -= len(content)
    if source.read(1) or before != _file_state(source):
        raise ValueError("Report changed during archiving.")
    return digest.hexdigest()


def source_file_state(
    directory: Path, name: str, *, digest: str | None = None
) -> tuple[int, ...] | None:
    """Check the named source, optionally hashing it, and return its file state.

    The application owns the job directories and does not replace sources
    during a job. Bind the verified descriptor to the current directory entry
    so a file opened before a substitution cannot authorize recovery.
    """
    try:
        with (
            _directory(directory.parent) as jobs,
            _directory(directory.name, jobs) as job,
            _regular_file(job, name) as source,
        ):
            state = _file_state(source)
            if (
                digest is not None
                and _copy_digest(source, None, lambda: None) != digest
            ):
                return None
            entry = os.stat(name, dir_fd=job, follow_symlinks=False)
            if stat.S_ISREG(entry.st_mode) and _stat_state(entry) == state:
                return state
    except ValueError:
        return None
    except OSError as exc:
        if exc.errno not in _UNVERIFIABLE_PATH:
            raise
    return None


def report_file_identity(info: os.stat_result) -> str:
    """Identify the staged inode using fields preserved by a same-directory rename."""
    return f"{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}"


@contextmanager
def stage_report(
    directory: Path, text: str
) -> Iterator[tuple[int, str, os.stat_result]]:
    """Yield the durable private file's job descriptor, basename and identity.

    The configured data root and its ancestors are trusted and stable. The
    caller owns the staged name once yielded and retains it for any committed
    or unresolved publication intent.
    """
    try:
        with (
            _directory(directory.parent.parent.resolve()) as data,
            _directory(directory.parent.name, data) as jobs,
            _directory(directory.name, jobs) as job,
        ):
            # Upload may have just created the job directory and its jobs parent.
            os.fsync(jobs)
            os.fsync(data)
            name = f"{_REPORT_STAGE_PREFIX}{secrets.token_hex(16)}.tmp"
            descriptor = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=job,
            )
            with ExitStack() as cleanup:
                cleanup.callback(os.unlink, name, dir_fd=job)
                try:
                    with os.fdopen(
                        descriptor, "w", encoding="utf-8", closefd=False
                    ) as target:
                        target.write(text)
                        target.flush()
                        os.fsync(descriptor)
                        info = os.fstat(descriptor)
                finally:
                    os.close(descriptor)
                # The staging name must also survive before SQLite can refer to it.
                os.fsync(job)
                cleanup.pop_all()
            yield job, name, info
    except OSError as exc:
        event(
            "artifact_write_failed",
            logging.ERROR,
            artifact=REPORT_FILE,
            job_id=current_job_id(),
            error_type=type(exc).__name__,
        )
        raise


def install_staged_report(job: int, name: str) -> None:
    """Replace the current report and persist the same-directory rename."""
    os.replace(name, REPORT_FILE, src_dir_fd=job, dst_dir_fd=job)
    os.fsync(job)


def _matches_report_file(
    job: int, name: str, identity: str, size: int, digest: str, *, sync=False
) -> bool:
    try:
        with _regular_file(job, name) as report:
            info = os.fstat(report.fileno())
            if (
                info.st_size != size
                or report_file_identity(info) != identity
                or _copy_digest(report, None, lambda: None) != digest
            ):
                return False
            entry = os.stat(name, dir_fd=job, follow_symlinks=False)
            if (
                not stat.S_ISREG(entry.st_mode)
                or entry.st_nlink != 1
                or entry.st_size != size
                or report_file_identity(entry) != identity
            ):
                return False
            if sync:
                os.fsync(report.fileno())
            return True
    except ValueError:
        return False
    except OSError as exc:
        if exc.errno in _UNVERIFIABLE_PATH:
            return False
        raise


def _report_destination_replaceable(job: int) -> bool:
    """A staged report can replace an absent or ordinary single-link report."""
    try:
        previous = os.stat(REPORT_FILE, dir_fd=job, follow_symlinks=False)
    except FileNotFoundError:
        return True
    return stat.S_ISREG(previous.st_mode) and previous.st_nlink == 1


def matches_report_publication(
    directory: Path,
    identity: str,
    size: int,
    digest: str,
    *,
    recovery: bool = False,
    staging_name: str | None = None,
) -> bool:
    """Verify the current report or, during recovery, install its exact staged file.

    The caller must validate the pending attempt and cancellation first. Once
    its intent was committed, the archive, staging name and bytes were already
    durable. Legacy intents have no staging name and require a file sync.
    """
    with ExitStack() as directories:
        try:
            jobs = directories.enter_context(_directory(directory.parent))
            job = directories.enter_context(_directory(directory.name, jobs))
        except OSError as exc:
            if exc.errno in _UNVERIFIABLE_PATH:
                return False
            raise

        legacy = staging_name is None
        if _matches_report_file(
            job, REPORT_FILE, identity, size, digest, sync=recovery and legacy
        ):
            if recovery:
                os.fsync(job)
                if legacy:
                    os.fsync(jobs)
                    with _directory(directory.parent.parent.resolve()) as data:
                        os.fsync(data)
            return True
        if (
            not recovery
            or not is_report_staging_name(staging_name)
            or not _matches_report_file(job, staging_name, identity, size, digest)
        ):
            return False

        # A previous regular report was archived before this intent. Refuse an
        # unexpected link or special file, even when the new staging file matches.
        if not _report_destination_replaceable(job):
            return False
        install_staged_report(job, staging_name)
        return _matches_report_file(job, REPORT_FILE, identity, size, digest)


def archive_report(directory: Path, check_cancelled: Callable[[], None]) -> None:
    """Archive an optional previous report as previous_reports/<raw SHA-256>.md.

    Reuse the artifact reader's descriptor validation. Only a missing source is
    optional; unsafe files, changed content and failed publication abort saving.
    Copy raw bytes once, preserving UTF-8 and line endings without decoding.
    Publish with link(), atomically and without replacing any existing entry;
    existing archives must match the source digest and are never rewritten.

    <data> and its ancestors must be trusted and stable. Open jobs, the job and
    previous_reports without following links; all archive operations use these
    descriptors, even if their pathname is subsequently replaced by a symlink.
    The opened directories must remain application-owned: an actor able to move
    them outside storage or tamper with private temporary entries is out of scope.
    The caller's subsequent report publication also requires stable job parents.
    Sync file bytes before linking and the directories after publication. A
    process crash may leave a private temporary, including a second link to a
    completely published archive.
    """
    with (
        _directory(directory.parent) as jobs,
        _directory(directory.name, jobs) as job,
        ExitStack() as sources,
    ):
        try:
            source = sources.enter_context(_regular_file(job, REPORT_FILE))
        except FileNotFoundError:
            return
        check_cancelled()
        with suppress(FileExistsError):
            os.mkdir(REPORT_ARCHIVE_DIR, mode=0o700, dir_fd=job)
        with _directory(REPORT_ARCHIVE_DIR, job) as archive:
            temporary = f"{_ARCHIVE_TEMP_PREFIX}{secrets.token_hex(16)}.tmp"
            descriptor = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=archive,
            )
            with ExitStack() as cleanup:
                cleanup.callback(os.close, descriptor)
                cleanup.callback(os.unlink, temporary, dir_fd=archive)
                with os.fdopen(descriptor, "wb", closefd=False) as target:
                    digest = _copy_digest(source, target, check_cancelled)
                    target.flush()
                    os.fsync(descriptor)
                check_cancelled()
                name = digest + ".md"
                try:
                    os.link(
                        temporary,
                        name,
                        src_dir_fd=archive,
                        dst_dir_fd=archive,
                        follow_symlinks=False,
                    )
                except FileExistsError:
                    # Multiple links are allowed only for digest-verified, read-only
                    # existing archives: recover a crash between link and unlink.
                    with _regular_file(archive, name, single_link=False) as existing:
                        if _copy_digest(existing, None, check_cancelled) != digest:
                            raise ValueError(
                                "Existing archive digest mismatch."
                            ) from None
                        os.fsync(existing.fileno())
            os.fsync(archive)
        os.fsync(job)


def reconcile_archive_links(directory: Path, linked_names: list[str]) -> bool:
    """Remove proven publication aliases after a job's deletion preflight.

    The application owns the job tree and has stopped writing to it. Only
    accept pairs inside its archive directory that account for both links to
    the same inode and contain the bytes named by the canonical digest.
    """
    try:
        with (
            _directory(directory.parent) as jobs,
            _directory(directory.name, jobs) as job,
            _directory(REPORT_ARCHIVE_DIR, job) as archive,
            ExitStack() as opened,
        ):
            archive_info = os.fstat(archive)
            if (
                archive_info.st_uid != os.geteuid()
                or archive_info.st_mode & 0o022
                or archive_info.st_dev != os.fstat(job).st_dev
            ):
                return False
            groups: dict[tuple[int, ...], list[tuple[str, BinaryIO]]] = {}
            for name in linked_names:
                if not (
                    _ARCHIVE_TEMP_NAME.fullmatch(name)
                    or _ARCHIVE_REPORT_NAME.fullmatch(name)
                ):
                    return False
                stream = opened.enter_context(
                    _regular_file(archive, name, single_link=False)
                )
                info = os.fstat(stream.fileno())
                if (
                    info.st_nlink != 2
                    or info.st_dev != archive_info.st_dev
                    or info.st_uid != archive_info.st_uid
                ):
                    return False
                groups.setdefault(_stat_state(info), []).append((name, stream))

            aliases = []
            for state, group in groups.items():
                if len(group) != 2:
                    return False
                (temporary, _), (name, published) = sorted(
                    group, key=lambda pair: pair[0]
                )
                if (
                    not _ARCHIVE_TEMP_NAME.fullmatch(temporary)
                    or not _ARCHIVE_REPORT_NAME.fullmatch(name)
                    or _copy_digest(published, None, lambda: None)
                    != name.removesuffix(".md")
                ):
                    return False
                os.fsync(published.fileno())
                aliases.append((temporary, name, state))

            # Keep the canonical link durable even if removal of the job is interrupted.
            os.fsync(archive)
            os.fsync(job)
            for temporary, name, state in aliases:
                if any(
                    _stat_state(os.stat(entry, dir_fd=archive, follow_symlinks=False))
                    != state
                    for entry in (temporary, name)
                ):
                    return False
                os.unlink(temporary, dir_fd=archive)
            os.fsync(archive)
    except ValueError:
        return False
    except OSError as exc:
        if exc.errno in _UNVERIFIABLE_PATH:
            return False
        raise
    return True
