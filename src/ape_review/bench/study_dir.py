"""The on-disk home of one study: what was planned, where it stands, its readings and its report.

    <studies_root>/<study_id>/
      study.json      the resolved StudyConfig and CaseSetConfig, as last planned
      plan.json       the StudyPlan
      status.json     live, then final, StudyStatus
      cells/          <arm>/<model>/<scaffold>/<case>/sample_<n> -> <archive_root>/<generation_id>
      judge/          the study's judge session traces
      readings.jsonl  one {"arm": ..., "reading": ...} per line, appended as each packet is read
      report.md       the report
      report.json
      selection/      `study selection`. Per selection-only mode (`mock`, or `run` for --execute),
                      kept apart: <mode>/traces/<generation_id>.json, each cell's trace;
                      run/sessions/<generation_id>/, a real run's step sessions. Scorecards in
                      <source>/scorecard.{md,json} (source `archive`, `mock` or `run`)

The sealed runs stay in the shared archive, keyed by generation id; `cells/` only points at them,
so two studies that share a generation share its run. Whole files are replaced atomically;
`readings.jsonl` grows a line at a time and is read back keyed by `reading_id`.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import Field

from ape_review.bench.scorer import ReadingResult
from ape_review.bench.study import StudyPlan, StudyPlanCell
from ape_review.schema import StrictModel

DEFAULT_STUDIES_ROOT = Path(".ape/ape_review/studies")

_SAFE_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@#+=-]*")
_UNSAFE_CHAR = re.compile(r"[^A-Za-z0-9._@#+=-]")


def safe_segment(value: str, what: str = "path segment") -> str:
    """`value` if it is one plain directory name (no separator, no leading dot); else ValueError."""
    if not isinstance(value, str) or not _SAFE_SEGMENT.fullmatch(value):
        raise ValueError(f"{what} {value!r} is not a safe directory name")
    return value


def safe_case_id(case_id: str) -> str:
    """A case id as one directory name: `mathlib4#30458@abc` stays as it is, a separator becomes `_`."""
    return safe_segment(_UNSAFE_CHAR.sub("_", case_id).lstrip("._") or "_", "case id")


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _dump(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


class StudyStatus(StrictModel):
    study_id: str
    updated_at: str
    total_sessions: int
    cached_sessions: int
    running_sessions: int = 0
    done_sessions: int = 0
    failed_sessions: int = 0
    outstanding_sessions: int
    #: `generation_id -> error` for this run's failed cells.
    failed_cells: dict[str, str] = Field(default_factory=dict)
    readings_count: int = 0
    report_ready: bool = False
    study_dir: str
    archive_root: str


class StudyDir:
    """`<studies_root>/<study_id>/`, created on first write."""

    def __init__(self, studies_root: Path, study_id: str) -> None:
        self.study_id = safe_segment(study_id, "study_id")
        self.path = Path(studies_root) / self.study_id
        self.study_path = self.path / "study.json"
        self.plan_path = self.path / "plan.json"
        self.status_path = self.path / "status.json"
        self.cells_dir = self.path / "cells"
        self.judge_dir = self.path / "judge"
        self.readings_path = self.path / "readings.jsonl"
        self.report_md_path = self.path / "report.md"
        self.report_json_path = self.path / "report.json"
        self.selection_dir = self.path / "selection"

    def ensure(self) -> StudyDir:
        for directory in (self.path, self.cells_dir, self.judge_dir):
            directory.mkdir(parents=True, exist_ok=True)
        return self

    # --- Whole files, replaced atomically ---------------------------------------------------------

    def write_manifest(self, study: Any, case_set: Any) -> Path:
        """`study.json`: the study and case set configs as resolved (pydantic models)."""
        self.ensure()
        _atomic_write(self.study_path, _dump({"study": study.model_dump(mode="json"),
                                              "case_set": case_set.model_dump(mode="json")}))
        return self.study_path

    def write_plan(self, plan: StudyPlan) -> Path:
        self.ensure()
        _atomic_write(self.plan_path, plan.model_dump_json(indent=2) + "\n")
        return self.plan_path

    def write_status(self, status: StudyStatus) -> Path:
        self.ensure()
        _atomic_write(self.status_path, status.model_dump_json(indent=2) + "\n")
        return self.status_path

    def read_status(self) -> StudyStatus | None:
        return StudyStatus.model_validate_json(self.status_path.read_text("utf-8")) if self.status_path.is_file() else None

    def write_report(self, markdown: str, json_text: str) -> tuple[Path, Path]:
        self.ensure()
        _atomic_write(self.report_md_path, markdown)
        _atomic_write(self.report_json_path, json_text)
        return self.report_md_path, self.report_json_path

    @property
    def report_ready(self) -> bool:
        return self.report_md_path.is_file() and self.report_json_path.is_file()

    def status(self, plan: StudyPlan, archive_root: Path, *, running: int = 0, done: int = 0,
               failed_cells: dict[str, str] | None = None, readings_count: int | None = None) -> StudyStatus:
        """Where the study stands: the plan's cache state plus this run's counters."""
        failed = dict(failed_cells or {})
        return StudyStatus(
            study_id=self.study_id, updated_at=datetime.now(UTC).isoformat(timespec="seconds"),
            total_sessions=plan.total_sessions, cached_sessions=plan.cached_sessions + done,
            running_sessions=running, done_sessions=done, failed_sessions=len(failed),
            outstanding_sessions=plan.outstanding_sessions - done, failed_cells=failed,
            readings_count=len(self.load_readings()) if readings_count is None else readings_count,
            report_ready=self.report_ready, study_dir=str(self.path), archive_root=str(archive_root))

    # --- selection/ ---------------------------------------------------------------------------------

    SELECTION_MODES = ("mock", "run")

    def selection_trace_path(self, mode: str, generation_id: str) -> Path:
        if mode not in self.SELECTION_MODES:
            raise ValueError(f"selection mode {mode!r} is not one of {self.SELECTION_MODES}")
        return (self.selection_dir / mode / "traces"
                / f"{safe_segment(generation_id, 'generation_id')}.json")

    def write_selection_trace(self, mode: str, trace: StrictModel) -> Path:
        path = self.selection_trace_path(mode, trace.generation_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, trace.model_dump_json(indent=2) + "\n")
        return path

    def read_selection_trace(self, mode: str, generation_id: str) -> dict[str, Any] | None:
        """A selection-only run's saved trace, as JSON; None when it has none."""
        path = self.selection_trace_path(mode, generation_id)
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    def selection_sessions_dir(self, generation_id: str) -> Path:
        """Where a real (`run`) selection-only run keeps one cell's step sessions."""
        return self.selection_dir / "run" / "sessions" / safe_segment(generation_id, "generation_id")

    def write_selection_scorecard(self, source: str, markdown: str, json_text: str) -> tuple[Path, Path]:
        out = self.selection_dir / safe_segment(source, "source")
        out.mkdir(parents=True, exist_ok=True)
        _atomic_write(out / "scorecard.md", markdown)
        _atomic_write(out / "scorecard.json", json_text)
        return out / "scorecard.md", out / "scorecard.json"

    # --- cells/ -------------------------------------------------------------------------------------

    def cell_link_path(self, cell: StudyPlanCell) -> Path:
        return (self.cells_dir / safe_segment(cell.arm, "arm") / safe_segment(cell.model, "model")
                / safe_segment(cell.scaffold, "scaffold") / safe_case_id(cell.case_id) / f"sample_{cell.sample_index}")

    def link_cell(self, cell: StudyPlanCell, archive_root: Path) -> Path | None:
        """Point `cells/...` at the cell's run once it has an `archive.json`; None before then.

        The link is relative when the study and archive share a root other than `/`, else absolute.
        """
        target = (Path(archive_root) / safe_segment(cell.generation_id, "generation_id")).resolve()
        if not (target / "archive.json").is_file():
            return None
        link = self.cell_link_path(cell)
        link.parent.mkdir(parents=True, exist_ok=True)
        parent = link.parent.resolve()
        shared = os.path.commonpath([str(parent), str(target)])
        pointer = os.path.relpath(target, parent) if shared != os.path.sep else str(target)
        if link.is_symlink() and os.readlink(link) == pointer:
            return link
        tmp = link.with_name(f".{link.name}.{os.getpid()}.tmp")
        if tmp.is_symlink() or tmp.exists():
            tmp.unlink()
        os.symlink(pointer, tmp)
        os.replace(tmp, link)
        return link

    def sync_links(self, plan: StudyPlan, archive_root: Path) -> int:
        """Link every cached cell; the number linked."""
        return sum(self.link_cell(cell, archive_root) is not None for cell in plan.cells if cell.already_cached)

    # --- readings.jsonl -----------------------------------------------------------------------------

    def load_readings(self, path: Path | None = None) -> dict[str, tuple[str, ReadingResult]]:
        """`{reading_id: (arm, reading)}` from a readings file (default `readings.jsonl`); a repeated
        reading id keeps its first line. A line that is not a reading is refused with its number."""
        path = self.readings_path if path is None else Path(path)
        if not path.is_file():
            return {}
        found: dict[str, tuple[str, ReadingResult]] = {}
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                arm, reading = row["arm"], ReadingResult.model_validate(row["reading"])
                if not isinstance(arm, str):
                    raise TypeError("arm is not a string")
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError(f"{path}:{number}: not a reading line ({type(exc).__name__}: {exc})") from exc
            found.setdefault(reading.reading_id, (arm, reading))
        return found

    def append_reading(self, arm: str, reading: ReadingResult, path: Path | None = None) -> None:
        path = self.readings_path if path is None else Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"arm": arm, "reading": reading.model_dump(mode="json")}) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
