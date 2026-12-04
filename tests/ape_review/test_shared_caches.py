"""What concurrent review sessions in one process share, and that sharing never blocks the loop.

The declaration index answers exactly as a full scan would and is built once per workspace;
every search runs off the event loop; verifiers on one workspace share its Lean environment,
options and baselines; arms on one case, model, scaffold and sample share one select step.
Lean is never run here: fake processes stand in.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ape_review import runtime, tools
from ape_review.config import run_inputs
from ape_review.knowledge import ConventionCatalogue, ConventionEntry, HistoryExcerpt, HistoryStore
from ape_review.protocols import SearchHit
from ape_review.reviewers.conventions import ConventionReviewer, ConventionsConfig
from ape_review.runtime import LocalRuntime
from ape_review.schema import FileChange, PRInput, TextProvenance
from ape_review.tools import ToolSession, scan_declarations, search_declarations

SOURCES = {
    "Mathlib/Foo.lean": """namespace Foo

/-- The doc of bar. -/
@[simp] theorem bar : True := trivial

theorem bar_le (x : Nat) : x ≤ x := le_refl x

def Baz.bar.qux : Nat := 1

instance : Inhabited Nat := ⟨0⟩

end Foo
""",
    "Mathlib/Other.lean": "namespace Other\n\ntheorem bar : True := trivial\n\nlemma le : True := trivial\n\nend Other\n",
    "Mathlib/Unicode.lean": "namespace Foo\n\ntheorem tensorμ : True := trivial\n\nlemma α₁_le : True := trivial\n\n"
                            "theorem Measure.μ' : True := trivial\n\nend Foo\n",
    "Mathlib/Nested/Deep.lean": "theorem _root_.Foo.bar_le' : True := trivial\n\ndef theorem.le : Nat := 0\n"
                                "abbrev le! : Nat := 0\n"
                                "def weird.theorem hidden_le : Nat := 0\n\ntheorem\n  multi_line : True := trivial\n",
    "Mathlib/Prose.lean": "-- a theorem about bar, in a comment\n",
    ".hidden/Skip.lean": "theorem bar : True := trivial\n",
}

QUERIES = ["bar", "Foo.bar", "bar_le", "le", "Other.le", "le!", "qux", "Baz.bar.qux", "bar.qux", "tensorμ",
           "α₁_le", "Measure.μ'", "μ'", "Foo.bar_le'", "_root_.Foo.bar", "`Foo.bar`", "instInhabitedNat",
           "nothing", "Foo.", "theorem.le", "a:b", "f(x)",
           "hidden_le", "weird.theorem", "multi_line"]


def write_tree(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


@pytest.fixture
def workspace(tmp_path) -> Path:
    return write_tree(tmp_path / "head", SOURCES)


@pytest.mark.parametrize("changed", [(), ("target/Mathlib/Other.lean",), ("Mathlib/Unicode.lean", "Mathlib/Gone.lean"),
                                     ("Mathlib/Nested/Deep.lean", "Mathlib/Foo.lean", "README.md")])
@pytest.mark.parametrize("limit", [1, 2, 8])
def test_the_index_answers_every_query_exactly_as_a_full_scan(workspace, changed, limit):
    for query in QUERIES:
        indexed = search_declarations(workspace, query, changed_files=changed, limit=limit)
        scanned = scan_declarations(workspace, query, changed_files=changed, limit=limit)
        assert [h.model_dump() for h in indexed] == [h.model_dump() for h in scanned], query


def test_a_changed_file_outside_the_walk_is_still_searched_first(workspace):
    hits = search_declarations(workspace, "bar", changed_files=[".hidden/Skip.lean"])
    assert hits[0].metadata == {"path": ".hidden/Skip.lean", "line": 1, "full_name": "bar", "kind": "theorem",
                                "in_pr": True}
    assert [h.model_dump() for h in hits] == [
        h.model_dump() for h in scan_declarations(workspace, "bar", changed_files=[".hidden/Skip.lean"])]


def test_prose_is_still_refused(workspace):
    with pytest.raises(ValueError):
        search_declarations(workspace, "the lemma about bar")


def test_concurrent_sessions_build_a_workspace_index_once(workspace, monkeypatch):
    built, real = [], tools.DeclarationIndex.__init__

    def counting(self, root):
        built.append(root)
        time.sleep(0.2)  # long enough for every other session to arrive mid-build
        real(self, root)

    monkeypatch.setattr(tools.DeclarationIndex, "__init__", counting)
    threads = [threading.Thread(target=search_declarations, args=(workspace, "bar")) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(built) == 1
    assert tools.declaration_index(workspace) is tools.declaration_index(Path(str(workspace) + "/."))


def test_the_index_cache_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "INDEXED_WORKSPACES", 2)
    roots = [write_tree(tmp_path / f"w{n}", {"A.lean": "theorem a : True := trivial\n"}) for n in range(3)]
    for root in roots:
        tools.declaration_index(root)
    assert str(roots[0].resolve()) not in tools._INDEXES
    assert all(str(root.resolve()) in tools._INDEXES for root in roots[1:])


async def _max_loop_lag(work, period: float = 0.005) -> tuple[object, float]:
    """Run `work` while a heartbeat measures the event loop's worst delay."""

    lag, done = 0.0, asyncio.Event()

    async def heartbeat():
        nonlocal lag
        while not done.is_set():
            started = time.monotonic()
            await asyncio.sleep(period)
            lag = max(lag, time.monotonic() - started - period)

    beat = asyncio.create_task(heartbeat())
    try:
        result = await work
    finally:
        done.set()
        await beat
    return result, lag


