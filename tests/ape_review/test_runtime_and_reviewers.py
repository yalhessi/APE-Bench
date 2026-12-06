"""The runtime, the time-gated knowledge layer and the three built-in reviewers, end to end in mock mode."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ape.scaffolds.ape_agent.config import ApeAgentConfig
from ape.tasks.base import create_task_from_data, get_task_class
from ape_review import runtime
from ape_review.knowledge import (
    ConventionCatalogue,
    ConventionEntry,
    ExtractedConvention,
    ExtractedConventions,
    HistoryExcerpt,
    HistoryStore,
    induce_catalogue,
    is_eligible,
)
from ape_review.reviewers.conventions import (
    ConventionReviewer,
    ConventionSelection,
    ConventionsConfig,
    ConventionVerdicts,
)
from ape_review.reviewers.reconcile import (
    ReconcileConfig,
    ReconciledReviewer,
    ReconcileSubmission,
    submission_type,
)
from ape_review.reviewers.solo import SoloConfig, SoloReviewer, SoloSubmission
from ape_review.runtime import (
    REVIEW_WORKSPACE_TASK_TYPE,
    LocalRuntime,
    ReviewWorkspaceTask,
    render_prompt,
)
from ape_review.schema import FileChange, Finding, PRInput, Review, Target, TextProvenance, VerifiedEdit

SRC = Path(__file__).resolve().parents[2] / "src"
PR_CUTOFF = datetime(2026, 2, 1, tzinfo=timezone.utc)


def make_pr(number: int = 42814) -> PRInput:
    return PRInput(
        case_id=f"mathlib4#{number}@abc123", pr_number=number, base_sha="base", reviewed_head_sha="head",
        patch_sha256="p" * 64, title=TextProvenance(text="feat: add Foo.bar_le"),
        description=TextProvenance(status="withheld"),
        diff="+theorem Foo.bar_le (x : ℕ) : bar x ≤ x := by simp",
        changed_files=[FileChange(path="Mathlib/Foo.lean", status="modified", additions=1)])


class Script:
    """A mock responder: one answer (or a callable of the prompt) per step, every call recorded."""

    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    def __call__(self, step, prompt, output_type):
        self.calls.append((step, output_type))
        answer = self.answers[step.split("#")[0]]
        return answer(prompt) if callable(answer) else answer


def mock_runtime(tmp_path, script, **kwargs) -> LocalRuntime:
    return LocalRuntime(**{"cache_dir": tmp_path / "cache", "generation_id": "g1", "mock_responder": script, **kwargs})


def run(coro):
    return asyncio.run(coro)


# --- prompts --------------------------------------------------------------------------------------


def test_render_refuses_a_placeholder_or_section_it_was_not_given(tmp_path):
    template = tmp_path / "t.md"
    template.write_text("A {{x}}\n{{#on}}\nkept {{y}}\n{{/on}}\n{{#off}}\ngone\n{{/off}}\nend", encoding="utf-8")
    assert render_prompt(template, {"x": 1, "y": 2, "unused": 3}, {"on": True, "off": False}) == "A 1\nkept 2\nend"
    with pytest.raises(KeyError, match="placeholder 'y'"):
        render_prompt(template, {"x": 1}, {"on": True, "off": False})
    with pytest.raises(KeyError, match="section 'off'"):
        render_prompt(template, {"x": 1, "y": 2}, {"on": True})


def test_every_shipped_prompt_renders_with_what_its_reviewer_supplies():
    pr_values = runtime.pr_prompt_values(make_pr())
    assert pr_values["description"] == "(description withheld)"
    render_prompt("prompts/solo.md", pr_values)
    render_prompt("prompts/conventions_select.md", {**pr_values, "catalogue": "", "max_selected": 25})
    render_prompt("prompts/conventions_filter.md", {**pr_values, "conventions": ""})
    assert render_prompt("prompts/conventions_deliver.md", {"conventions": "- `c1` rule"}).endswith(
        "breaks one.\n\n- `c1` rule\n")
    render_prompt("prompts/conventions_extract.md", {"cutoff_at": "2026-01-01", "excerpts": ""})
    flags = dict.fromkeys(["surface_dropped_edits", "require_minimal_fallbacks", "verify_negative_claims"], True)
    render_prompt("prompts/reconcile.md", {**pr_values, "draft": "", "dropped_edits": ""}, flags)


# --- solo -----------------------------------------------------------------------------------------


def test_solo_submission_schema_has_only_the_five_finding_fields_and_message():
    schema = SoloSubmission.model_json_schema()
    assert set(schema["properties"]) == {"findings", "message"}
    finding = schema["$defs"]["SoloFindingInput"]
    assert set(finding["properties"]) == {"path", "line_start", "line_end", "claim", "suggested_fix"}
    assert finding["additionalProperties"] is False
    text = json.dumps(schema)
    for leaked in ("fallback", "patch", "action", "verification", "edit_id", "evidence"):
        assert leaked not in text


def test_solo_reviews_end_to_end_in_mock_mode(tmp_path):
    edit = VerifiedEdit(edit_id="E1", path="Mathlib/Foo.lean", patch="-a\n+b", outcome="compiled", ok=True)
    script = Script(review={"message": "Thanks!", "findings": [
        {"path": "Mathlib/Foo.lean", "line_start": 1, "line_end": 1, "claim": "Too special.", "suggested_fix": "Generalise."},
        {"path": "Mathlib/Foo.lean", "line_start": 9, "line_end": 3, "claim": "Bad span.", "suggested_fix": "Keep it."},
        {"line_start": 4, "claim": "No path.", "suggested_fix": "Still kept."}]})
    ctx = mock_runtime(tmp_path, script, verified_edits=[edit])

    review = run(SoloReviewer(SoloConfig()).review(make_pr(), ctx))

    assert [f.claim for f in review.findings] == ["Too special.", "Bad span.", "No path."]
    assert review.findings[0].target == Target(path="Mathlib/Foo.lean", line_start=1, line_end=1)
    assert review.findings[1].target == Target(path="Mathlib/Foo.lean", line_start=9)
    assert review.findings[2].target == Target()
    assert review.message == "Thanks!" and review.generation_id == "g1"
    assert review.verified_edits == [edit]
    assert script.calls == [("review", SoloSubmission)]
    assert "bar x ≤ x" in ctx.rendered_prompts["review"]
    [trace] = review.trace
    assert trace.step == "review" and trace.model == "mock" and trace.prompt_sha256
    assert trace.tools == [*runtime.FRAMEWORK_TOOLS, *runtime.CORE_REVIEW_TOOLS]


def test_solo_accepts_an_empty_review_and_grants_the_tools_it_enables(tmp_path):
    ctx = mock_runtime(tmp_path, Script(review={"findings": []}))
    review = run(SoloReviewer(SoloConfig(enable_history=True, enable_compare_client=True)).review(make_pr(), ctx))
    assert review.findings == [] and review.message == ""
    assert review.trace[0].tools[-2:] == ["history_search", "lean_compare_client"]


# --- conventions ----------------------------------------------------------------------------------


def write_catalogue(tmp_path, n=12, cutoff="2026-01-01T00:00:00Z", refs=None) -> Path:
    entries = [ConventionEntry(id=f"C{i:04d}", rule=f"Rule {i}.", situation=f"Situation {i}.",
                               source_refs=(refs or {}).get(i, [f"mathlib4#{1000 + i}:r{i}"]),
                               latest_timestamp="2025-12-01T00:00:00Z") for i in range(1, n + 1)]
    path = tmp_path / "catalogue.json"
    path.write_text(ConventionCatalogue(cutoff_at=cutoff, entries=entries, source_digest="d").model_dump_json())
    return path


#: Deliberately not ID order, with a duplicate and an unknown id the reviewer must drop.
RANK = ["C0007", "C0002", "C0011", "C0007", "C0001", "C0009", "C9999", "C0004", "C0012", "C0003",
        "C0005", "C0010", "C0006", "C0008"]
SELECTION = {"selected": [{"id": i, "why": f"site of {i}"} for i in RANK]}
KNOWN_ORDER = list(dict.fromkeys(i for i in RANK if i != "C9999"))


def delivered(review: Review) -> list[str]:
    return next(item for item in review.intermediate if item["step"] == "deliver")["delivered"]


def test_raw_sentences_delivers_the_selection_in_selector_order_without_a_filter(tmp_path):
    script = Script(select=SELECTION, review={"findings": []})
    ctx = mock_runtime(tmp_path, script, cutoff_at=PR_CUTOFF)
    config = ConventionsConfig(catalogue_path=write_catalogue(tmp_path), delivery_mode="raw_sentences")

    review = run(ConventionReviewer(config).review(make_pr(), ctx))

    assert [step for step, _ in script.calls] == ["select", "review"]
    assert delivered(review) == KNOWN_ORDER
    select = review.intermediate[0]
    assert [s["id"] for s in select["selected"]] == KNOWN_ORDER
    assert [s["rank"] for s in select["selected"]] == list(range(1, 13))
    assert select["unknown_ids"] == ["C9999"]
    prompt = ctx.rendered_prompts["review"]
    assert prompt.startswith(render_prompt("prompts/solo.md", runtime.pr_prompt_values(make_pr())))
    positions = [prompt.index(f"`{i}`") for i in KNOWN_ORDER]
    assert positions == sorted(positions)
    assert "at most 25 conventions" in ctx.rendered_prompts["select"]


def test_an_unclassified_convention_is_shown_without_a_kind(tmp_path):
    path = write_catalogue(tmp_path, n=2)
    catalogue = ConventionCatalogue.model_validate_json(path.read_text())
    catalogue.entries[0].kind = None
    path.write_text(catalogue.model_dump_json())
    script = Script(select={"selected": [{"id": "C0001", "why": "x"}, {"id": "C0002", "why": "y"}]},
                    review={"findings": []})
    ctx = mock_runtime(tmp_path, script, cutoff_at=PR_CUTOFF)
    run(ConventionReviewer(ConventionsConfig(catalogue_path=path, delivery_mode="raw_sentences"))
        .review(make_pr(), ctx))
    prompt = ctx.rendered_prompts["review"]
    assert "- `C0001` Rule 1." in prompt and "- `C0002` (substantive) Rule 2." in prompt


def verdicts(statuses: dict[str, str]):
    return {"verdicts": [{"id": i, "status": statuses.get(i, "suspected"), "where": f"Mathlib/Foo.lean:{n}",
                          "why": "seen"} for n, i in enumerate(reversed(KNOWN_ORDER), 1) if i != "C0003"]}


def test_filtered_notes_drops_followed_keeps_unresolved_and_keeps_selector_order(tmp_path):
    # Verdicts arrive in reverse order and C0003 gets none, so it counts as unresolved.
    script = Script(select=SELECTION, filter=verdicts({"C0002": "followed", "C0009": "unresolved"}),
                    review={"findings": []})
    ctx = mock_runtime(tmp_path, script, cutoff_at=PR_CUTOFF)
    config = ConventionsConfig(catalogue_path=write_catalogue(tmp_path), delivery_mode="filtered_notes")

    review = run(ConventionReviewer(config).review(make_pr(), ctx))

    assert [step for step, _ in script.calls] == ["select", "filter", "review"]
    assert delivered(review) == [i for i in KNOWN_ORDER if i != "C0002"]
    filtered = next(item for item in review.intermediate if item["step"] == "filter")["verdicts"]
    assert [v["id"] for v in filtered] == KNOWN_ORDER
    assert {v["id"]: v["status"] for v in filtered}["C0003"] == "unresolved"
    assert "Judged unresolved at Mathlib/Foo.lean" in ctx.rendered_prompts["review"]


def test_ranked_cap_keeps_the_eight_best_ranked_survivors(tmp_path):
    script = Script(select=SELECTION, filter=verdicts({"C0011": "followed"}), review={"findings": []})
    ctx = mock_runtime(tmp_path, script, cutoff_at=PR_CUTOFF)
    config = ConventionsConfig(catalogue_path=write_catalogue(tmp_path))
    assert config.delivery_mode == "ranked_cap" and config.max_conventions == 8

    review = run(ConventionReviewer(config).review(make_pr(), ctx))

    assert delivered(review) == [i for i in KNOWN_ORDER if i != "C0011"][:8]
    assert "`C0010`" not in ctx.rendered_prompts["review"]


def test_drop_unresolved_and_no_survivors_leave_the_solo_prompt_untouched(tmp_path):
    script = Script(select={"selected": [{"id": "C0003", "why": "x"}]}, filter={"verdicts": []},
                    review={"findings": []})
    ctx = mock_runtime(tmp_path, script, cutoff_at=PR_CUTOFF)
    config = ConventionsConfig(catalogue_path=write_catalogue(tmp_path), drop_unresolved=True)
    review = run(ConventionReviewer(config).review(make_pr(), ctx))
    assert delivered(review) == []
    assert ctx.rendered_prompts["review"] == render_prompt("prompts/solo.md", runtime.pr_prompt_values(make_pr()))


@pytest.mark.parametrize("cutoff", ["2026-02-01T00:00:00Z", "2026-03-01T00:00:00Z"])
def test_conventions_refuse_a_catalogue_not_cut_before_the_pr_cutoff(tmp_path, cutoff):
    script = Script()
    ctx = mock_runtime(tmp_path, script, cutoff_at=PR_CUTOFF)
    config = ConventionsConfig(catalogue_path=write_catalogue(tmp_path, cutoff=cutoff))
    with pytest.raises(ValueError, match="not before"):
        run(ConventionReviewer(config).review(make_pr(), ctx))
    assert script.calls == []


def test_conventions_refuse_a_catalogue_citing_the_pr_under_review(tmp_path):
    ctx = mock_runtime(tmp_path, Script(), cutoff_at=PR_CUTOFF)
    config = ConventionsConfig(catalogue_path=write_catalogue(tmp_path, refs={3: ["mathlib4#42814:r1"]}))
    with pytest.raises(ValueError, match="cites the PR under review"):
        run(ConventionReviewer(config).review(make_pr(42814), ctx))


# --- reconcile ------------------------------------------------------------------------------------


def parent_review() -> Review:
    return Review(
        case_id=make_pr().case_id, generation_id="solo-gen-1", message="Nice work.",
        findings=[Finding(target=Target(path="Mathlib/Foo.lean", line_start=10, line_end=12),
                          claim="Name is off.", suggested_fix="Rename to `bar_le_self`.")],
        verified_edits=[
            VerifiedEdit(edit_id="E1", path="Mathlib/Foo.lean", line_start=11, line_end=11, patch="-x\n+y",
                         outcome="compiled", ok=True),
            VerifiedEdit(edit_id="E2", path="Mathlib/Foo.lean", line_start=30, line_end=31,
                         declaration="Foo.baz", patch="-simp\n+exact le_rfl", outcome="compiled", ok=True),
            VerifiedEdit(edit_id="E3", path="Mathlib/Foo.lean", line_start=40, patch="-a\n+b",
                         outcome="compile_errors", ok=False)])


RECONCILED = {"message": "Final.", "findings": [
    {"path": "Mathlib/Foo.lean", "line_start": 30, "line_end": 31, "claim": "`simp` is overkill.",
     "suggested_fix": "Use `exact le_rfl`.", "fallback": "Use `simp only`.", "edit_id": "E2"},
    {"path": "Mathlib/Foo.lean", "line_start": 10, "claim": "Name is off.", "suggested_fix": "Rename.",
     "edit_id": "E3"}]}


def test_reconcile_surfaces_only_unused_compiled_edits_and_attaches_their_patches(tmp_path):
    script = Script(reconcile=RECONCILED)
    ctx = mock_runtime(tmp_path, script, generation_id="rec-1", parent_review=parent_review())

    review = run(ReconciledReviewer(ReconcileConfig()).review(make_pr(), ctx))

    prompt = ctx.rendered_prompts["reconcile"]
    assert "`E2`" in prompt and "declaration `Foo.baz`" in prompt
    assert "`E1`" not in prompt and "`E3`" not in prompt  # cited by overlap / did not compile
    assert "`fallback`" in prompt and "Rename to `bar_le_self`." in prompt
    assert script.calls == [("reconcile", ReconcileSubmission)]
    first, second = review.findings
    assert (first.patch, first.verification, first.evidence, first.fallback) == (
        "-simp\n+exact le_rfl", "compiled", ["E2"], "Use `simp only`.")
    assert (second.patch, second.verification) == (None, "unchecked")  # E3 never compiled
    assert [e.edit_id for e in review.verified_edits] == ["E1", "E2", "E3"]
    assert review.intermediate == [
        {"step": "parent", "generation_id": "solo-gen-1", "findings": 1, "verified_edits": 3},
        {"step": "reconcile", "mode": "reconcile", "surfaced_edits": ["E2"]}]
    assert review.generation_id == "rec-1"


def test_ordinary_reread_control_rereads_the_same_parent_draft_without_evidence(tmp_path):
    parent = parent_review()
    reread_answer = {"message": "Final.", "findings": [
        {k: v for k, v in item.items() if k not in ("fallback", "edit_id")} for item in RECONCILED["findings"]]}
    full = mock_runtime(tmp_path, Script(reconcile=RECONCILED), parent_review=parent)
    control = mock_runtime(tmp_path, Script(reconcile=reread_answer), parent_review=parent)

    run(ReconciledReviewer(ReconcileConfig()).review(make_pr(), full))
    review = run(ReconciledReviewer(ReconcileConfig(ordinary_reread_control=True)).review(make_pr(), control))

    with_evidence, reread = full.rendered_prompts["reconcile"], control.rendered_prompts["reconcile"]
    draft = with_evidence[with_evidence.index("## Your draft review"):with_evidence.index("## What to do")]
    assert draft in reread and "Rename to `bar_le_self`." in draft
    assert "`E2`" not in reread and "`fallback`" not in reread
    assert len(full.trace) == len(control.trace) == 1  # equal budget: one turn each
    assert review.intermediate[0]["generation_id"] == "solo-gen-1"
    assert review.intermediate[1] == {"step": "reconcile", "mode": "ordinary_reread", "surfaced_edits": []}


def _finding_fields(output_type) -> set[str]:
    schema = output_type.model_json_schema()
    item = schema["properties"]["findings"]["items"]["$ref"].rsplit("/", 1)[-1]
    return set(schema["$defs"][item]["properties"])


def test_the_reread_control_schema_has_no_fallback_or_edit_id(tmp_path):
    control = ReconcileConfig(ordinary_reread_control=True)
    assert {"fallback", "edit_id"}.isdisjoint(_finding_fields(submission_type(control)))
    assert "fallback" not in _finding_fields(submission_type(ReconcileConfig(require_minimal_fallbacks=False)))
    assert "edit_id" in _finding_fields(submission_type(ReconcileConfig(require_minimal_fallbacks=False)))
    assert {"fallback", "edit_id"} <= _finding_fields(submission_type(ReconcileConfig()))

    # The control, answering with a fallback the treatment's prompt asks for, is refused by its schema.
    ctx = mock_runtime(tmp_path, Script(reconcile=RECONCILED), parent_review=parent_review())
    with pytest.raises(ValueError, match="fallback"):
        run(ReconciledReviewer(control).review(make_pr(), ctx))


def test_reconcile_needs_the_accepted_parent_of_the_same_case(tmp_path):
    with pytest.raises(RuntimeError, match="no accepted parent review"):
        run(ReconciledReviewer(ReconcileConfig()).review(make_pr(), mock_runtime(tmp_path, Script())))
    other = mock_runtime(tmp_path, Script(), parent_review=parent_review())
    with pytest.raises(ValueError, match="parent review is for"):
        run(ReconciledReviewer(ReconcileConfig()).review(make_pr(99999), other))


# --- runtime --------------------------------------------------------------------------------------


def test_cache_builds_once_and_reads_typed_json_back_from_disk(tmp_path):
    builds = []

    async def build():
        builds.append(1)
        return SoloSubmission(findings=[], message="cached")

    key = {"as_of": PR_CUTOFF, "pr": 1}
    first = run(mock_runtime(tmp_path, Script()).cache("solo_draft", key, build))
    second = run(mock_runtime(tmp_path, Script()).cache("solo_draft", key, build))
    assert first == second and isinstance(second, SoloSubmission) and builds == [1]
    [stored] = (tmp_path / "cache" / "solo_draft").glob("*.json")
    assert len(stored.stem) == 64
    with pytest.raises(ValueError, match="simple name"):
        run(mock_runtime(tmp_path, Script()).cache("../escape", key, build))


def test_runtime_modes_and_guards(tmp_path):
    with pytest.raises(ValueError, match="exactly one"):
        LocalRuntime(cache_dir=tmp_path)
    with pytest.raises(ValueError, match="'default'"):
        LocalRuntime(cache_dir=tmp_path, role_configs={"selector": ApeAgentConfig()})
    ctx = mock_runtime(tmp_path, Script(s={"findings": []}))
    with pytest.raises(RuntimeError, match="no Lean verifier"):
        ctx.lean
    with pytest.raises(ValueError, match="use_workspace"):
        run(ctx.agent("s", prompt="p", output_type=SoloSubmission, tools=["history_search"]))
    run(ctx.agent("s", prompt="one", output_type=SoloSubmission))
    run(ctx.agent("s", prompt="two", output_type=SoloSubmission))
    assert ctx.rendered_prompts == {"s": "one", "s#2": "two"}


def test_ape_mode_dispatches_packet_and_workspace_steps(tmp_path, monkeypatch):
    seen = []

    async def fake_run_subtasks(specs, *, config, **kwargs):
        [spec] = specs
        seen.append((spec, config, kwargs.get("task_config_overrides")))
        if spec.task_type == REVIEW_WORKSPACE_TASK_TYPE:
            result = SimpleNamespace(output={"findings": [], "message": "ws"}, token_usage=None, verified_edits=[
                {"edit_id": "E9", "path": "A.lean", "patch": "+x", "outcome": "compiled", "ok": True}])
        else:
            result = SimpleNamespace(outputs={"result.json": {"content": '{"findings": [], "message": "packet"}'}},
                                     token_usage=None)
        outcome = SimpleNamespace(billed_cost=0.25, wall_seconds=3.0)
        return {spec.spec_id: SimpleNamespace(succeeded=True, result=result, outcome=outcome, error=None)}, None

    monkeypatch.setattr(runtime.subtasks, "run_subtasks", fake_run_subtasks)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    ctx = LocalRuntime(cache_dir=tmp_path, generation_id="g", workspace_root=workspace,
                       role_configs={"default": ApeAgentConfig()})

    packet = run(ctx.agent("select", prompt="choose", output_type=SoloSubmission, system_prompt="sys"))
    review = run(ctx.agent("review", prompt="look", output_type=SoloSubmission, use_workspace=True,
                           tools=["zulip_search"]))

    assert (packet.message, review.message) == ("packet", "ws")
    (packet_spec, packet_config, packet_overrides), (ws_spec, ws_config, ws_overrides) = seen
    assert packet_spec.task_type == "packet_session" and packet_overrides is None
    assert packet_spec.task_data["brief"].startswith("sys\n\nchoose")
    assert {f["path"] for f in packet_spec.task_data["files"]} == {"result.schema.json"}
    assert ws_spec.task_data["workspace_root"] == str(workspace)
    assert json.loads(ws_spec.task_data["output_schema_json"]) == SoloSubmission.model_json_schema()
    assert ws_overrides is None  # the task's default framework tools
    assert ws_spec.task_data["review_tools"] == [*runtime.CORE_REVIEW_TOOLS, "zulip_search"]
    for config in (packet_config, ws_config):
        assert "ape_review.runtime" in config.execution.task_modules
    assert [e.edit_id for e in ctx.verified_edits] == ["E9"]
    assert [t.cost_usd for t in ctx.trace] == [0.25, 0.25]


def test_claude_code_packet_steps_may_write_their_answer_and_workspace_steps_stay_read_only(tmp_path, monkeypatch):
    from ape_review.config import load_model, load_scaffold

    seen = {}

    async def fake_run_subtasks(specs, *, config, **kwargs):
        [spec] = specs
        seen[spec.task_type] = config
        if spec.task_type == REVIEW_WORKSPACE_TASK_TYPE:
            result = SimpleNamespace(output={"findings": []}, token_usage=None, verified_edits=[])
        else:
            result = SimpleNamespace(outputs={"result.json": {"content": '{"findings": []}'}}, token_usage=None)
        outcome = SimpleNamespace(billed_cost=0.0, wall_seconds=1.0)
        return {spec.spec_id: SimpleNamespace(succeeded=True, result=result, outcome=outcome, error=None)}, None

    monkeypatch.setattr(runtime.subtasks, "run_subtasks", fake_run_subtasks)
    role = runtime.scaffold_config(load_model("opus_5_5", CONFIGS), load_scaffold("claude_code_sub", CONFIGS))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    ctx = LocalRuntime(cache_dir=tmp_path, generation_id="g", workspace_root=workspace,
                       role_configs={"default": role})
    run(ctx.agent("select", prompt="choose", output_type=SoloSubmission))
    run(ctx.agent("review", prompt="look", output_type=SoloSubmission, use_workspace=True))

    packet, ws = seen["packet_session"], seen[REVIEW_WORKSPACE_TASK_TYPE]
    assert "Write" in packet.tools and "Write" not in packet.disallowed_tools
    assert {"Edit", "MultiEdit", "Bash"} <= set(packet.disallowed_tools)
    assert "Write" not in ws.tools and "Edit" not in ws.tools
    assert {"Write", "Edit", "MultiEdit"} <= set(ws.disallowed_tools)
    assert packet.contain_to_workspace and ws.contain_to_workspace
    assert "Write" not in role.tools and "Write" in role.disallowed_tools  # the role config is not mutated


@pytest.mark.parametrize("output_type", [SoloSubmission, ReconcileSubmission, ConventionSelection, ConventionVerdicts])
def test_mock_answers_are_valid_deterministic_and_long_enough_to_cut(output_type):
    answer = runtime.mock_answer("review", "any prompt", output_type)
    assert answer == runtime.mock_answer("review", "another prompt", output_type)
    [items] = [value for value in answer.model_dump().values() if isinstance(value, list)]
    assert len(items) == runtime.MOCK_ITEMS > 5


CONFIGS = Path(__file__).resolve().parents[2] / "configs"


@pytest.mark.parametrize("model", sorted(p.stem for p in (CONFIGS / "models").glob("*.yaml")))
@pytest.mark.parametrize("scaffold", sorted(p.stem for p in (CONFIGS / "scaffolds").glob("*.yaml")))
def test_every_shipped_model_and_scaffold_pair_builds_a_contained_ape_config(model, scaffold):
    from ape_review.config import load_model, load_scaffold

    m, s = load_model(model, CONFIGS), load_scaffold(scaffold, CONFIGS)
    incompatible_sub = m.route == "subscription" and (
        s.scaffold_type == "ape_agent"
        or (s.scaffold_type == "claude_code" and m.provider not in (None, "anthropic"))
        or (s.scaffold_type == "codex" and m.provider not in (None, "openai"))
    )
    if incompatible_sub:
        with pytest.raises(ValueError, match="subscription route"):
            runtime.scaffold_config(m, s)
        return
    config = runtime.scaffold_config(m, s)
    assert config.scaffold_type == s.scaffold_type and config.execution.max_turns == s.limits.max_turns
    if s.scaffold_type == "claude_code":
        assert config.setting_sources == [] and config.strict_mcp_config and "Bash" in config.disallowed_tools
        assert (config.claude_model is not None) == (m.route == "subscription")
    elif s.scaffold_type == "codex":
        assert config.sandbox_mode == "read-only" and not config.web_search and not config.network_access
        assert config.subscription_route == (m.route == "subscription")
        if m.route == "subscription":
            assert config.use_native_tools and config.uses_relative_workspace_paths
            assert {"shell_tool", "unified_exec", "goals"} <= set(config.disabled_features)
            assert config.codex_model == m.model_name and config.reasoning_effort == m.reasoning_effort
            assert config.cli_version == s.cli_version
        else:
            assert not config.use_native_tools and not config.uses_relative_workspace_paths
            assert config.disabled_features == [] and config.relayed_builtin_tools is None
            assert config.cli_version is None


@pytest.mark.parametrize("use_workspace", [True, False])
def test_codex_subscription_model_builds_clean_codex_steps(use_workspace, tmp_path, monkeypatch):
    """GPT-6.2 Sol on the Codex ChatGPT subscription route, for both workspace and packet steps."""
    from ape_review.config import load_model, load_scaffold

    m, s = load_model("codex_gpt_6_2_sol", CONFIGS), load_scaffold("codex_sub", CONFIGS)
    seen = {}

    async def fake_run_subtasks(specs, *, config, **kwargs):
        [spec] = specs
        seen["config"] = config
        result = (SimpleNamespace(output={"findings": []}, token_usage=None, verified_edits=[]) if use_workspace
                  else SimpleNamespace(outputs={"result.json": {"content": '{"findings": []}'}}, token_usage=None))
        outcome = SimpleNamespace(billed_cost=0.0, wall_seconds=1.0)
        return {spec.spec_id: SimpleNamespace(succeeded=True, result=result, outcome=outcome, error=None)}, None

    monkeypatch.setattr(runtime.subtasks, "run_subtasks", fake_run_subtasks)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    ctx = LocalRuntime(cache_dir=tmp_path, generation_id="g", workspace_root=workspace,
                       role_configs={"default": runtime.scaffold_config(m, s)})
    run(ctx.agent("review", prompt="look", output_type=SoloSubmission, use_workspace=use_workspace))

    config = seen["config"]
    assert config.scaffold_type == "codex" and config.subscription_route
    assert (config.codex_model, config.reasoning_effort, config.cli_version) == ("gpt-6.2-sol", "xhigh", "0.172.0")
    assert config.llm_config.model_name is None and config.relayed_builtin_tools is None
    assert config.sandbox_mode == "read-only" and config.use_native_tools and not config.web_search
    assert config.uses_relative_workspace_paths is True
    assert {"shell_tool", "unified_exec", "memories", "plugins", "goals"} <= set(config.disabled_features)
    assert ctx.trace[0].model == "gpt-6.2-sol" and ctx.trace[0].scaffold == "codex"


def test_codex_subscription_tasks_and_native_file_tools_end_to_end(tmp_path):
    """Caller-level integration check for `codex_gpt_6_2_sol` + `codex_sub` across both task types,
    `CodexScaffold._initial_prompt()`, and the real native MCP `FileSystemToolsProvider`."""
    import logging

    from fastmcp import Client, FastMCP

    from ape.scaffolds.codex.scaffold import CodexScaffold
    from ape.tasks.packet_session import (
        DIR_TOKEN,
        PACKET_SESSION_TASK_TYPE,
        PacketSessionTask,
        output_problems,
    )
    from ape.toolkits.file_system import FileSystemToolsProvider
    from ape_review.config import load_model, load_scaffold

    config = runtime.scaffold_config(load_model("codex_gpt_6_2_sol", CONFIGS), load_scaffold("codex_sub", CONFIGS))

    reviewed_repo = tmp_path / "reviewed_repo"
    (reviewed_repo / "Mathlib").mkdir(parents=True)
    (reviewed_repo / "Mathlib" / "Foo.lean").write_text(
        "theorem Foo.bar_le (x : Nat) : x ≤ x := le_rfl\n", encoding="utf-8")
    (reviewed_repo / "Root.lean").write_text(
        "theorem root_marker : True := trivial\n", encoding="utf-8")

    # Sibling outside workspaces/ (both right above attempt/workspaces and at tmp_path root).
    ws_attempt = tmp_path / "ws_attempt"
    ws_attempt.mkdir()
    outside_gold = ws_attempt / "gold.json"
    outside_gold.write_text('{"secret": "SECRET_GOLD_ASK"}\n', encoding="utf-8")
    (reviewed_repo / "Mathlib" / "leak.json").symlink_to(outside_gold)

    ws_task = create_task_from_data(workspace_payload(reviewed_repo), config.model_copy(deep=True))
    pkt_data = {
        "task_type": PACKET_SESSION_TASK_TYPE,
        "task_id": "pkt-1",
        "brief": f"Read `packet.json` in `{DIR_TOKEN}` and write `result.json` there.",
        "files": [{"path": "packet.json", "content": '{"case": "mathlib4#42814"}'}],
        "outputs": [{"name": "result.json", "kind": "json"}],
    }
    pkt_task = create_task_from_data(pkt_data, config.model_copy(deep=True))
    assert isinstance(ws_task, ReviewWorkspaceTask) and isinstance(pkt_task, PacketSessionTask)

    async def noop_done(_result):
        return None

    async def scenario():
        await ws_task.setup(noop_done, "cli", attempt_path=ws_attempt)
        await pkt_task.setup(noop_done, "cli", attempt_path=tmp_path / "pkt_attempt")

        ws_prompt = await ws_task.create_user_prompt()
        assert "read-only at `target`" in ws_prompt
        assert str(ws_task.target_workspace.path) not in ws_prompt

        pkt_prompt = await pkt_task.create_user_prompt()
        assert pkt_task.folder_reference == "scratch/packet"
        assert "`scratch/packet`" in pkt_prompt
        assert str(pkt_task.packet_dir.resolve()) not in pkt_prompt

        for task in (ws_task, pkt_task):
            scaffold = CodexScaffold()
            scaffold.logger = logging.getLogger("test_codex_sub_integration")
            scaffold.task = task
            initial = await scaffold._initial_prompt(str(task.workspaces_dir))
            assert "Use relative paths in file operations:" in initial
            assert "`scratch/`" in initial
            assert "Never use relative paths" not in initial

        # Workspace task: real native MCP file tools against symlinked target/ and outside gold.json.
        ws_mcp = FastMCP("ws-native")
        FileSystemToolsProvider(task=ws_task, config=ws_task.config).register_tools(
            ws_mcp, {"file_read", "content_search", "file_search"})
        async with Client(ws_mcp) as client:
            read_res = await client.call_tool("file_read", {"file_path": "target/Mathlib/Foo.lean"})
            read_body = read_res.structured_content
            assert read_body["success"] is True and "Foo.bar_le" in read_body["content"]

            top_search = (await client.call_tool(
                "content_search", {"content_pattern": "root_marker", "path": "target/*.lean"})).structured_content
            assert top_search["success"] is True and top_search["files_with_matches"] == 1
            assert top_search["results"][0]["path"] == "target/Root.lean"

            deep_search = (await client.call_tool(
                "content_search", {"content_pattern": "Foo.bar_le", "path": "target/**/*.lean"})).structured_content
            assert deep_search["success"] is True and deep_search["files_with_matches"] == 1
            assert deep_search["results"][0]["path"] == "target/Mathlib/Foo.lean"

            file_search_res = (await client.call_tool(
                "file_search", {"pattern": "*.lean", "directory_path": "target"})).structured_content
            assert file_search_res["success"] is True
            assert "target/Mathlib/Foo.lean" in {r["path"] for r in file_search_res["results"]}

            leak_read = (await client.call_tool(
                "file_read", {"file_path": "target/Mathlib/leak.json"})).structured_content
            assert leak_read["success"] is False
            assert "SECRET_GOLD_ASK" not in json.dumps(leak_read)

            leak_content = (await client.call_tool(
                "content_search", {"content_pattern": "SECRET_GOLD_ASK", "path": "target"})).structured_content
            assert leak_content["success"] is True and leak_content["files_with_matches"] == 0
            assert "SECRET_GOLD_ASK" not in json.dumps(leak_content)
            assert "leak.json" not in json.dumps(leak_content)

            leak_files = (await client.call_tool(
                "file_search", {"pattern": "*.json", "directory_path": "target"})).structured_content
            assert leak_files["success"] is True and leak_files["results"] == []
            assert "leak.json" not in json.dumps(leak_files)
            assert "gold.json" not in json.dumps(leak_files)

            for escape_path in (
                str(outside_gold),
                str(ws_attempt / "*.json"),
                "../*",
                "../gold.json",
                "target/Mathlib/leak.json",
                "target/**/*.json",
            ):
                escaped = (await client.call_tool(
                    "content_search", {"content_pattern": "SECRET_GOLD_ASK", "path": escape_path})).structured_content
                assert escaped["success"] is False
                assert "SECRET_GOLD_ASK" not in json.dumps(escaped)

        # Packet task: real native MCP file_write to <folder_reference>/result.json satisfies output_problems.
        pkt_mcp = FastMCP("pkt-native")
        FileSystemToolsProvider(task=pkt_task, config=pkt_task.config).register_tools(
            pkt_mcp, {"file_read", "file_write"})
        async with Client(pkt_mcp) as client:
            pkt_read = (await client.call_tool(
                "file_read", {"file_path": f"{pkt_task.folder_reference}/packet.json"})).structured_content
            assert pkt_read["success"] is True and "mathlib4#42814" in pkt_read["content"]

            written = (await client.call_tool(
                "file_write", {
                    "file_path": f"{pkt_task.folder_reference}/result.json",
                    "content": '{"findings": [], "message": "ok"}',
                })).structured_content
            assert written["success"] is True

        found, problems = output_problems(pkt_task.packet_dir, pkt_task.data.outputs)
        assert problems == [] and json.loads(found["result.json"]) == {"findings": [], "message": "ok"}

    run(scenario())


@pytest.mark.parametrize("use_workspace", [True, False])
@pytest.mark.parametrize("model", ["opus_5_5", "elm_gpt_6_2_sol"])
def test_both_replication_models_build_clean_claude_code_steps(model, use_workspace, tmp_path, monkeypatch):
    """Opus on the subscription route and GPT-6.2 Sol through the ELM relay, under one pinned CLI,
    for a workspace step and a packet step, with the model named in the step's trace."""
    from ape_review.config import load_model, load_scaffold

    m, s = load_model(model, CONFIGS), load_scaffold("claude_code_sub", CONFIGS)
    seen = {}

    async def fake_run_subtasks(specs, *, config, **kwargs):
        [spec] = specs
        seen["config"] = config
        result = (SimpleNamespace(output={"findings": []}, token_usage=None, verified_edits=[]) if use_workspace
                  else SimpleNamespace(outputs={"result.json": {"content": '{"findings": []}'}}, token_usage=None))
        outcome = SimpleNamespace(billed_cost=0.0, wall_seconds=1.0)
        return {spec.spec_id: SimpleNamespace(succeeded=True, result=result, outcome=outcome, error=None)}, None

    monkeypatch.setattr(runtime.subtasks, "run_subtasks", fake_run_subtasks)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    ctx = LocalRuntime(cache_dir=tmp_path, generation_id="g", workspace_root=workspace,
                       role_configs={"default": runtime.scaffold_config(m, s)})
    run(ctx.agent("review", prompt="look", output_type=SoloSubmission, use_workspace=use_workspace))

    config = seen["config"]
    assert config.scaffold_type == "claude_code" and config.cli_version == "2.1.285"
    assert config.setting_sources == [] and config.strict_mcp_config and config.contain_to_workspace
    assert config.fast_llm_config is None and ("Write" in config.tools) != use_workspace
    llm = config.llm_config
    if m.route == "subscription":
        assert (config.claude_model, config.effort, llm.model_name) == ("claude-opus-5-5", "xhigh", None)
        assert config.subscription_route
    else:
        assert (config.claude_model, config.effort, config.subscription_route) == (None, None, False)
        assert (llm.model_name, llm.openai_api, llm.reasoning_effort, llm.openai_responses_reasoning_carryover) == (
            "elm_gpt_6.2_sol", "responses", "xhigh", True)
        assert llm.formal_model_name == "gpt-6.2-sol" and llm.provider_type.value == "elm"
    assert ctx.trace[0].model == m.model_name and ctx.trace[0].scaffold == "claude_code"


