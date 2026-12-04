"""Write-once, crash-safe archive of one review generation under `<root>/<generation_id>/`.

Lifecycle of a run directory:

1. `inputs.json` is written before the reviewer is dispatched (verbatim prompts, tools, digests).
2. On acceptance, `review.json` and then `archive.json` (digests of both files) are written.
   On failure, `archive.json` alone records the error, and whether it is retryable.

Every file is written atomically (temporary file, fsync, `os.replace`, directory fsync) and
never overwritten. A crash between `review.json` and `archive.json` is completed on resume
without any new model call. Only one process may hold a run directory at a time.
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from ape_review.schema import Review, StrictModel, sha256_bytes

INPUTS = "inputs.json"
REVIEW = "review.json"
ARCHIVE = "archive.json"


def mode_root(root: Path, *, mock: bool) -> Path:
    """The artifact root for this mode. Real runs keep their historical location."""
    return Path(root) / ".mock" if mock else Path(root)


class ArchiveError(RuntimeError):
    """A run-directory operation was refused; nothing was written."""


class ArchiveLocked(ArchiveError):
    """Another process holds this generation's run directory."""


class ArchiveIntegrityError(ArchiveError):
    """A run directory's files are missing, inconsistent or tampered with."""


class ArchiveModeError(ArchiveError):
    """A review belongs to the other execution mode."""


class RunInputs(StrictModel):
    # Omit the default to keep existing execute inputs byte-identical on resume.
    mock: bool = Field(default=False, exclude_if=lambda mock: not mock)
    generation_id: str
    reviewer: str  # the registered reviewer name; with `effective_config`, what to rebuild
    reviewer_id: str
    case_id: str
    pr_number: int | None
    base_sha: str
    reviewed_head_sha: str
    patch_sha256: str
    #: Digest of the title and description as shown (text and provenance status); `None` in runs
    #: sealed before it entered the generation identity.
    pr_text_sha256: str | None = None
    cutoff_at: str | None
    prompts: dict[str, str]
    tool_schemas: dict[str, Any]
    corpus_digests: dict[str, str]
    parent_generation_id: str | None
    effective_config: dict[str, Any]
    models: dict[str, Any]
    scaffolds: dict[str, Any]
    sample_index: int

    def is_mock_review(self, review: Review) -> bool:
        """Pre-namespace archives recorded mock execution only in the review's step traces."""
        return self.mock or any(step.model == "mock" for step in review.trace)

    def check_review_mode(self, review: Review, run_dir: Path, *, mock: bool) -> None:
        is_mock = self.is_mock_review(review)
        if is_mock != mock:
            mode = "mock" if is_mock else "execute"
            requested = "mock" if mock else "execute"
            raise ArchiveModeError(f"{run_dir}: refusing {mode} review in {requested} mode")


class ArchiveRecord(StrictModel):
    """Seal of a finished attempt. On disk the review lives only in `review.json`."""

    generation_id: str
    inputs_sha256: str
    review_sha256: str | None = None
    status: Literal["accepted", "failed"]
    error: str | None = None
    retryable: bool = False
    review: Review | None = None


def _encode(model: BaseModel, **dump: Any) -> bytes:
    text = json.dumps(model.model_dump(mode="json", **dump), sort_keys=True, indent=2, ensure_ascii=False)
    return (text + "\n").encode("utf-8")


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_once(path: Path, data: bytes) -> None:
    if path.exists():
        raise ArchiveError(f"{path} already exists; archive files are write-once")
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