def test_declaration_search_keeps_the_event_loop_responsive(workspace, monkeypatch):
    real = tools.DeclarationIndex.__init__

    def slow(self, root):
        time.sleep(0.5)  # a cold index over a network filesystem
        real(self, root)

    monkeypatch.setattr(tools.DeclarationIndex, "__init__", slow)
    session = ToolSession(verifier=type("V", (), {"workspace_root": workspace})())

    async def searches():
        return await asyncio.gather(*(session.declaration_search("bar") for _ in range(4)))

    results, lag = asyncio.run(_max_loop_lag(searches()))
    assert all(r["success"] and r["result_ids"] == ["Mathlib/Foo.lean:4", "Mathlib/Other.lean:3"] for r in results)
    assert lag < 0.1


def test_a_refused_declaration_query_is_still_traced(workspace):
    session = ToolSession(verifier=type("V", (), {"workspace_root": workspace})())
    result = asyncio.run(session.declaration_search("two words"))
    assert result["success"] is False and "ValueError" in result["error"]
    assert session.trace[0]["tool"] == "declaration_search"


def test_a_synchronous_corpus_is_read_off_the_event_loop():
    def slow_corpus(query, *, cutoff_at, exclude_pr, limit):
        time.sleep(0.4)
        return [SearchHit(source="history", ref_id="c1", snippet="x", timestamp="2025-01-01T00:00:00Z",
                          metadata={"pr_number": 1})]

    session = ToolSession(cutoff_at=datetime(2026, 1, 1, tzinfo=timezone.utc), history_search_fn=slow_corpus)
    result, lag = asyncio.run(_max_loop_lag(session.history_search("simp")))
    assert result["result_ids"] == ["c1"] and lag < 0.1


def test_a_history_file_is_parsed_once_per_version(tmp_path):
    path = tmp_path / "history.jsonl"
    item = HistoryExcerpt(ref_id="r1", pr_number=1, source="inline_comment", author="a",
                          created_at="2025-01-01T00:00:00Z", text="use simp")
    path.write_text(item.model_dump_json() + "\n", encoding="utf-8")
    first = HistoryStore.from_jsonl(path)
    assert HistoryStore.from_jsonl(path) is first
    changed = tmp_path / "new.jsonl"
    changed.write_text(item.model_copy(update={"ref_id": "r2"}).model_dump_json() + "\n", encoding="utf-8")
    changed.replace(path)
    assert [e.ref_id for e in HistoryStore.from_jsonl(path).excerpts] == ["r2"]


