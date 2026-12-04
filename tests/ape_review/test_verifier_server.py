"""The persistent-server Lean backend: routing, exact completion, pooling, failure handling.

No Lean runs here. `FAKE_SERVER` is a small language server speaking Lean's JSON-RPC over stdio:
it answers `textDocument/waitForDiagnostics` from a thread after a delay (so answers interleave
out of order), publishes diagnostics stamped with the version they describe, and can be told to
publish a stale answer first, sleep, or die. Each line containing `ERROR` is an error, `sorry` a
warning, and `#print axioms X` reports `sorryAx` when the document mentions `sorry`. It logs
every document version it is sent to `FAKE_LEAN_LOG`.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import psutil
import pytest

from ape.scaffolds.ape_agent.config import ApeAgentConfig
from ape.tasks.base import create_task_from_data
from ape_review import runtime
from ape_review.reviewers.solo import SoloSubmission
from ape_review.verifier import ColdLeanVerifier
from ape_review.verifier_server import (
    SNIPPET_DIR,
    LeanServer,
    LeanServerPool,
    LspConnection,
    ServerLeanVerifier,
    classify_edit,
    cut_after_edit,
    file_uri,
    make_verifier,
    with_options,
)

FAKE_SERVER = r'''
import json, os, random, sys, threading, time
out_lock = threading.Lock()
docs = {}
log = open(os.environ["FAKE_LEAN_LOG"], "a", buffering=1) if os.environ.get("FAKE_LEAN_LOG") else None

def send(msg):
    body = json.dumps(msg).encode()
    with out_lock:
        sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        sys.stdout.buffer.flush()

def read():
    length = None
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            os._exit(0)
        line = line.strip()
        if not line:
            break
        key, _, value = line.decode().partition(":")
        if key.lower() == "content-length":
            length = int(value)
    return json.loads(sys.stdin.buffer.read(length))

def diagnostics(text):
    out = []
    if "namespace Foo" in text and "end Foo" not in text:  # an end-of-file linter, as Mathlib's missingEnd
        last = text.count("\n")
        out.append({"range": {"start": {"line": last, "character": 0}, "end": {"line": last, "character": 0}},
                    "severity": 2, "message": "unclosed sections or namespaces; expected: 'end Foo'"})
    is_module = any(line.strip() == "module" for line in text.split("\n")[:5])
    for i, line in enumerate(text.split("\n")):
        rng = {"start": {"line": i, "character": 0}, "end": {"line": i, "character": 1}}
        if "IMPORTS_STALE" in line:
            out.append({"range": rng, "severity": 1, "message": "Imports are out of date and must be rebuilt"})
        if "ERROR" in line:
            out.append({"range": rng, "severity": 1, "message": "error: " + line.strip()})
        if "sorry" in line and not line.startswith("#print"):
            out.append({"range": rng, "severity": 2, "message": "declaration uses 'sorry'"})
        if line.startswith("#print axioms "):
            if is_module:  # Lean v4.27-v4.29 refuse `#print axioms` in `module` files
                out.append({"range": rng, "severity": 1,
                            "message": "cannot use `#print axioms` in a `module`; consider temporarily "
                                       "removing the `module` header or placing the command in a separate file"})
            else:
                name = line.split()[-1]
                axioms = "sorryAx" if "sorry" in text else "propext"
                out.append({"range": rng, "severity": 3, "message": f"'{name}' depends on axioms: [{axioms}]"})
    return out

def answer(msg, uri, version, text, previous):
    params = msg["params"]
    for line in text.split("\n"):
        if "CRASH" in line:
            os._exit(3)
        if "SLEEP" in line:
            time.sleep(float(line.split("SLEEP", 1)[1].split()[0]))
    time.sleep(random.uniform(0, float(os.environ.get("FAKE_LEAN_JITTER", "0"))))
    if os.environ.get("FAKE_LEAN_STALE") and previous is not None:
        # A late answer about the previous version, arriving after this one was requested.
        send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
              "params": {"uri": uri, "version": previous[0], "diagnostics": diagnostics(previous[1])}})
    send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
          "params": {"uri": uri, "version": version, "diagnostics": diagnostics(text)}})
    send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})

history = {}
while True:
    msg = read()
    method, params = msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"capabilities": {}}})
    elif method in ("textDocument/didOpen", "textDocument/didChange"):
        doc = params["textDocument"]
        text = doc["text"] if method.endswith("didOpen") else params["contentChanges"][0]["text"]
        uri = doc["uri"]
        history.setdefault(uri, []).append((doc["version"], text))
        if log:
            log.write(json.dumps({"method": method, "uri": uri, "version": doc["version"], "text": text}) + "\n")
    elif method == "textDocument/didClose":
        if log:
            log.write(json.dumps({"method": method, "uri": params["textDocument"]["uri"]}) + "\n")
    elif method == "textDocument/waitForDiagnostics":
        uri, version = params["uri"], params["version"]
        versions = dict(history[uri])
        earlier = [v for v in versions if v < version]
        previous = (max(earlier), versions[max(earlier)]) if earlier else None
        threading.Thread(target=answer, args=(msg, uri, version, versions[version], previous), daemon=True).start()
    elif "id" in msg:
        send({"jsonrpc": "2.0", "id": msg["id"], "result": None})
'''

FOO = """import Mathlib.A

