"""Reviewed Lean workspaces: the base snapshot plus the PR's diff, with its changed modules rebuilt.

A reviewed workspace lives at `workspaces/<base sha>+<12 hex>` beside the base snapshot
`workspaces/<base sha>`. The key is APE's `reviewed_workspace_key`, so every workspace the
earlier prebuild left on disk resolves here unchanged. Building one is APE's
`BuildManager.build_reviewed_workspace`; this module supplies its source half -- an overlay of
symlinks into the base with the PR's touched paths materialised as real copies and the diff
applied -- and never writes into the base.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

from ape.toolkits.execute.lean.core.build_manager import (
    lake_targets_for_changed_files,
    reviewed_workspace_key,
)

from ape_review.schema import PRInput, StrictModel


class WorkspaceNotReadyError(RuntimeError):
    """The reviewed workspace a review needs is not built."""


class WorkspaceResolution(StrictModel):
    workspace_key: str
    workspace_root: Path
    base_workspace_root: Path | None
    is_reviewed: bool
    rebuilt_modules: list[str]
    toolchain: str | None = None


def compute_workspace_key(base_sha: str, diff: str) -> str:
    """`<base sha>+<12 hex>`, the same key every earlier reviewed build was stored under."""

    return reviewed_workspace_key(base_sha, diff)


def default_workspaces_root() -> Path:
    """`data/code_execute/repos/mathlib4/workspaces`, as APE's Lean toolkit configures it."""

    from ape.toolkits.execute.lean.config import LeanVerifyToolConfig

    config = LeanVerifyToolConfig()
    return config.get_workspace_dir(config.default_repo_name)


def _changed_paths(pr: PRInput) -> list[str]:
    return [change.path for change in pr.changed_files if change.status != "deleted"]


def _is_ready(root: Path) -> bool:
    return root.is_dir() and any(root.iterdir())


def _state_note(workspaces_root: Path, key: str) -> str:
    """What `snapshots/<key>.state` says about a workspace that is not on disk."""

    state_path = workspaces_root.parent / "snapshots" / f"{key}.state"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "no build state recorded"
    note = f"build state {state.get('status')!r}"
    if state.get("error_message"):
        note += f": {str(state['error_message']).strip()[:500]}"
    return note


def reviewed_workspace_ready(pr: PRInput, *, workspaces_root: Path | None = None) -> bool:
    """Whether `pr`'s reviewed workspace is built on disk; a cheap check for planning."""

    root_dir = workspaces_root or default_workspaces_root()
    return _is_ready(root_dir / compute_workspace_key(pr.base_sha, pr.diff))


def resolve_reviewed_workspace(
    pr: PRInput,
    *,
    workspaces_root: Path | None = None,
    require_reviewed: bool = True,
) -> WorkspaceResolution:
    """Locate the reviewed workspace for `pr` and its base snapshot.

    With `require_reviewed=False` a missing workspace resolves to its planned location with
    `is_reviewed=False` and no rebuilt modules, so a caller can tell "not built" from "built".
    """

    root_dir = workspaces_root or default_workspaces_root()
    key = compute_workspace_key(pr.base_sha, pr.diff)
    root = root_dir / key
    base_root = root_dir / pr.base_sha
    ready = _is_ready(root)
    if require_reviewed and not ready:
        raise WorkspaceNotReadyError(
            f"reviewed workspace {key} for {pr.case_id} is not built at {root} "
            f"({_state_note(root_dir, key)})")
    toolchain_file = root / "lean-toolchain"
    toolchain = toolchain_file.read_text(encoding="utf-8").strip() if toolchain_file.is_file() else None
    modules = [target.lstrip("+") for target in lake_targets_for_changed_files(_changed_paths(pr), root)]
    return WorkspaceResolution(
        workspace_key=key,
        workspace_root=root,
        base_workspace_root=base_root if _is_ready(base_root) else None,
        is_reviewed=ready,
        rebuilt_modules=modules if ready else [],
        toolchain=toolchain,
    )


# --- source overlay ------------------------------------------------------------------------

_DIFF_GIT_RE = re.compile(r"^diff --git a/(\S+) b/(\S+)$")
_DIFF_FILE_RE = re.compile(r"^(?:---|\+\+\+) (?:[ab]/)?(\S+)")