# --- the shared cold-Lean cache ----------------------------------------------------------------

FOO = "namespace Foo\n\ntheorem qux : True := by\n  trivial\n\nend Foo\n"
EDIT = {"path": "Mathlib/Foo.lean", "declaration": "Foo.qux", "new_declaration": "theorem qux : True := by simp"}
LAKE_ENV = "LEAN=/toolchain/bin/lean\nLEAN_PATH=/ws/.lake/build/lib/lean\nLEAN_SRC_PATH=/ws\nnot an assignment\n"


class FakeProcess:
    """Stands in for `run_lean`: answers `lake env`, `lake setup-file` and compiles, recording each."""

    def __init__(self, lake_env: tuple[str, int] = (LAKE_ENV, 0), delay: float = 0.0):
        self.lake_env, self.delay, self.calls = lake_env, delay, []

    async def __call__(self, command, cwd, timeout, env=None):
        command = list(command)
        await asyncio.sleep(self.delay)
        if command[:2] == ["lake", "env"] and len(command) == 2:
            self.calls.append(("lake env", cwd))
            return self.lake_env[0], "warning: noise on stderr\n", self.lake_env[1]
        if command[:2] == ["lake", "setup-file"]:
            self.calls.append(("setup", command[2]))
            return json.dumps({"name": "Mathlib.Foo", "options": {"autoImplicit": False}}) + "\n", "", 0
        code = Path(command[-1]).read_text(encoding="utf-8")
        self.calls.append(("baseline" if code == FOO else "lean", command[:-1], env))
        return "", "", 0

    def kinds(self) -> list[str]:
        return [call[0] for call in self.calls]


@pytest.fixture
def lean_tree(tmp_path) -> Path:
    return write_tree(tmp_path / "lean_head", {"Mathlib/Foo.lean": FOO, "Mathlib.lean": "import Mathlib.Foo\n"})


def test_verifiers_on_one_workspace_share_its_environment_options_and_baselines(lean_tree, monkeypatch):
    from ape_review import verifier as verifier_module

    process = FakeProcess()
    monkeypatch.setattr(verifier_module, "run_lean", process)
    first = verifier_module.ColdLeanVerifier(lean_tree, None, frozenset({"Mathlib.Foo"}))
    assert asyncio.run(first.verify_edit(**EDIT)).outcome == "compiled"
    assert sorted(process.kinds()) == ["baseline", "lake env", "lean", "setup"]
    compile_call = next(call for call in process.calls if call[0] == "lean")
    assert compile_call[1][:4] == ["/toolchain/bin/lean", "-D", "autoImplicit=false", "--json"]
    assert compile_call[2]["LEAN_PATH"] == "/ws/.lake/build/lib/lean" and "not an assignment" not in compile_call[2]

    process.calls.clear()
    second = verifier_module.ColdLeanVerifier(Path(str(lean_tree) + "/."), None, frozenset({"Mathlib.Foo"}))
    assert asyncio.run(second.verify_edit(**EDIT)).outcome == "compiled"  # a new step, a new event loop
    assert process.kinds() == ["lean"]


def test_concurrent_verifiers_resolve_and_compile_the_shared_parts_once(lean_tree, monkeypatch):
    from ape_review import verifier as verifier_module

    process = FakeProcess(delay=0.05)
    monkeypatch.setattr(verifier_module, "run_lean", process)
    verifiers = [verifier_module.ColdLeanVerifier(lean_tree, None, frozenset({"Mathlib.Foo"})) for _ in range(5)]

    async def all_at_once():
        return await asyncio.gather(*(v.verify_edit(**EDIT) for v in verifiers))

    assert {r.outcome for r in asyncio.run(all_at_once())} == {"compiled"}
    assert sorted(process.kinds()) == ["baseline", "lake env"] + ["lean"] * 5 + ["setup"]