namespace Foo

theorem bar : True := by
  trivial

theorem baz : 1 = 1 := by
  rfl

theorem uses_bar : True := bar

end Foo
"""


# --- fixtures ---------------------------------------------------------------------------------


class FakeCold:
    """A cold-path `Runner` that answers every compile with no messages and records it."""

    def __init__(self, options=None):
        self.options = {"autoImplicit": False, "weak.linter.mathlibStandardSet": True} if options is None else options
        self.compiles: list[str] = []

    async def __call__(self, command, cwd, timeout):
        if list(command[:2]) == ["lake", "setup-file"]:
            return json.dumps({"name": "Mathlib.Foo", "options": self.options}) + "\n", "", 0
        code = Path(command[-1]).read_text(encoding="utf-8")
        self.compiles.append(code)
        errors = [json.dumps({"severity": "error", "pos": {"line": i + 1}, "data": "cold: " + line.strip()})
                  for i, line in enumerate(code.split("\n")) if "ERROR" in line]
        return "\n".join(errors), "", 1 if errors else 0


@pytest.fixture
def fake(tmp_path, monkeypatch):
    script = tmp_path / "fake_lean_server.py"
    script.write_text(FAKE_SERVER, encoding="utf-8")
    log = tmp_path / "lsp.log"
    monkeypatch.setenv("FAKE_LEAN_LOG", str(log))
    return script, log


def make_workspace(root: Path, files: dict[str, str] | None = None) -> Path:
    for rel, text in (files or {"Mathlib/Foo.lean": FOO}).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


def make_pool(script: Path, **kwargs) -> LeanServerPool:
    def factory(root, *, max_documents):
        return LeanServer(root, max_documents=max_documents,
                          connect=lambda r: LspConnection(r, command=[sys.executable, str(script)]))
    kwargs.setdefault("min_idle_seconds", 0.0)
    return LeanServerPool(server_factory=factory, **kwargs)


def make_server_verifier(workspace: Path, pool: LeanServerPool, cold: FakeCold | None = None, **kwargs):
    cold_runner = cold or FakeCold()
    return ServerLeanVerifier(workspace, None, frozenset({"Mathlib.Foo"}), pool=pool,
                              cold=ColdLeanVerifier(workspace, None, frozenset({"Mathlib.Foo"}), runner=cold_runner),
                              **kwargs)


def sent(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.is_file() else []


def gone(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def run(coro):
    return asyncio.run(coro)


PROOF_ERROR = "theorem baz : 1 = 1 := by\n  ERROR here"
PROOF_SORRY = "theorem baz : 1 = 1 := by\n  sorry"


# --- routing (no server) ------------------------------------------------------------------------


@pytest.mark.parametrize("edited, expected", [
    (FOO.replace("import Mathlib.A", "import Mathlib.B"), "header"),
    (FOO.replace("  rfl", "  simp"), "proof_only"),
    (FOO.replace("namespace Foo\n", "namespace Foo\n\n-- a note\n"), "comment_only"),
    (FOO.replace("theorem baz : 1 = 1", "theorem baz : 2 = 2"), "stmt_unused"),
    (FOO.replace("theorem bar : True", "theorem bar : 1 = 1"), "whole:statement_used_later"),
    (FOO.replace("theorem baz : 1 = 1 := by\n  rfl", "def baz : Nat := 1"), "whole:kind=theorem"),
    (FOO.replace("theorem baz", "@[simp] theorem baz"), "whole:other_command"),  # attributes precede the span
    (FOO.replace("namespace Foo\n", "namespace Foo\n\nvariable (n : Nat)\n"), "whole:other_command"),
    (FOO.replace("end Foo", "theorem extra : True := trivial\n\nend Foo"), "whole:declaration_count"),
])
def test_edits_are_classified_by_what_they_can_change(edited, expected):
    assert classify_edit(FOO, edited) == expected


def test_cut_artifacts_are_dropped_and_appended_lines_numbered_as_in_the_whole_file():
    from ape_review.verifier import Diagnostics, Message
    from ape_review.verifier_server import drop_cut_artifacts, shift_lines_after

    found = Diagnostics(0, (Message("warning", "own", 4), Message("warning", "unclosed", 7),
                            Message("information", "axioms", 9), Message("error", "late", 9)))
    assert [m.text for m in drop_cut_artifacts(found, 6).messages] == ["own", "axioms", "late"]
    assert [m.line for m in shift_lines_after(found, 7, 10).messages] == [4, 7, 19, 19]


def test_the_cut_ends_after_the_edited_declaration_unless_a_checked_one_is_later():
    edited = FOO.replace("  rfl", "  simp")
    cut = cut_after_edit(FOO, edited, ["Foo.baz"])
    assert cut.endswith("  simp\n") and "uses_bar" not in cut
    assert cut_after_edit(FOO, edited, ["Foo.uses_bar"]) is None


def test_snippet_options_go_on_the_header_line_so_line_numbers_hold():
    code = "import Mathlib.A\nimport Mathlib.B\n\nexample : True := trivial\n"
    out = with_options(code, {"autoImplicit": "false", "maxSynthPendingDepth": "3"})
    assert out.split("\n")[1] == "import Mathlib.B set_option autoImplicit false set_option maxSynthPendingDepth 3 "
    assert out.count("\n") == code.count("\n") and out.split("\n")[3] == "example : True := trivial"
    assert with_options("example : True := trivial", {"autoImplicit": "false"}).startswith(
        "set_option autoImplicit false example")
    assert with_options(code, {}) == code


# --- the verifier on a fake server --------------------------------------------------------------


def test_as_is_is_the_baseline_and_edits_route_cut_whole_or_cold(tmp_path, fake):
    script, log = fake
    ws = make_workspace(tmp_path / "ws")
    pool, cold = make_pool(script), FakeCold()
    verifier = make_server_verifier(ws, pool, cold)

    async def scenario():
        as_is = await verifier.verify_edit(path="target/Mathlib/Foo.lean", as_is=True)
        cut = await verifier.verify_edit(path="Mathlib/Foo.lean", declaration="Foo.baz", new_declaration=PROOF_ERROR)
        whole = await verifier.verify_edit(path="Mathlib/Foo.lean", declaration="Foo.bar",
                                           new_declaration="theorem bar : 1 = 1 := by\n  ERROR x")
        header = await verifier.verify_edit(path="Mathlib/Foo.lean", line_start=1, line_end=1,
                                            replacement="import Mathlib.B")
        again = await verifier.verify_edit(path="Mathlib/Foo.lean", as_is=True)
        return as_is, cut, whole, header, again

    try:
        as_is, cut, whole, header, again = run(scenario())
    finally:
        pool.close_all()
    assert (as_is.mode, as_is.outcome, as_is.success, as_is.compiles) == ("as_is_compile_check", "compiled", None, True)
    assert cut.outcome == "compile_errors" and cut.introduced_errors == ["9: error: ERROR here"]
    assert cut.introduced_warnings == []  # the cut's own missing `end Foo` is not the edit's
    assert whole.outcome == "compile_errors" and whole.introduced_errors == ["6: error: ERROR x"]
    assert header.outcome == "compiled" and cold.compiles and "import Mathlib.B" in cold.compiles[-1]
    assert again == as_is.model_copy(update={"wall_seconds": again.wall_seconds})
    assert verifier.route_log == ["as_is", "cut", "whole", "cold:header", "as_is"]
    texts = [m["text"] for m in sent(log) if m["method"] != "textDocument/didClose"]
    assert texts[0] == FOO  # the baseline is the unedited file, opened once
    assert "uses_bar" not in texts[1] and texts[1].rstrip().endswith("#print axioms Foo.baz")
    assert "uses_bar" in texts[2] and texts[2].rstrip().endswith("#print axioms Foo.bar")
    assert len(texts) == 3  # the header edit never reached the server; the as-is calls reuse the baseline


MODULE_FOO = "module\n\n" + FOO  # Lean v4.27+ `module`-system header


def test_sorry_in_a_module_file_is_a_forbidden_axiom_despite_the_module_refusal(tmp_path, fake):
    script, _ = fake
    ws = make_workspace(tmp_path / "ws", {"Mathlib/Foo.lean": MODULE_FOO})
    pool = make_pool(script)
    verifier = make_server_verifier(ws, pool)

    async def scenario():
        bad = await verifier.verify_edit(path="Mathlib/Foo.lean", declaration="Foo.baz",
                                         new_declaration=PROOF_SORRY)
        good = await verifier.verify_edit(path="Mathlib/Foo.lean", declaration="Foo.baz",
                                          new_declaration="theorem baz : 1 = 1 := by\n  simp")
        return bad, good

    try:
        bad, good = run(scenario())
    finally:
        pool.close_all()
    assert bad.outcome == "compile_errors" and bad.success is False
    assert bad.forbidden_axioms == ["sorryAx"]
    assert any("sorryAx" in e for e in bad.introduced_errors)
    assert any("declaration uses 'sorry'" in w for w in bad.introduced_warnings)
    assert any("axiom check failed" in w and "module" in w for w in bad.introduced_warnings)
    assert good.outcome == "compiled" and good.success is True and good.forbidden_axioms == []
    assert any("axiom check failed" in w and "module" in w for w in good.introduced_warnings)


def test_a_preexisting_sorry_elsewhere_in_a_module_file_does_not_reject_a_clean_edit(tmp_path, fake):
    """Baseline already contains `declaration uses 'sorry'` on an earlier theorem; a clean edit to
    a later theorem has the same sorry-warning count as baseline, so no synthesized sorryAx."""

    script, _ = fake
    foo_with_bar_sorry = MODULE_FOO.replace("theorem bar : True := by\n  trivial",
                                             "theorem bar : True := by\n  sorry")
    ws = make_workspace(tmp_path / "ws", {"Mathlib/Foo.lean": foo_with_bar_sorry})
    pool = make_pool(script)
    verifier = make_server_verifier(ws, pool)

    async def scenario():
        return await verifier.verify_edit(path="Mathlib/Foo.lean", declaration="Foo.baz",
                                          new_declaration="theorem baz : 1 = 1 := by\n  simp")

    try:
        result = run(scenario())
    finally:
        pool.close_all()
    assert result.outcome == "compiled" and result.success is True
    assert result.forbidden_axioms == []
    assert "declaration uses 'sorry'" not in " ".join(result.introduced_warnings)


def test_sorry_is_a_forbidden_axiom_and_can_be_turned_off(tmp_path, fake):
    script, _ = fake
    ws = make_workspace(tmp_path / "ws")
    pool = make_pool(script)
    verifier = make_server_verifier(ws, pool)

    async def scenario():
        checked = await verifier.verify_edit(path="Mathlib/Foo.lean", declaration="Foo.baz", new_declaration=PROOF_SORRY)
        unchecked = await verifier.verify_edit(path="Mathlib/Foo.lean", declaration="Foo.baz",
                                               new_declaration=PROOF_SORRY, check_axioms=False)
        return checked, unchecked

    try:
        checked, unchecked = run(scenario())
    finally:
        pool.close_all()
    assert checked.outcome == "compile_errors" and checked.forbidden_axioms == ["sorryAx"]
    assert checked.introduced_warnings == ["9: declaration uses 'sorry'"]
    assert unchecked.outcome == "compiled" and unchecked.forbidden_axioms == []


def test_edits_always_apply_to_the_unedited_file(tmp_path, fake):
    script, log = fake
    ws = make_workspace(tmp_path / "ws")
    pool = make_pool(script)
    verifier = make_server_verifier(ws, pool)

    async def scenario():
        first = await verifier.verify_edit(path="Mathlib/Foo.lean", declaration="Foo.bar",
                                           new_declaration="theorem bar : 1 = 1 := by\n  ERROR first")
        second = await verifier.verify_edit(path="Mathlib/Foo.lean", declaration="Foo.baz",
                                            new_declaration="theorem baz : 1 = 1 := by\n  simp")
        return first, second

    try:
        first, second = run(scenario())
    finally:
        pool.close_all()
    assert first.outcome == "compile_errors" and second.outcome == "compiled"
    assert "ERROR first" not in sent(log)[-1]["text"]


def test_a_late_answer_for_an_earlier_version_is_never_read_as_this_one(tmp_path, fake, monkeypatch):
    script, _ = fake
    monkeypatch.setenv("FAKE_LEAN_STALE", "1")
    ws = make_workspace(tmp_path / "ws")
    pool = make_pool(script)
    verifier = make_server_verifier(ws, pool)

    async def scenario():
        bad = await verifier.verify_edit(path="Mathlib/Foo.lean", declaration="Foo.baz", new_declaration=PROOF_ERROR)
        good = await verifier.verify_edit(path="Mathlib/Foo.lean", declaration="Foo.baz",
                                          new_declaration="theorem baz : 1 = 1 := by\n  simp")
        return bad, good

    try:
        bad, good = run(scenario())
    finally:
        pool.close_all()
    assert bad.outcome == "compile_errors" and good.outcome == "compiled"


def test_documents_keep_the_workspace_path_of_a_symlinked_file(tmp_path, fake):
    script, log = fake
    base = make_workspace(tmp_path / "base")
    ws = tmp_path / "reviewed"
    (ws / "Mathlib").mkdir(parents=True)
    (ws / "Mathlib/Foo.lean").symlink_to(base / "Mathlib/Foo.lean")
    pool = make_pool(script)
    verifier = make_server_verifier(ws, pool)
    try:
        result = run(verifier.verify_edit(path="Mathlib/Foo.lean", as_is=True))
    finally:
        pool.close_all()
    assert result.outcome == "compiled"
    assert {m["uri"] for m in sent(log)} == {file_uri(ws.resolve() / "Mathlib/Foo.lean")}


def test_snippets_share_a_document_per_header_with_the_library_options_and_axiom_checks(tmp_path, fake):
    script, log = fake
    ws = make_workspace(tmp_path / "ws")
    pool = make_pool(script)
    verifier = make_server_verifier(ws, pool)
    code = "import Mathlib.Foo\n\ntheorem t : True := by\n  sorry\n"

    async def scenario():
        first = await verifier.verify_snippet(code=code)
        second = await verifier.verify_snippet(code="import Mathlib.Foo\n\nexample : True := trivial\n")
        return first, second

    try:
        first, second = run(scenario())
    finally:
        pool.close_all()
    assert first.outcome == "compile_errors" and first.forbidden_axioms == ["sorryAx"]
    assert first.introduced_warnings == ["4: declaration uses 'sorry'"]
    assert second.outcome == "compiled"
    opened = [m for m in sent(log) if m["method"] != "textDocument/didClose"]
    assert [m["method"] for m in opened] == ["textDocument/didOpen", "textDocument/didChange"]
    assert len({m["uri"] for m in opened}) == 1 and f"/{SNIPPET_DIR}/" in opened[0]["uri"]
    assert opened[0]["text"].startswith("import Mathlib.Foo set_option autoImplicit false \n")
    assert "linter" not in opened[0]["text"] and opened[0]["text"].rstrip().endswith("#print axioms t")
    assert not (ws / SNIPPET_DIR).exists()  # nothing is written into the workspace


def test_a_snippet_reaching_unrebuilt_modules_says_so(tmp_path, fake):
    script, _ = fake
    files = {"Mathlib/Foo.lean": FOO, "Mathlib/Bar.lean": "import Mathlib.Foo\n", "Mathlib/A.lean": "\n"}
    ws = make_workspace(tmp_path / "ws", files)
    pool = make_pool(script)
    verifier = make_server_verifier(ws, pool)
    try:
        result = run(verifier.verify_snippet(code="import Mathlib.Bar\n\nexample : True := trivial\n"))
    finally:
        pool.close_all()
    assert result.outcome == "compiled" and "Mathlib.Bar" in result.environment_note


def test_unloadable_imports_send_that_document_cold_for_good(tmp_path, fake):
    script, log = fake
    ws = make_workspace(tmp_path / "ws")
    pool, cold = make_pool(script), FakeCold()
    verifier = make_server_verifier(ws, pool, cold)
    code = "import Mathlib.Foo -- IMPORTS_STALE\n\nexample : True := trivial\n"

    async def scenario():
        return await verifier.verify_snippet(code=code), await verifier.verify_snippet(code=code)

    try:
        first, second = run(scenario())
    finally:
        pool.close_all()
    assert first.outcome == second.outcome == "compiled" and len(cold.compiles) == 2
    assert verifier.route_log == ["cold:ImportsUnusable", "cold:ImportsUnusable"]
    assert len([m for m in sent(log) if m["method"] == "textDocument/didOpen"]) == 1


def test_concurrent_cells_on_one_workspace_never_see_each_others_versions(tmp_path, fake, monkeypatch):
    script, log = fake
    monkeypatch.setenv("FAKE_LEAN_JITTER", "0.05")
    ws = make_workspace(tmp_path / "ws")
    pool = make_pool(script)
    cells = [make_server_verifier(ws, pool) for _ in range(8)]

    async def scenario():
        edits = [cell.verify_edit(path="Mathlib/Foo.lean", declaration="Foo.baz",
                                  new_declaration=f"theorem baz : 1 = 1 := by\n  ERROR cell{k}")
                 for k, cell in enumerate(cells)]
        snippets = [cell.verify_snippet(code=f"import Mathlib.Foo\n\nexample : True := ERROR snip{k}\n")
                    for k, cell in enumerate(cells)]
        return await asyncio.gather(*edits, *snippets)

    try:
        results = run(scenario())
        assert len(pool.live_pids()) == 1  # one warm server for every cell
    finally:
        pool.close_all()
    for k, result in enumerate(results[:8]):
        assert result.introduced_errors == [f"9: error: ERROR cell{k}"], k
    for k, result in enumerate(results[8:]):
        assert result.introduced_errors == [f"3: error: example : True := ERROR snip{k}"], k
    assert sum(m["method"] == "textDocument/didOpen" for m in sent(log)) == 2  # the file and one header


def test_the_event_loop_keeps_running_while_lean_works(tmp_path, fake):
    script, _ = fake
    ws = make_workspace(tmp_path / "ws")
    pool = make_pool(script)
    verifier = make_server_verifier(ws, pool)
    ticks = []

    async def ticker(stop):
        while not stop.is_set():
            ticks.append(time.monotonic())
            await asyncio.sleep(0.01)

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(ticker(stop))
        result = await verifier.verify_snippet(code="-- SLEEP 0.6\nexample : True := trivial\n")
        stop.set()
        await task
        return result

    try:
        result = run(scenario())
    finally:
        pool.close_all()
    assert result.outcome == "compiled" and len(ticks) >= 20


def test_a_crashed_server_is_torn_down_and_the_call_answered_cold(tmp_path, fake):
    script, _ = fake
    ws = make_workspace(tmp_path / "ws")
    pool, cold = make_pool(script), FakeCold()
    verifier = make_server_verifier(ws, pool, cold)

    async def scenario():
        await verifier.verify_edit(path="Mathlib/Foo.lean", as_is=True)
        pid = pool.live_pids()[0]
        crashed = await verifier.verify_edit(path="Mathlib/Foo.lean", declaration="Foo.baz",
                                             new_declaration="theorem baz : 1 = 1 := by\n  rfl -- CRASH")
        after = await verifier.verify_edit(path="Mathlib/Foo.lean", declaration="Foo.baz",
                                           new_declaration=PROOF_ERROR)
        return pid, crashed, after

    try:
        pid, crashed, after = run(scenario())
        restarted = pool.live_pids()
    finally:
        pool.close_all()
    assert crashed.outcome == "compiled" and "CRASH" in cold.compiles[-1]
    assert verifier.route_log[1] == "cold:LeanServerDied" and gone(pid)
    assert after.outcome == "compile_errors" and verifier.route_log[2] == "cut" and restarted and restarted[0] != pid


def test_a_check_past_the_timeout_is_a_timeout_and_its_server_is_killed(tmp_path, fake):
    script, _ = fake
    ws = make_workspace(tmp_path / "ws")
    pool = make_pool(script)
    verifier = make_server_verifier(ws, pool, timeout=1.0)

    async def scenario():
        await verifier.verify_edit(path="Mathlib/Foo.lean", as_is=True)
        pid = pool.live_pids()[0]
        slow = await verifier.verify_edit(path="Mathlib/Foo.lean", declaration="Foo.baz",
                                          new_declaration="theorem baz : 1 = 1 := by\n  rfl -- SLEEP 30")
        return pid, slow

    try:
        pid, slow = run(scenario())
        assert pool.live_pids() == []
    finally:
        pool.close_all()
    assert (slow.outcome, slow.compiles, slow.success, slow.error) == ("timeout", None, False, "Lean timed out")
    assert slow.environment_note is None  # the baseline was fine; only the edit timed out
    assert gone(pid)


def test_the_pool_is_bounded_lru_and_close_all_leaves_no_process(tmp_path, fake):
    script, _ = fake
    workspaces = [make_workspace(tmp_path / f"ws{k}") for k in range(3)]
    pool = make_pool(script, max_servers=2)
    pids = []

    async def scenario():
        for ws in workspaces:
            await make_server_verifier(ws, pool).verify_edit(path="Mathlib/Foo.lean", as_is=True)
            pids.append(set(pool.live_pids()))

    try:
        run(scenario())
        first = next(iter(pids[0]))
        assert len(pool.live_pids()) == 2 and gone(first) and pool.stats["evicted_lru"] == 1
        live = pool.live_pids()
    finally:
        pool.close_all()
    assert pool.live_pids() == [] and all(gone(pid) for pid in live)


def test_a_full_pool_of_recently_used_servers_sends_new_work_cold(tmp_path, fake):
    script, _ = fake
    one, two = make_workspace(tmp_path / "one"), make_workspace(tmp_path / "two")
    pool, cold = make_pool(script, max_servers=1, min_idle_seconds=3600), FakeCold()

    async def scenario():
        await make_server_verifier(one, pool).verify_edit(path="Mathlib/Foo.lean", as_is=True)
        verifier = make_server_verifier(two, pool, cold)
        result = await verifier.verify_edit(path="Mathlib/Foo.lean", as_is=True)
        return verifier, result

    try:
        verifier, result = run(scenario())
        assert len(pool.live_pids()) == 1
    finally:
        pool.close_all()
    assert result.outcome == "compiled" and verifier.route_log == ["cold:NoServer"] and cold.compiles
    assert pool.stats["cold_pool_full"] == 1


def test_idle_servers_are_reaped(tmp_path, fake):
    script, _ = fake
    ws = make_workspace(tmp_path / "ws")
    pool = make_pool(script, idle_seconds=0.2)
    try:
        run(make_server_verifier(ws, pool).verify_edit(path="Mathlib/Foo.lean", as_is=True))
        [pid] = pool.live_pids()
        deadline = time.monotonic() + 10
        while (pool.live_pids() or not gone(pid)) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert pool.live_pids() == [] and gone(pid) and pool.stats["evicted_idle"] == 1
    finally:
        pool.close_all()


def test_documents_per_server_are_capped(tmp_path, fake):
    script, log = fake
    ws = make_workspace(tmp_path / "ws")
    pool = make_pool(script, max_documents=2)
    verifier = make_server_verifier(ws, pool)

    async def scenario():
        for module in ("A", "B", "C"):
            await verifier.verify_snippet(code=f"import Mathlib.{module}\n\nexample : True := trivial\n")

    try:
        run(scenario())
        [server] = [e.server for e in pool._entries.values()]
        assert len(server.open_documents()) == 2
    finally:
        pool.close_all()
    assert sum(m["method"] == "textDocument/didClose" for m in sent(log)) == 1


def test_a_cancelled_call_returns_its_server_to_the_pool(tmp_path, fake):
    script, _ = fake
    ws = make_workspace(tmp_path / "ws")
    pool = make_pool(script)
    verifier = make_server_verifier(ws, pool)

    async def scenario():
        task = asyncio.create_task(verifier.verify_snippet(code="-- SLEEP 0.5\nexample : True := trivial\n"))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The same document again: waits for the abandoned check instead of corrupting it.
        return await verifier.verify_snippet(code="example : True := ERROR now\n")

    try:
        result = run(scenario())
        assert all(entry.in_use == 0 for entry in pool._entries.values())
    finally:
        pool.close_all()
    assert result.introduced_errors == ["1: error: set_option autoImplicit false example : True := ERROR now"]


# --- wiring -------------------------------------------------------------------------------------


def test_make_verifier_names_the_backend(tmp_path):
    assert isinstance(make_verifier("cold", tmp_path, None, ["M"]), ColdLeanVerifier)
    server = make_verifier("server", tmp_path, None, ["M"], pool=LeanServerPool(max_servers=1))
    assert isinstance(server, ServerLeanVerifier) and server.rebuilt_modules == frozenset({"M"})
    with pytest.raises(ValueError, match="unknown verifier backend"):
        make_verifier("warm", tmp_path, None, [])


def _payload(workspace: Path, **extra) -> dict:
    return {"task_type": runtime.REVIEW_WORKSPACE_TASK_TYPE, "task_id": "t1", "prompt": "Review it.",
            "workspace_root": str(workspace), "output_schema_json": json.dumps(SoloSubmission.model_json_schema()),
            "review_tools": ["lean_verify_edit"], **extra}


def test_the_backend_reaches_the_review_tools_and_stays_out_of_the_task_identity(tmp_path):
    cold = create_task_from_data(_payload(tmp_path), ApeAgentConfig())
    server = create_task_from_data(_payload(tmp_path, metadata={"verifier_backend": "server"}), ApeAgentConfig())
    assert cold.data.global_index == server.data.global_index
    assert isinstance(cold.tool_session().verifier, ColdLeanVerifier)
    assert isinstance(server.tool_session().verifier, ServerLeanVerifier)


def test_local_runtime_hands_its_backend_to_workspace_steps(tmp_path, monkeypatch):
    from types import SimpleNamespace

    seen = []

    async def fake_run_subtasks(specs, *, config, **kwargs):
        [spec] = specs
        seen.append(spec.task_data)
        result = SimpleNamespace(output={"findings": [], "message": "ws"}, token_usage=None, verified_edits=[])
        return {spec.spec_id: SimpleNamespace(succeeded=True, result=result, error=None,
                                              outcome=SimpleNamespace(billed_cost=0.0, wall_seconds=1.0))}, None

    monkeypatch.setattr(runtime.subtasks, "run_subtasks", fake_run_subtasks)
    ctx = runtime.LocalRuntime(cache_dir=tmp_path, generation_id="g", workspace_root=tmp_path,
                               role_configs={"default": ApeAgentConfig()}, verifier_backend="server")
    run(ctx.agent("review", prompt="look", output_type=SoloSubmission, use_workspace=True))
    assert seen[0]["metadata"] == {"verifier_backend": "server"}


def test_close_default_pool_is_a_no_op_without_servers():
    from ape_review import verifier_server

    verifier_server.close_default_pool()
    assert os.environ.get("APE_REVIEW_MAX_LEAN_SERVERS") is None or verifier_server.default_pool().max_servers >= 1


def test_a_run_takes_its_backend_from_the_default_scaffolds_runtime():
    from types import SimpleNamespace

    scaffold = {"name": "s", "scaffold_type": "ape_agent", "runtime": {"verifier_backend": "server"}}
    assert runtime.verifier_backend(SimpleNamespace(scaffolds={"default": scaffold})) == "server"
    assert runtime.verifier_backend(SimpleNamespace(scaffolds={"default": {**scaffold, "runtime": {}}})) == "cold"
