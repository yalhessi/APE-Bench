"""Live parity of the server Lean backend against the cold one, on prebuilt reviewed workspaces.

For each workspace (`<base>+<key>` with its changed files as real copies) and one changed file,
the same calls go through `ColdLeanVerifier` and then `ServerLeanVerifier`:

  as_is          the unedited file (the server's first open)
  valid_proof    a theorem's proof with `skip` added (compiles; cut route)
  failing_proof  the same theorem proved by `exact (rfl : (0 : Nat) = 1)` (an introduced error)
  sorry_proof    the same theorem proved by `sorry` (`sorryAx`, never `compiled`)
  whole_valid    a new theorem inserted before it (whole-file route)
  snippet_open   `import <the file's module>`, `#check` of the theorem and a `sorry` theorem
  snippet_warm   the same header, `example : 2 + 2 = 4 := by decide`
  snippet_option the same header, `example : ω = ω := rfl` (Mathlib's `autoImplicit false`)

A call agrees when outcome, compiles, success, introduced errors and warnings (as multisets,
`↦`/`=>` and whitespace normalised) and forbidden axioms are equal. Every server process is
recorded, and after `close_all()` none may be alive. `--concurrent K` then sends every call from
K verifiers at once to the warm server (cells of one study sharing it) and compares each answer
with the sequential one. No spend: Lean runs locally.

    python -m ape_review.verifier_parity <workspace>[:<rel path>] ... --out parity.jsonl [--concurrent 8]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

from ape_review.verifier import ColdLeanVerifier
from ape_review.verifier_server import LeanServerPool, ServerLeanVerifier

SNIPPET_LABELS = ("snippet_open", "snippet_warm", "snippet_option")


def changed_files(workspace: Path) -> list[str]:
    """The workspace's real (non-symlink) Lean files under its libraries: the PR's touched files."""

    found = []
    for directory, subdirs, files in os.walk(workspace, followlinks=False):
        subdirs[:] = [d for d in subdirs if not d.startswith(".") and not (Path(directory) / d).is_symlink()]
        for name in files:
            path = Path(directory) / name
            if name.endswith(".lean") and not path.is_symlink():
                found.append(path.relative_to(workspace).as_posix())
    return sorted(found)


def module_of(rel: str) -> str:
    return rel.removesuffix(".lean").replace("/", ".")


def probe_calls(source: str, rel: str) -> list[tuple[str, str, dict]]:
    """The calls above for one file, around its last theorem with a multi-line tactic proof."""

    from ape.toolkits.code.lean.lean_parser import parse_major_declarations

    decls = parse_major_declarations(source)
    names = [d.fullname for d in decls]
    candidates = [d for d in decls if d.kind in ("theorem", "lemma") and d.fullname and names.count(d.fullname) == 1
                  and d.signature.rstrip().endswith(":=") and re.match(r"\s*by[ \t]*\n", d.proof)]
    if not candidates:
        raise ValueError(f"{rel}: no theorem with a multi-line tactic proof")
    target = candidates[-1]
    signature = target.signature.rstrip()
    first = re.match(r"\s*by[ \t]*\n([ \t]*)", target.proof)
    indent = first.group(1) or "  "
    body = target.proof[first.end():]
    keyword_line = source.count("\n", 0, target.span[0]) + 1
    keyword_text = source.split("\n")[keyword_line - 1]
    module = module_of(rel)
    edit = dict(path=rel, declaration=target.fullname)
    return [
        ("as_is", "edit", dict(path=rel, as_is=True)),
        ("valid_proof", "edit", dict(edit, new_declaration=f"{signature} by\n{indent}skip\n{indent}{body}")),
        ("failing_proof", "edit", dict(edit, new_declaration=f"{signature} by\n{indent}exact (rfl : (0 : Nat) = 1)")),
        ("sorry_proof", "edit", dict(edit, new_declaration=f"{signature} by\n{indent}sorry")),
        ("whole_valid", "edit", dict(path=rel, line_start=keyword_line, line_end=keyword_line,
                                     replacement=f"theorem apeReviewProbe : True := trivial\n\n{keyword_text}")),
        ("snippet_open", "snippet", dict(code=f"import {module}\n\n#check @{target.fullname}\n\n"
                                              "theorem apeReviewSnippet : 1 + 1 = 2 := by\n  sorry\n")),
        ("snippet_warm", "snippet", dict(code=f"import {module}\n\nexample : (2 : Nat) + 2 = 4 := by decide\n")),
        ("snippet_option", "snippet", dict(code=f"import {module}\n\nexample : ω = ω := rfl\n")),
    ]


def _norm(messages: list[str]) -> list[str]:
    return sorted(re.sub(r"\s+", " ", m.replace("↦", "=>")).strip() for m in messages)


def verdict(cold, server) -> dict:
    fields = {
        "outcome": (cold.outcome, server.outcome),
        "compiles": (cold.compiles, server.compiles),
        "success": (cold.success, server.success),
        "introduced_errors": (_norm(cold.introduced_errors), _norm(server.introduced_errors)),
        "introduced_warnings": (_norm(cold.introduced_warnings), _norm(server.introduced_warnings)),
        "forbidden_axioms": (sorted(cold.forbidden_axioms), sorted(server.forbidden_axioms)),
    }
    return {name: pair for name, pair in fields.items() if pair[0] != pair[1]}


def _tree(pids: list[int]) -> set[int]:
    import psutil

    found = set()
    for pid in pids:
        try:
            root = psutil.Process(pid)
            found |= {root.pid, *(child.pid for child in root.children(recursive=True))}
        except psutil.NoSuchProcess:
            pass
    return found


def _pss_gib(pids: set[int]) -> float:
    import psutil

    total = 0
    for pid in pids:
        try:
            total += psutil.Process(pid).memory_full_info().pss
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return round(total / 2**30, 2)


async def check_workspace(workspace: Path, rel: str, pool: LeanServerPool, seen: set[int], *,
                          timeout: float, concurrent: int = 0) -> list[dict]:
    rebuilt = frozenset(module_of(f) for f in changed_files(workspace))
    calls = probe_calls((workspace / rel).read_text(encoding="utf-8"), rel)
    toolchain = (workspace / "lean-toolchain").read_text().strip().split(":")[-1]
    cold = ColdLeanVerifier(workspace, None, rebuilt, timeout=timeout)
    server = ServerLeanVerifier(workspace, None, rebuilt, timeout=timeout, pool=pool)
    answers: dict[str, dict] = {}
    for backend, verifier in (("cold", cold), ("server", server)):
        for label, kind, kwargs in calls:
            started = time.monotonic()
            if kind == "edit":
                result = await verifier.verify_edit(**kwargs)
            else:
                result = await verifier.verify_snippet(**kwargs)
            answers.setdefault(label, {})[backend] = (result, time.monotonic() - started,
                                                      verifier.route_log[-1] if backend == "server" else "cold")
            seen |= _tree(pool.live_pids())
            print(f"  {toolchain} {label:15} {backend:6} {result.outcome:15} {time.monotonic() - started:7.2f}s",
                  flush=True)
    memory = _pss_gib(_tree(pool.live_pids()))
    if concurrent:
        rows_concurrent = await _concurrent(workspace, rebuilt, calls, answers, pool, concurrent, timeout=timeout)
        seen |= _tree(pool.live_pids())
    rows = []
    for label, kind, _ in calls:
        (c, c_wall, _), (s, s_wall, route) = answers[label]["cold"], answers[label]["server"]
        diff = verdict(c, s)
        rows.append({
            "workspace": workspace.name, "toolchain": toolchain, "file": rel, "call": label, "route": route,
            "agree": not diff, "differences": diff, "cold_seconds": round(c_wall, 2),
            "server_seconds": round(s_wall, 2), "outcome": [c.outcome, s.outcome],
            "forbidden_axioms": [c.forbidden_axioms, s.forbidden_axioms],
            "introduced_errors": [c.introduced_errors[:3], s.introduced_errors[:3]],
            "introduced_warnings": [c.introduced_warnings[:3], s.introduced_warnings[:3]],
            "server_pss_gib": memory})
    return rows + (rows_concurrent if concurrent else [])


async def _concurrent(workspace: Path, rebuilt, calls, answers, pool: LeanServerPool, cells: int, *,
                      timeout: float) -> list[dict]:
    """`cells` verifiers at once on the warm server, every call each; each answer against the
    sequential server answer (`_norm`ed messages, outcome, axioms)."""

    verifiers = [ServerLeanVerifier(workspace, None, rebuilt, timeout=timeout, pool=pool) for _ in range(cells)]

    async def one(verifier, label, kind, kwargs):
        started = time.monotonic()
        result = await (verifier.verify_edit(**kwargs) if kind == "edit" else verifier.verify_snippet(**kwargs))
        return label, result, time.monotonic() - started

    started = time.monotonic()
    done = await asyncio.gather(*(one(v, *call) for v in verifiers for call in calls))
    wall = time.monotonic() - started
    rows = []
    for label, result, seconds in done:
        diff = verdict(answers[label]["server"][0], result)
        rows.append({"workspace": workspace.name, "call": label, "concurrent_cells": cells, "agree": not diff,
                     "differences": diff, "server_seconds": round(seconds, 2), "batch_wall_seconds": round(wall, 2),
                     "servers_live": len(pool.live_pids())})
    print(f"  concurrent x{cells}: {sum(r['agree'] for r in rows)}/{len(rows)} agree with the sequential answers, "
          f"wall {wall:.1f}s, {len(pool.live_pids())} live server(s)", flush=True)
    return rows


def _survivors(pids: set[int]) -> list[str]:
    """Recorded server processes still running (pid and command line); zombies count as gone."""

    import psutil

    found = []
    for pid in sorted(pids):
        try:
            process = psutil.Process(pid)
            if process.status() != psutil.STATUS_ZOMBIE:
                found.append(f"{pid} {' '.join(process.cmdline())[:120]}")
        except psutil.NoSuchProcess:
            pass
    return found


async def main_async(targets: list[str], out: Path, *, timeout: float, concurrent: int = 0) -> int:
    pool = LeanServerPool(max_servers=len(targets), idle_seconds=3600)
    seen: set[int] = set()
    rows: list[dict] = []
    try:
        for target in targets:
            workspace_text, _, rel = target.partition(":")
            workspace = Path(workspace_text)
            rel = rel or changed_files(workspace)[0]
            print(f"== {workspace.name} {rel}", flush=True)
            for row in await check_workspace(workspace, rel, pool, seen, timeout=timeout, concurrent=concurrent):
                rows.append(row)
                with out.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    finally:
        pool.close_all()
    alive = _survivors(seen)
    for _ in range(20):  # a SIGKILLed process can take a moment to be reaped
        if not alive:
            break
        time.sleep(0.5)
        alive = _survivors(seen)
    concurrent_rows = [r for r in rows if "concurrent_cells" in r]
    rows = [r for r in rows if "concurrent_cells" not in r]
    summary = {"calls": len(rows), "agree": sum(r["agree"] for r in rows),
               "concurrent_calls": len(concurrent_rows), "concurrent_agree": sum(r["agree"] for r in concurrent_rows),
               "server_processes_seen": len(seen),
               "alive_after_close_all": alive, "pool_stats": pool.stats}
    for route in sorted({r["route"] for r in rows}):
        part = [r for r in rows if r["route"] == route]
        summary[f"median_seconds:{route}"] = {
            "cold": round(statistics.median(r["cold_seconds"] for r in part), 2),
            "server": round(statistics.median(r["server_seconds"] for r in part), 2), "n": len(part)}
    print(json.dumps(summary, indent=2), flush=True)
    with out.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"summary": summary}) + "\n")
    ok = summary["agree"] == len(rows) and summary["concurrent_agree"] == len(concurrent_rows)
    return 0 if ok and not alive else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("targets", nargs="+", help="<reviewed workspace>[:<changed file>]")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=900.0)
    parser.add_argument("--concurrent", type=int, default=0,
                        help="after the sequential pass, this many verifiers at once on the warm server")
    args = parser.parse_args(argv)
    return asyncio.run(main_async(args.targets, args.out, timeout=args.timeout, concurrent=args.concurrent))


if __name__ == "__main__":
    sys.exit(main())