def test_a_different_rebuilt_set_does_not_share_options_or_baselines(lean_tree, monkeypatch):
    from ape_review import verifier as verifier_module

    process = FakeProcess()
    monkeypatch.setattr(verifier_module, "run_lean", process)
    asyncio.run(verifier_module.ColdLeanVerifier(lean_tree, None, frozenset({"Mathlib.Foo"})).verify_edit(**EDIT))
    process.calls.clear()
    asyncio.run(verifier_module.ColdLeanVerifier(lean_tree, None, frozenset({"Mathlib"})).verify_edit(**EDIT))
    assert sorted(process.kinds()) == ["baseline", "lean", "setup"]  # the environment is still shared


def test_an_unresolvable_environment_falls_back_to_lake_env_lean(lean_tree, monkeypatch):
    from ape_review import verifier as verifier_module

    process = FakeProcess(lake_env=("", 1))
    monkeypatch.setattr(verifier_module, "run_lean", process)
    v = verifier_module.ColdLeanVerifier(lean_tree, None, frozenset({"Mathlib.Foo"}))
    assert asyncio.run(v.verify_edit(**EDIT)).outcome == "compiled"
    compile_call = next(call for call in process.calls if call[0] == "lean")
    assert compile_call[1][:3] == ["lake", "env", "lean"] and compile_call[2] is None
    asyncio.run(v.verify_edit(**EDIT))
    assert process.kinds().count("lake env") == 1


def test_custom_runners_never_share_or_skip_lake(lean_tree, monkeypatch):
    from ape_review import verifier as verifier_module

    monkeypatch.setattr(verifier_module, "run_lean", lambda *a, **k: pytest.fail("the default runner was used"))
    runners = [FakeProcess(), FakeProcess()]
    for runner in runners:
        v = verifier_module.ColdLeanVerifier(lean_tree, None, frozenset({"Mathlib.Foo"}), runner=runner)
        assert asyncio.run(v.verify_edit(**EDIT)).outcome == "compiled"
        assert sorted(runner.kinds()) == ["baseline", "lean", "setup"]
        assert all(call[1][:3] == ["lake", "env", "lean"] for call in runner.calls if call[0] != "setup")


def test_a_timed_out_setup_is_retried_not_cached(lean_tree, monkeypatch):
    from ape_review import verifier as verifier_module

    process, timeouts = FakeProcess(), [True]
    real = process.__call__

    async def flaky(command, cwd, timeout, env=None):
        if list(command[:2]) == ["lake", "setup-file"] and timeouts:
            timeouts.pop()
            process.calls.append(("setup", "timed out"))
            return "", "", verifier_module.TIMEOUT_EXIT_CODE
        return await real(command, cwd, timeout, env)

    monkeypatch.setattr(verifier_module, "run_lean", flaky)
    v = verifier_module.ColdLeanVerifier(lean_tree, None, frozenset({"Mathlib.Foo"}))
    asyncio.run(v.verify_edit(**EDIT))
    asyncio.run(v.verify_edit(**EDIT))
    asyncio.run(v.verify_edit(**EDIT))
    assert process.kinds().count("setup") == 2


def test_the_edit_is_prepared_once_for_the_verifier_and_the_record(lean_tree, monkeypatch):
    from ape_review import verifier as verifier_module

    monkeypatch.setattr(verifier_module, "run_lean", FakeProcess())
    parses, real = [], verifier_module.splice_declaration
    monkeypatch.setattr(verifier_module, "splice_declaration", lambda *a: parses.append(a) or real(*a))
    session = ToolSession(verifier=verifier_module.ColdLeanVerifier(lean_tree, None, frozenset({"Mathlib.Foo"})))
    result = asyncio.run(session.lean_verify_edit(**EDIT))
    assert result["outcome"] == "compiled" and len(parses) == 1
    assert "+theorem qux : True := by simp" in session.verified_edits[0].patch