class RunArchive:
    """One generation's run directory. Use as a context manager to release the lock."""

    def __init__(self, root: Path, generation_id: str) -> None:
        if not generation_id or Path(generation_id).name != generation_id or generation_id.startswith("."):
            raise ValueError(f"generation_id {generation_id!r} is not a plain directory name")
        self.generation_id = generation_id
        self.run_dir = Path(root) / generation_id
        self._lock_fd: int | None = None
        self._prepared = False

    def __enter__(self) -> RunArchive:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._lock_fd is not None:
            os.close(self._lock_fd)  # closing the descriptor releases the flock
            self._lock_fd = None

    # --- Paths and locking ---------------------------------------------------------------------

    @property
    def inputs_path(self) -> Path:
        return self.run_dir / INPUTS

    @property
    def review_path(self) -> Path:
        return self.run_dir / REVIEW

    @property
    def archive_path(self) -> Path:
        return self.run_dir / ARCHIVE

    def _acquire(self) -> None:
        if self._lock_fd is not None:
            return
        fd = os.open(self.run_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise ArchiveLocked(f"another run holds {self.run_dir}") from None
        self._lock_fd = fd

    def _require_prepared(self) -> None:
        if not self._prepared:
            raise ArchiveError("call prepare_inputs() before recording an outcome")

    # --- Lifecycle -----------------------------------------------------------------------------

    def prepare_inputs(self, inputs: RunInputs, *, resume: bool = False) -> Path:
        """Write `inputs.json` before dispatch, or, on resume, check it and requeue if allowed.

        A fresh run needs an absent or empty directory. A resume needs the same inputs byte for
        byte, and no accepted review or non-retryable failure. A retryable failure's record is
        set aside as `failure-<n>.json` so the attempt can run again.
        """
        if inputs.generation_id != self.generation_id:
            raise ArchiveError(f"inputs are for {inputs.generation_id!r}, not {self.generation_id!r}")
        data = _encode(inputs)
        if not resume:
            self.run_dir.mkdir(parents=True, exist_ok=True)
            self._acquire()
            if any(not path.name.startswith(".") for path in self.run_dir.iterdir()):
                raise ArchiveError(f"{self.run_dir} already holds a run; resume it instead")
            _write_once(self.inputs_path, data)
            self._prepared = True
            return self.inputs_path

        if not self.run_dir.is_dir():
            raise ArchiveError(f"nothing to resume: {self.run_dir} does not exist")
        self._acquire()
        if not self.inputs_path.is_file():
            raise ArchiveError(f"nothing to resume: {self.inputs_path} was never written")
        if self.inputs_path.read_bytes() != data:
            raise ArchiveError(f"{self.inputs_path} differs from this run's inputs; refusing to resume")
        if self.review_path.exists() and not self.archive_path.exists():
            raise ArchiveError("an accepted review awaits archiving; call recover_on_resume()")
        if self.archive_path.exists():
            record = self._read_record()
            if record.status == "accepted":
                raise ArchiveError(f"{self.generation_id} is already finished")
            if not record.retryable:
                raise ArchiveError(f"{self.generation_id} failed in the model ({record.error}); nothing to requeue")
            attempt = len(list(self.run_dir.glob("failure-*.json"))) + 1
            os.replace(self.archive_path, self.run_dir / f"failure-{attempt}.json")
            _fsync_dir(self.run_dir)
        self._prepared = True
        return self.inputs_path

    def accept_review(self, review: Review) -> ArchiveRecord:
        """Archive an accepted review; an empty `findings` list is a valid, accepted review."""
        self._require_prepared()
        inputs = self._read_inputs()
        if review.generation_id != self.generation_id or review.case_id != inputs.case_id:
            raise ArchiveError(
                f"review for ({review.generation_id}, {review.case_id}) does not match "
                f"({self.generation_id}, {inputs.case_id})"
            )
        if self.archive_path.exists():
            raise ArchiveError(f"{self.generation_id} already has an archive record")
        _write_once(self.review_path, _encode(review))
        return self._seal_accepted()

    def record_failure(self, error: str, *, retryable: bool) -> ArchiveRecord:
        """Record a failed attempt without a review.

        `retryable=True` marks a system error (requeued on resume); `False` a model failure
        such as no submitted review (never requeued).
        """
        self._require_prepared()
        if self.review_path.exists() or self.archive_path.exists():
            raise ArchiveError(f"{self.generation_id} already has an outcome")
        record = ArchiveRecord(
            generation_id=self.generation_id,
            inputs_sha256=sha256_bytes(self.inputs_path.read_bytes()),
            status="failed",
            error=error,
            retryable=retryable,
        )
        _write_once(self.archive_path, _encode(record, exclude={"review"}))
        return record

    def recover_on_resume(self, *, mock: bool | None = None) -> ArchiveRecord | None:
        """Return the accepted record, sealing a review stranded before `archive.json`.

        Makes no model call. Returns None when there is no accepted review to recover, in which
        case the caller resumes through `prepare_inputs(..., resume=True)`.
        """
        if not self.run_dir.is_dir():
            return None
        self._acquire()
        if self.archive_path.exists():
            record = self._read_record()
            return self.load_verified(self.run_dir, mock=mock)[1] if record.status == "accepted" else None
        if not self.review_path.exists():
            return None
        review = self._parse(Review, self.review_path)
        inputs = self._read_inputs()
        if review.generation_id != self.generation_id or review.case_id != inputs.case_id:
            raise ArchiveIntegrityError(f"{self.review_path} belongs to another generation or case")
        if mock is not None:
            inputs.check_review_mode(review, self.run_dir, mock=mock)
        return self._seal_accepted()

    # --- Verification --------------------------------------------------------------------------

    @staticmethod
    def load_verified(run_dir: Path, *, mock: bool | None = None) -> tuple[RunInputs, ArchiveRecord]:
        """Load an accepted run, checking digests, identifiers and, if requested, execution mode."""
        run_dir = Path(run_dir)
        for name in (INPUTS, REVIEW, ARCHIVE):
            if not (run_dir / name).is_file():
                raise ArchiveIntegrityError(f"{run_dir / name} is missing")
        record = RunArchive._parse(ArchiveRecord, run_dir / ARCHIVE)
        if record.status != "accepted":
            raise ArchiveIntegrityError(f"{run_dir} is not an accepted review (status {record.status})")
        inputs_bytes = (run_dir / INPUTS).read_bytes()
        review_bytes = (run_dir / REVIEW).read_bytes()
        if sha256_bytes(inputs_bytes) != record.inputs_sha256:
            raise ArchiveIntegrityError(f"{run_dir / INPUTS} does not match its archived digest")
        if sha256_bytes(review_bytes) != record.review_sha256:
            raise ArchiveIntegrityError(f"{run_dir / REVIEW} does not match its archived digest")
        inputs = RunArchive._parse(RunInputs, run_dir / INPUTS, inputs_bytes)
        review = RunArchive._parse(Review, run_dir / REVIEW, review_bytes)
        ids = {run_dir.name, record.generation_id, inputs.generation_id, review.generation_id}
        if len(ids) != 1:
            raise ArchiveIntegrityError(f"{run_dir}: generation ids disagree: {sorted(ids)}")
        if review.case_id != inputs.case_id:
            raise ArchiveIntegrityError(f"{run_dir}: review case {review.case_id!r} != inputs {inputs.case_id!r}")
        if mock is not None:
            inputs.check_review_mode(review, run_dir, mock=mock)
        return inputs, record.model_copy(update={"review": review})

    # --- Internals -----------------------------------------------------------------------------

    @staticmethod
    def _parse(model: type[Any], path: Path, data: bytes | None = None) -> Any:
        try:
            return model.model_validate_json(path.read_bytes() if data is None else data)
        except ValidationError as exc:
            raise ArchiveIntegrityError(f"{path} is not a valid {model.__name__}: {exc}") from exc

    def _read_inputs(self) -> RunInputs:
        if not self.inputs_path.is_file():
            raise ArchiveIntegrityError(f"{self.inputs_path} is missing")
        return self._parse(RunInputs, self.inputs_path)

    def _read_record(self) -> ArchiveRecord:
        return self._parse(ArchiveRecord, self.archive_path)

    def _seal_accepted(self) -> ArchiveRecord:
        record = ArchiveRecord(
            generation_id=self.generation_id,
            inputs_sha256=sha256_bytes(self.inputs_path.read_bytes()),
            review_sha256=sha256_bytes(self.review_path.read_bytes()),
            status="accepted",
        )
        _write_once(self.archive_path, _encode(record, exclude={"review"}))
        return self.load_verified(self.run_dir)[1]


async def run_archived(root: Path, inputs: RunInputs, produce: Callable[[], Awaitable[Review]]) -> Review:
    """The accepted review of `inputs`' generation, calling `produce` only if none is sealed.

    Recovers a review stranded before `archive.json`, resumes an unfinished or retryable run, and
    records any exception from `produce` as a retryable failure before re-raising it.
    """
    with RunArchive(mode_root(root, mock=inputs.mock), inputs.generation_id) as archive:
        if (record := archive.recover_on_resume(mock=inputs.mock)) is not None:
            return record.review
        archive.prepare_inputs(inputs, resume=archive.inputs_path.is_file())
        try:
            review = await produce()
            inputs.check_review_mode(review, archive.run_dir, mock=inputs.mock)
        except Exception as exc:
            archive.record_failure(f"{type(exc).__name__}: {exc}", retryable=True)
            raise
        return archive.accept_review(review).review