# --- the workspace task ---------------------------------------------------------------------------


def workspace_payload(workspace: Path) -> dict:
    return {"task_type": REVIEW_WORKSPACE_TASK_TYPE, "task_id": "t1", "prompt": "Review it.",
            "system_prompt": "You are a maintainer.", "workspace_root": str(workspace),
            "output_schema_json": json.dumps(SoloSubmission.model_json_schema()), "files": {"notes.md": "hi"}}


def test_review_workspace_task_is_registered():
    assert get_task_class("ape_review_workspace") is ReviewWorkspaceTask


def test_review_workspace_task_rebuilds_in_a_fresh_interpreter_from_task_modules(tmp_path):
    config = ApeAgentConfig()
    config.execution.task_modules = ["ape_review.runtime"]
    script = (
        "import json, sys\n"
        "from ape.scaffolds.ape_agent.config import ApeAgentConfig\n"
        "from ape.tasks.base import create_task_from_data, list_task_types\n"
        "config_dump, payload = json.loads(sys.argv[1])\n"
        "assert 'ape_review.runtime' not in sys.modules\n"
        "assert payload['task_type'] not in list_task_types()\n"
        "task = create_task_from_data(payload, ApeAgentConfig.model_validate(config_dump))\n"
        "print(json.dumps([type(task).__module__, type(task).__name__, task.config.task_config.enabled_tools]))\n")
    argv = json.dumps([config.model_dump(mode="json"), workspace_payload(tmp_path)])
    done = subprocess.run([sys.executable, "-c", script, argv], capture_output=True, text=True, timeout=300,
                          env={**os.environ, "PYTHONPATH": str(SRC)}, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    assert json.loads(done.stdout.strip().splitlines()[-1]) == [
        "ape_review.runtime", "ReviewWorkspaceTask", list(runtime.FRAMEWORK_TOOLS)]


def test_review_workspace_task_links_the_workspace_and_accepts_only_schema_valid_answers(tmp_path):
    from fastmcp import Client, FastMCP

    workspace = tmp_path / "reviewed"
    workspace.mkdir()
    config = ApeAgentConfig()
    config.runs_base_dir = tmp_path / "runs"
    task = create_task_from_data(workspace_payload(workspace), config)
    accepted = []

    async def scenario():
        async def done(result):
            accepted.append(result)

        await task.setup(done, "cli", attempt_path=tmp_path / "attempt")
        assert (tmp_path / "attempt/workspaces/target").resolve() == workspace.resolve()
        assert (tmp_path / "attempt/workspaces/scratch/notes.md").read_text() == "hi"
        assert await task.create_system_prompt() == "You are a maintainer."
        assert "read-only at `target`" in await task.create_user_prompt()
        task.verified_edits.append(VerifiedEdit(edit_id="E1", path="A.lean", patch="+x", outcome="compiled", ok=True))

        mcp = FastMCP("test")
        await task.register_task_tools(mcp)
        async with Client(mcp) as client:
            [tool] = [t for t in await client.list_tools() if t.name == "submit_result"]
            assert set(tool.inputSchema["properties"]) == {"findings", "message"}
            refused = await client.call_tool("submit_result", {"findings": [{"claim": "x"}]})
            assert refused.structured_content["accepted"] is False and not accepted
            ok = await client.call_tool("submit_result", {"findings": [], "message": "fine"})
            assert ok.structured_content["accepted"] is True

    run(scenario())
    [result] = accepted
    assert result.output == {"findings": [], "message": "fine"}
    assert result.verified_edits[0]["edit_id"] == "E1"


def test_review_workspace_task_registers_gated_review_tools_on_its_own_edit_record(tmp_path):
    from fastmcp import FastMCP

    corpus = tmp_path / "history.jsonl"
    corpus.write_text("".join(item.model_dump_json() + "\n" for item in STORE.excerpts))
    payload = {**workspace_payload(tmp_path), "review_tools": ["lean_verify_edit", "history_search"],
               "cutoff_at": PR_CUTOFF.isoformat(), "exclude_pr": 42814, "rebuilt_modules": ["Mathlib.Foo"],
               "corpora": {"history_search": str(corpus)}}
    task = create_task_from_data(payload, ApeAgentConfig())
    session = task.tool_session()
    assert session.verified_edits is task.verified_edits and session.verifier.workspace_root == tmp_path
    assert (session.cutoff_at, session.exclude_pr) == (PR_CUTOFF, 42814)
    found = run(session.history_search("simp"))
    assert found["result_ids"] == ["older", "ok"]  # late, edited-late, own and citing excerpts gated
    mcp = FastMCP("test")
    run(task.register_task_tools(mcp))
    assert {t.name for t in run(mcp.list_tools())} == {"lean_verify_edit", "history_search", "submit_result"}


def test_review_workspace_task_refuses_review_tools_it_cannot_register(tmp_path, monkeypatch):
    from fastmcp import FastMCP

    real_find_spec = runtime.importlib.util.find_spec
    monkeypatch.setattr(runtime.importlib.util, "find_spec",
                        lambda name, *a: None if name == "ape_review.tools" else real_find_spec(name, *a))
    task = create_task_from_data({**workspace_payload(tmp_path), "review_tools": ["lean_verify_edit"]},
                                 ApeAgentConfig())
    with pytest.raises(RuntimeError, match="refusing to drop them"):
        run(task.register_task_tools(FastMCP("test")))


# --- knowledge ------------------------------------------------------------------------------------


def excerpt(ref, pr, created, updated=None, text="Please use `simp only` here."):
    return HistoryExcerpt(ref_id=ref, pr_number=pr, source="inline_comment", author="reviewer",
                          created_at=created, updated_at=updated, path="Mathlib/X.lean", text=text)


STORE = HistoryStore([
    excerpt("ok", 100, "2026-01-10T00:00:00Z", text="Use `simp only` in terminal position."),
    excerpt("late", 101, "2026-02-01T00:00:00Z"),
    excerpt("edited", 102, "2026-01-05T00:00:00Z", updated="2026-02-03T00:00:00Z"),
    excerpt("own", 42814, "2026-01-02T00:00:00Z"),
    excerpt("cites", 103, "2026-01-03T00:00:00Z", text="As said in #42814, prefer `simp only`."),
    excerpt("older", 104, "2025-12-01T00:00:00+00:00", text="simp simp: squeeze it."),
])


def test_is_eligible_gates_creation_edit_pr_and_references():
    kwargs = {"as_of": PR_CUTOFF, "exclude_pr": 7}
    assert is_eligible("2026-01-31T23:59:59Z", None, 1, **kwargs)
    assert not is_eligible("2026-02-01T00:00:00Z", None, 1, **kwargs)
    assert not is_eligible("2026-01-01T00:00:00Z", "2026-02-02T00:00:00Z", 1, **kwargs)
    assert not is_eligible("2026-01-01T00:00:00Z", None, 7, **kwargs)
    assert not is_eligible("2026-01-01T00:00:00Z", None, 1, referenced_prs=[7], **kwargs)
    assert is_eligible("2026-01-01T00:00:00", None, 7, as_of=PR_CUTOFF, exclude_pr=None)


def test_history_store_refuses_a_query_without_as_of():
    with pytest.raises(ValueError, match="as_of"):
        STORE.search("simp", exclude_pr=42814)
    with pytest.raises(ValueError, match="as_of"):
        STORE.eligible_excerpts(as_of=None, exclude_pr=42814)


def test_history_store_shows_only_items_created_and_edited_before_the_cutoff_from_other_prs():
    assert [e.ref_id for e in STORE.eligible_excerpts(as_of=PR_CUTOFF, exclude_pr=42814)] == ["older", "ok"]
    hits = STORE.search("simp only", as_of=PR_CUTOFF, exclude_pr=42814)
    assert [h.ref_id for h in hits] == ["ok", "older"]
    assert hits[0].source == "history" and hits[0].metadata["pr_number"] == 100


def test_catalogue_for_cutoff_refuses_late_catalogues_cited_prs_and_invisible_sources(tmp_path):
    good = write_catalogue(tmp_path, refs={1: ["ok"]})
    assert len(STORE.catalogue_for_cutoff(good, as_of=PR_CUTOFF, exclude_pr=42814).entries) == 12
    with pytest.raises(ValueError, match="as_of"):
        STORE.catalogue_for_cutoff(good, exclude_pr=42814)
    for cutoff in ("2026-02-01T00:00:00Z", "2026-02-15T00:00:00Z"):
        with pytest.raises(ValueError, match="not before"):
            STORE.catalogue_for_cutoff(write_catalogue(tmp_path, cutoff=cutoff), as_of=PR_CUTOFF, exclude_pr=1)
    with pytest.raises(ValueError, match="cites the PR under review"):
        STORE.catalogue_for_cutoff(write_catalogue(tmp_path, refs={2: ["own"]}), as_of=PR_CUTOFF, exclude_pr=42814)
    with pytest.raises(ValueError, match="not visible"):
        STORE.catalogue_for_cutoff(write_catalogue(tmp_path, refs={2: ["edited"]}), as_of=PR_CUTOFF, exclude_pr=1)


def test_induce_catalogue_cites_only_visible_excerpts_and_is_cached(tmp_path):
    extracted = ExtractedConventions(conventions=[
        ExtractedConvention(rule="Squeeze terminal simp.", source_refs=["ok", "older", "late"]),
        ExtractedConvention(rule="Leaked.", source_refs=["own", "edited"])])
    script = Script(conventions_extract=extracted)
    ctx = mock_runtime(tmp_path, script)

    catalogue = run(induce_catalogue(STORE, ctx, cutoff_at=PR_CUTOFF, exclude_pr=42814))
    again = run(induce_catalogue(STORE, mock_runtime(tmp_path, script), cutoff_at=PR_CUTOFF, exclude_pr=42814))

    [entry] = catalogue.entries
    assert (entry.id, entry.source_refs) == ("C0001", ["ok", "older"])
    assert entry.latest_timestamp == "2026-01-10T00:00:00+00:00"
    assert catalogue.cutoff_at == PR_CUTOFF.isoformat() and again == catalogue
    assert len(script.calls) == 1
    prompt = ctx.rendered_prompts["conventions_extract"]
    assert "[ok]" in prompt and "[late]" not in prompt and "[own]" not in prompt and "[cites]" not in prompt