# --- one select step for the delivery modes that share it --------------------------------------------

REPO_CONFIGS = Path(__file__).resolve().parents[2] / "configs"
PR_CUTOFF = "2026-02-01T00:00:00+00:00"
SELECTION = {"selected": [{"id": f"C000{i}", "why": f"site {i}"} for i in (3, 1, 2)]}


def make_pr(title: str = "feat: add Foo.bar_le") -> PRInput:
    return PRInput(case_id="mathlib4#42814@abc123", pr_number=42814, base_sha="base", reviewed_head_sha="head",
                   patch_sha256="p" * 64, title=TextProvenance(text=title), description=TextProvenance(status="withheld"),
                   diff="+theorem Foo.bar_le (x : ℕ) : bar x ≤ x := by simp",
                   changed_files=[FileChange(path="Mathlib/Foo.lean", status="modified", additions=1)])


def write_catalogue(path: Path, n: int = 3, digest: str = "d") -> Path:
    entries = [ConventionEntry(id=f"C{i:04d}", rule=f"Rule {i}.", source_refs=[f"mathlib4#{1000 + i}:r{i}"],
                               latest_timestamp="2025-12-01T00:00:00Z") for i in range(1, n + 1)]
    path.write_text(ConventionCatalogue(cutoff_at="2026-01-01T00:00:00Z", entries=entries,
                                        source_digest=digest).model_dump_json())
    return path


class Script:
    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    def __call__(self, step, prompt, output_type):
        self.calls.append(step)
        return self.answers[step.split("#")[0]]


def scope(**overrides):
    return {"mode": "mock", "case_id": "c", "patch_sha256": "p", "pr_text_sha256": "t", "cutoff_at": PR_CUTOFF,
            "models": {"default": {"name": "m1"}}, "scaffolds": {"default": {"name": "s1"}}, "sample_index": 0,
            **overrides}


def conventions_review(tmp_path, script, mode, generation, step_scope, catalogue, pr=None):
    ctx = LocalRuntime(cache_dir=tmp_path / "cache", generation_id=generation, mock_responder=script,
                       cutoff_at=datetime.fromisoformat(PR_CUTOFF), step_scope=step_scope)
    reviewer = ConventionReviewer(ConventionsConfig(catalogue_path=catalogue, delivery_mode=mode))
    return ctx, reviewer.review(pr or make_pr(), ctx)


def test_raw_and_ranked_conventions_share_one_select_step_even_when_concurrent(tmp_path):
    script = Script(select=SELECTION, filter={"verdicts": []}, review={"findings": []})
    catalogue = write_catalogue(tmp_path / "catalogue.json")
    (raw_ctx, raw), (ranked_ctx, ranked) = (conventions_review(tmp_path, script, mode, gen, scope(), catalogue)
                                            for mode, gen in (("raw_sentences", "g-raw"), ("ranked_cap", "g-ranked")))

    async def both():
        return await asyncio.gather(raw, ranked)

    raw_review, ranked_review = asyncio.run(both())
    assert script.calls.count("select") == 1
    assert raw_review.intermediate[0] == ranked_review.intermediate[0]
    assert [s["id"] for s in raw_review.intermediate[0]["selected"]] == ["C0003", "C0001", "C0002"]
    assert raw_ctx.rendered_prompts["select"] == ranked_ctx.rendered_prompts["select"]
    traces = {review.generation_id: review.trace[0] for review in (raw_review, ranked_review)}
    reused = [t for t in traces.values() if t.reused_from]
    assert len(reused) == 1 and reused[0].reused_from in traces and reused[0].cost_usd == 0
    assert {t.step for t in traces.values()} == {"select"}


@pytest.mark.parametrize("other", [{"models": {"default": {"name": "m2"}}}, {"scaffolds": {"default": {"name": "s2"}}},
                                   {"sample_index": 1}, {"case_id": "c2"}, {"mode": "ape"}])