def touched_paths(diff: str, changed_files: Sequence[str] = ()) -> list[str]:
    """Every repository path the diff reads or writes, in first-seen order."""

    paths: dict[str, None] = {}
    for path in changed_files:
        paths.setdefault(path.strip(), None)
    for line in diff.splitlines():
        match = _DIFF_GIT_RE.match(line)
        found = match.groups() if match else ()
        if not match and (file_match := _DIFF_FILE_RE.match(line)):
            found = (file_match.group(1),)
        for path in found:
            paths.setdefault(path, None)
    return [path for path in paths if path and path != "/dev/null"]


def _safe_parts(rel_path: str) -> tuple[str, ...]:
    parts = PurePosixPath(rel_path).parts
    if not parts or PurePosixPath(rel_path).is_absolute() or ".." in parts:
        raise ValueError(f"diff path escapes the workspace: {rel_path!r}")
    return parts


def _expand_symlinked_dir(overlay_dir: Path, base_dir: Path) -> None:
    """Replace a symlink to a base directory with a real directory of symlinks to its children."""

    overlay_dir.unlink()
    overlay_dir.mkdir()
    for child in base_dir.iterdir():
        (overlay_dir / child.name).symlink_to(child)


def _materialize(overlay_root: Path, base_root: Path, rel_path: str) -> None:
    """Make `rel_path` a writable real file in the overlay; every parent a real directory."""

    *dirs, leaf = _safe_parts(rel_path)
    overlay, base = overlay_root, base_root
    for part in dirs:
        overlay, base = overlay / part, base / part
        if overlay.is_symlink():
            _expand_symlinked_dir(overlay, base)
        elif not overlay.exists():
            overlay.mkdir()
    target = overlay / leaf
    if target.is_symlink():
        target.unlink()
        shutil.copyfile(base / leaf, target)
        os.chmod(target, 0o644)


def _apply_diff(root: Path, diff: str) -> None:
    """`patch -p1`, dry run first so a diff that does not apply leaves the overlay untouched."""

    for extra in (["--dry-run"], []):
        done = subprocess.run(["patch", "-p1", "--batch", "--forward", *extra], cwd=root,
                              input=diff, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            raise RuntimeError(f"PR diff does not apply cleanly:\n{done.stdout}{done.stderr}")


def prepare_reviewed_sources(build_root: Path, base_root: Path, *, diff: str,
                             changed_files: Sequence[str]) -> None:
    """Lay the PR's source state over `base_root` at `build_root`; the base is only read."""

    build_root.mkdir()
    for child in base_root.iterdir():
        (build_root / child.name).symlink_to(child)
    for rel_path in touched_paths(diff, changed_files):
        _materialize(build_root, base_root, rel_path)
    if diff.strip():
        _apply_diff(build_root, diff)


def build_reviewed_workspace(
    pr: PRInput,
    *,
    base_sha: str,
    diff: str,
    execute: bool = False,
    workspaces_root: Path | None = None,
    manager=None,
) -> WorkspaceResolution:
    """Build the reviewed workspace for (`base_sha`, `diff`) unless it is already on disk.

    Without `execute` this only reports where the workspace is or would be. With it, the base
    snapshot is restored if needed and APE's `BuildManager` copies its `.lake/build` (reflinked
    where the filesystem can), applies the diff through `prepare_reviewed_sources`, and
    rebuilds the changed modules. Synchronous: a build is a long, unattended operation.
    """

    target = pr.model_copy(update={"base_sha": base_sha, "diff": diff})
    root_dir = workspaces_root or default_workspaces_root()
    existing = resolve_reviewed_workspace(target, workspaces_root=root_dir, require_reviewed=False)
    if existing.is_reviewed or not execute:
        return existing
    asyncio.run(_build(target, root_dir, existing.workspace_key, manager))
    return resolve_reviewed_workspace(target, workspaces_root=root_dir, require_reviewed=True)


async def _build(pr: PRInput, workspaces_root: Path, key: str, manager) -> None:
    from ape.toolkits.execute.lean.core.build_manager import BuildManager
    from ape.toolkits.execute.lean.core.restore_manager import RestoreManager

    manager = manager or BuildManager()
    if not _is_ready(workspaces_root / pr.base_sha):
        await RestoreManager(config=manager.config).get_workspace(pr.base_sha)
    paths = _changed_paths(pr)

    async def prepare(build_root: Path, base_root: Path) -> None:
        await asyncio.to_thread(prepare_reviewed_sources, build_root, base_root,
                                diff=pr.diff, changed_files=paths)

    result = await manager.build_reviewed_workspace(
        key, pr.base_sha, prepare_sources=prepare, changed_files=paths)
    if not result.success:
        raise RuntimeError(f"reviewed workspace {key} failed to build: {result.error_message}")