def test_a_different_model_scaffold_sample_case_or_mode_never_shares_a_select(tmp_path, other):
    script = Script(select=SELECTION, review={"findings": []})
    catalogue = write_catalogue(tmp_path / "catalogue.json")
    for step_scope in (scope(), scope(**other)):
        asyncio.run(conventions_review(tmp_path, script, "raw_sentences", "g", step_scope, catalogue)[1])
    assert script.calls.count("select") == 2


def test_a_different_catalogue_or_title_never_shares_a_select(tmp_path):
    script = Script(select=SELECTION, review={"findings": []})
    runs = [(write_catalogue(tmp_path / "a.json"), make_pr()),
            (write_catalogue(tmp_path / "b.json", digest="other"), make_pr()),  # same rules, another source
            (write_catalogue(tmp_path / "c.json", n=2), make_pr()),
            (write_catalogue(tmp_path / "a.json"), make_pr(title="feat: a different title"))]
    for catalogue, pr in runs:
        asyncio.run(conventions_review(tmp_path, script, "raw_sentences", "g", scope(), catalogue, pr)[1])
    assert script.calls.count("select") == 4


def test_without_a_step_scope_nothing_is_shared(tmp_path):
    script = Script(select=SELECTION, review={"findings": []})
    catalogue = write_catalogue(tmp_path / "catalogue.json")
    for _ in range(2):
        ctx, review = conventions_review(tmp_path, script, "raw_sentences", "g", None, catalogue)
        assert asyncio.run(review).trace[0].reused_from is None
    assert script.calls.count("select") == 2 and not (tmp_path / "cache" / "conventions_select").exists()


def test_concurrent_cache_requests_build_once_and_a_failed_build_caches_nothing(tmp_path):
    ctx = LocalRuntime(cache_dir=tmp_path, mock_responder=Script())
    builds = []

    async def build():
        builds.append(1)
        await asyncio.sleep(0.05)
        if len(builds) == 1:
            raise RuntimeError("first build fails")
        return SearchHit(source="history", ref_id="r", snippet="")

    async def many():
        return await asyncio.gather(*(ctx.cache("thing", {"k": 1}, build) for _ in range(5)), return_exceptions=True)

    results = asyncio.run(many())
    assert sum(isinstance(r, RuntimeError) for r in results) == 1
    assert [r.ref_id for r in results if isinstance(r, SearchHit)] == ["r"] * 4 and len(builds) == 2


def test_archived_arms_on_one_case_share_the_select_and_other_models_do_not(tmp_path, monkeypatch):
    select_calls = []
    real = runtime.mock_answer

    def counting(step, prompt, output_type):
        if step == "select":
            select_calls.append(prompt)
            return output_type.model_validate(SELECTION)
        return real(step, prompt, output_type)

    monkeypatch.setattr(runtime, "mock_answer", counting)
    catalogue = write_catalogue(tmp_path / "catalogue.json")
    pr = make_pr()

    def inputs(mode, model="opus_5_5", scaffold="claude_code_sub"):
        return run_inputs(reviewer="conventions", reviewer_config={"catalogue_path": str(catalogue),
                                                                   "delivery_mode": mode},
                          model=model, scaffold=scaffold, case=pr, configs_root=REPO_CONFIGS, cutoff_at=PR_CUTOFF)

    arms = [inputs("raw_sentences"), inputs("ranked_cap"), inputs("filtered_notes"),
            inputs("raw_sentences", model="local_ds41_flash", scaffold="ape_agent")]

    async def all_arms():
        return await asyncio.gather(*(runtime.review_archived(pr, arm, archive_root=tmp_path / "archive", mock=True)
                                      for arm in arms))

    reviews = asyncio.run(all_arms())
    assert len(select_calls) == 2
    assert len({json.dumps(r.intermediate[0], sort_keys=True) for r in reviews}) == 1
    assert sum(1 for r in reviews if r.trace[0].reused_from) == 2
