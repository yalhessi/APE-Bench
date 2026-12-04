"""Lean verification and reviewer tools: the Stage 1 edit, outcome and retrieval invariants.

No Lean runs here. `FakeLean` stands in for `lake`: it reads the file each compile was given
and answers with JSON diagnostics chosen by the test.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ape.toolkits.execute.lean.core.build_manager import reviewed_workspace_key
from ape_review.protocols import SearchHit
from ape_review.schema import FileChange, PRInput, TextProvenance
from ape_review.tools import (
    MAX_HITS,
    MAX_RESULT_CHARS,
    TOOL_NAMES,
    ToolSession,
    register_review_tools,
    search_declarations,
)
from ape_review.verifier import (
    ColdLeanVerifier,
    EditRequestError,
    normalize_rel_path,
    parse_imports,
    splice_declaration,
    splice_span,
    validate_edit_request,
)
from ape_review.workspaces import (
    WorkspaceNotReadyError,
    build_reviewed_workspace,
    compute_workspace_key,
    prepare_reviewed_sources,
    resolve_reviewed_workspace,
)

FOO = """import Mathlib.A

namespace Foo

/-- The doc of bar. -/
@[simp] theorem bar : True := trivial

/-- The doc of baz. -/
@[simp, norm_cast]
private noncomputable def baz : Nat := 1

theorem qux : True := by
  trivial

end Foo
"""

FILES = {
    "Mathlib.lean": "import Mathlib.A\nimport Mathlib.B\nimport Mathlib.Foo\n",
    "Mathlib/A.lean": "/-\nCopyright header\n-/\ndef a : Nat := 1\n",
    "Mathlib/B.lean": "import Mathlib.A\n\ndef b : Nat := a\n",
    "Mathlib/Foo.lean": FOO,
    "Mathlib/Other.lean": "namespace Other\n\ntheorem bar : True := trivial\n\nend Other\n",
    "lean-toolchain": "leanprover/lean4:v4.26.0\n",
}


def write_tree(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


class FakeLean:
    """A `Runner`: `respond(code, cwd)` returns `([(severity, text[, line]), ...], returncode)`."""

    def __init__(self, respond=None, options=None):
        self.respond = respond or (lambda code, cwd: ([], 0))
        self.options = {"autoImplicit": False, "weak.linter.mathlibStandardSet": True} \
            if options is None else options
        self.calls: list[tuple] = []

    async def __call__(self, command, cwd, timeout):
        if list(command[:2]) == ["lake", "setup-file"]:
            self.calls.append(("setup", command[2], cwd))
            return json.dumps({"name": "Mathlib.Foo", "options": self.options}) + "\n", "", 0
        code = Path(command[-1]).read_text(encoding="utf-8")
        self.calls.append(("lean", code, cwd, list(command)))
        answer = self.respond(code, cwd)
        if isinstance(answer, BaseException):
            raise answer
        messages, returncode = answer
        stdout = "\n".join(json.dumps({"severity": m[0], "pos": {"line": m[2] if len(m) > 2 else 3}, "data": m[1]})
                           for m in messages)
        return stdout, "", returncode

    def compiles(self) -> list[tuple]:
        return [call for call in self.calls if call[0] == "lean"]


@pytest.fixture
def workspace(tmp_path) -> Path:
    return write_tree(tmp_path / "head", FILES)


@pytest.fixture
def base(tmp_path) -> Path:
    return write_tree(tmp_path / "base", FILES)


def verifier(workspace, fake, base=None, rebuilt=("Mathlib.A", "Mathlib.Foo")) -> ColdLeanVerifier:
    return ColdLeanVerifier(workspace, base, frozenset(rebuilt), runner=fake)


def run(coro):
    return asyncio.run(coro)


# --- Invariant 1, 21, G3: edit requests --------------------------------------------------------

INCOMPLETE = {
    "declaration with empty new_declaration": dict(declaration="Foo.bar", new_declaration="  "),
    "new_declaration with no declaration": dict(new_declaration="theorem bar : True := trivial"),
    "line_start without line_end": dict(line_start=3, replacement="x"),
    "line_start and line_end without replacement": dict(line_start=3, line_end=4),
    "line_end without line_start": dict(line_end=4, replacement="x"),
    "replacement with no span": dict(replacement="theorem x : True := trivial"),
    "no edit and not as_is": dict(),
    "as_is with an edit": dict(as_is=True, line_start=1, line_end=1, replacement=""),
    "both modes": dict(declaration="Foo.bar", new_declaration="theorem bar : True := trivial",
                       line_start=1, line_end=1, replacement=""),
}


@pytest.mark.parametrize("request_", INCOMPLETE.values(), ids=INCOMPLETE.keys())
def test_an_incomplete_edit_request_is_refused_and_never_compiled(workspace, request_):
    with pytest.raises(EditRequestError):
        validate_edit_request(path="Mathlib/Foo.lean", **request_)
    fake = FakeLean()
    result = run(verifier(workspace, fake).verify_edit(path="Mathlib/Foo.lean", **request_))
    assert result.outcome == "invalid_request" and result.error
    assert result.success is not True and result.compiles is None
    assert fake.compiles() == []


def test_an_empty_replacement_over_a_valid_span_deletes_it(workspace):
    assert validate_edit_request(path="Mathlib/Foo.lean", line_start=12, line_end=13, replacement="") == "span"
    edited, delta = splice_span(FOO, 12, 13, "")
    assert "qux" not in edited and delta == -2
    assert edited.splitlines()[9:] == ["private noncomputable def baz : Nat := 1", "", "", "end Foo"]

    fake = FakeLean()
    result = run(verifier(workspace, fake).verify_edit(path="Mathlib/Foo.lean", line_start=12,
                                                       line_end=13, replacement=""))
    assert result.outcome == "compiled" and result.success is True
    assert "theorem qux" not in fake.compiles()[-1][1]


def test_a_span_replacement_keeps_the_following_line(workspace):
    edited, delta = splice_span("a\nb\nc\n", 2, 2, "B1\nB2")
    assert edited == "a\nB1\nB2\nc\n" and delta == 1


@pytest.mark.parametrize("span", [(0, 1), (3, 2), (17, 18)])
def test_an_out_of_range_span_is_refused(workspace, span):
    with pytest.raises(EditRequestError, match="out of range"):
        splice_span(FOO, *span, "x")
    result = run(verifier(workspace, FakeLean()).verify_edit(
        path="Mathlib/Foo.lean", line_start=span[0], line_end=span[1], replacement="x"))
    assert result.outcome == "invalid_request" and "out of range" in result.error


def test_validate_bounds_a_span_by_the_file_length():
    with pytest.raises(EditRequestError, match="out of range"):
        validate_edit_request(path="X.lean", line_start=5, line_end=9, replacement="", line_count=8)


def test_a_missing_file_or_unknown_declaration_is_an_invalid_request(workspace):
    v = verifier(workspace, FakeLean())
    missing = run(v.verify_edit(path="Mathlib/Nope.lean", as_is=True))
    unknown = run(v.verify_edit(path="Mathlib/Foo.lean", declaration="Foo.nope",
                                new_declaration="theorem nope : True := trivial"))
    escape = run(v.verify_edit(path="../base/Mathlib/Foo.lean", as_is=True))
    assert missing.outcome == unknown.outcome == escape.outcome == "invalid_request"
    assert "not found" in unknown.error


@pytest.mark.parametrize("spelling", ["Mathlib/Foo.lean", "target/Mathlib/Foo.lean", "a/Mathlib/Foo.lean",
                                      "b/Mathlib/Foo.lean", "./Mathlib/Foo.lean"])
def test_every_path_spelling_names_the_same_file(spelling):
    assert normalize_rel_path(spelling) == "Mathlib/Foo.lean"


# --- Invariant 2: a compile check without an edit ---------------------------------------------

def test_an_as_is_check_carries_no_success_and_says_what_it_does_not_warrant(workspace):
    result = run(verifier(workspace, FakeLean()).verify_edit(path="Mathlib/Foo.lean", as_is=True))
    assert result.mode == "as_is_compile_check"
    assert result.success is None and result.compiles is True and result.outcome == "compiled"
    assert "no edit was applied" in result.warrant.lower() and "not evidence" in result.warrant.lower()


def test_an_as_is_check_of_a_red_file_reports_every_error_as_preexisting(workspace):
    fake = FakeLean(lambda code, cwd: ([("error", "unsolved goals at expand_apply")], 1))
    result = run(verifier(workspace, fake).verify_edit(path="Mathlib/Foo.lean", as_is=True))
    assert result.compiles is False and result.success is None
    assert result.introduced_errors == [] and "expand_apply" in result.preexisting_errors[0]


# --- Invariant 3, G7: four-way outcomes ----------------------------------------------------------

def edited_only(messages, returncode):
    """Answer the baseline cleanly and the edited file with `messages`, `returncode`."""

    return lambda code, cwd: (messages, returncode) if "by simp" in code else ([], 0)


EDIT = dict(path="Mathlib/Foo.lean", declaration="qux", new_declaration="theorem qux : True := by simp")


@pytest.mark.parametrize("messages, returncode, outcome, compiles", [
    ([], 0, "compiled", True),
    ([("error", "unsolved goals")], 1, "compile_errors", False),
    ([], 137, "environment_failure", None),
    ([("error", "partial")], 137, "environment_failure", None),
    ([], 1, "environment_failure", None),
    ([], -15, "timeout", None),
])
def test_outcomes_are_four_way_and_compiles_never_comes_from_an_empty_error_list(
        workspace, messages, returncode, outcome, compiles):
    result = run(verifier(workspace, FakeLean(edited_only(messages, returncode))).verify_edit(**EDIT))
    assert (result.outcome, result.compiles) == (outcome, compiles)
    assert result.success is (outcome == "compiled")


def test_an_exception_running_lean_is_a_tool_error(workspace, base):
    fake = FakeLean(lambda code, cwd: OSError("lake: not found"))
    v = verifier(workspace, fake, base)
    edit = run(v.verify_edit(**EDIT))
    assert edit.outcome == "tool_error" and "lake: not found" in edit.error and edit.success is False
    assert run(v.verify_edit(path="Mathlib/Foo.lean", as_is=True)).success is None
    assert run(v.verify_snippet(code="example : True := trivial")).outcome == "tool_error"
    assert run(v.compare_client(code="import Mathlib.A")).status == "tool_error"


# --- Invariant 4, 21: introduced vs pre-existing ---------------------------------------------

def test_errors_and_warnings_are_split_by_message_text(workspace):
    def respond(code, cwd):
        old = [("error", "old problem elsewhere"), ("warning", "old long line")]
        if "by simp" in code:
            return old + [("error", "new problem from the edit"), ("warning", "unused variable")], 1
        return old, 1

    result = run(verifier(workspace, FakeLean(respond)).verify_edit(**EDIT))
    assert [e.split(": ", 1)[1] for e in result.introduced_errors] == ["new problem from the edit"]
    assert [e.split(": ", 1)[1] for e in result.preexisting_errors] == ["old problem elsewhere"]
    assert [w.split(": ", 1)[1] for w in result.introduced_warnings] == ["unused variable"]
    assert [w.split(": ", 1)[1] for w in result.preexisting_warnings] == ["old long line"]
    assert result.outcome == "compile_errors"


def test_a_preexisting_error_is_named_as_the_environment_not_the_pr(workspace):
    fake = FakeLean(lambda code, cwd: ([("error", "Unknown constant `Foo.renamed`")], 1))
    result = run(verifier(workspace, fake).verify_edit(**EDIT))
    assert result.introduced_errors == [] and result.preexisting_errors
    assert result.compiles is False and "already in the file" in result.environment_note


def test_the_baseline_is_compiled_once_per_file_across_path_spellings(workspace):
    fake = FakeLean()
    v = verifier(workspace, fake)
    for path in ("Mathlib/Foo.lean", "target/Mathlib/Foo.lean", "./Mathlib/Foo.lean"):
        run(v.verify_edit(**{**EDIT, "path": path}))
    run(v.verify_edit(path="a/Mathlib/Foo.lean", as_is=True))
    baselines = [call for call in fake.compiles() if call[1] == FOO]
    assert len(baselines) == 1
    assert len(fake.compiles()) == 4



def test_a_baseline_without_an_answer_is_not_cached(workspace):
    attempts = []

    def respond(code, cwd):
        if code == FOO:
            attempts.append(code)
            return ([], 137) if len(attempts) == 1 else ([("error", "old problem")], 1)
        return [("error", "old problem")], 1

    v = verifier(workspace, FakeLean(respond))
    first = run(v.verify_edit(**EDIT))
    assert first.introduced_errors and "baseline" in first.environment_note
    second = run(v.verify_edit(**EDIT))
    assert second.introduced_errors == [] and second.preexisting_errors
    run(v.verify_edit(**EDIT))
    assert len(attempts) == 2

def test_setup_file_options_are_passed_and_module_files_get_the_experimental_flag(workspace):
    fake = FakeLean()
    v = verifier(workspace, fake)
    run(v.verify_edit(**EDIT))
    command = fake.compiles()[-1][3]
    assert "autoImplicit=false" in command and "weak.linter.mathlibStandardSet=true" in command
    assert "experimental.module=true" not in command
    run(v.verify_snippet(code="module\n\npublic import Mathlib.A\n"))
    snippet_command = fake.compiles()[-1][3]
    assert "experimental.module=true" in snippet_command
    assert "weak.linter.mathlibStandardSet=true" not in snippet_command
    assert [call[0] for call in fake.calls].count("setup") == 1


# --- Invariant 5, G2: declaration splicing ------------------------------------------------------

def test_a_replacement_without_decoration_keeps_the_files_docstring_and_attribute():
    edited, start, end, delta = splice_declaration(FOO, "bar", "theorem bar : True := by trivial")
    assert "/-- The doc of bar. -/\n@[simp] theorem bar : True := by trivial\n" in edited
    assert (start, end, delta) == (5, 6, 0)


def test_a_replacement_that_repeats_the_attribute_never_doubles_it():
    edited, *_ = splice_declaration(FOO, "Foo.bar", "@[simp] theorem bar : True := by trivial")
    assert edited.count("@[simp] theorem bar") == 1 and "@[simp] @[simp]" not in edited
    assert edited.count("The doc of bar") == 1


def test_multiline_attributes_and_modifiers_are_kept_or_replaced_whole():
    kept, *_ = splice_declaration(FOO, "baz", "def baz : Nat := 2")
    assert "/-- The doc of baz. -/\n@[simp, norm_cast]\nprivate noncomputable def baz : Nat := 2" in kept
    replaced, *_ = splice_declaration(FOO, "baz", "@[simp, norm_cast]\nprivate noncomputable def baz : Nat := 2")
    assert replaced.count("@[simp, norm_cast]") == 1 and replaced.count("noncomputable") == 1
    assert replaced.count("private") == 1
    modifier_only, *_ = splice_declaration(FOO, "baz", "noncomputable def baz : Nat := 2")
    assert modifier_only.count("noncomputable") == 1


def test_a_supplied_docstring_replaces_the_files_and_keeps_its_attribute():
    edited, *_ = splice_declaration(FOO, "bar", "/-- New doc. -/\ntheorem bar : True := trivial")
    assert "The doc of bar" not in edited and edited.count("/-- New doc. -/") == 1
    assert "/-- New doc. -/\n@[simp] theorem bar : True := trivial" in edited


def test_a_splice_leaves_the_neighbouring_declarations_intact():
    edited, start, end, delta = splice_declaration(FOO, "qux", "theorem qux : True :=\n  by\n    trivial")
    assert edited.endswith("theorem qux : True :=\n  by\n    trivial\n\nend Foo\n")
    assert "The doc of baz" in edited and (start, end, delta) == (12, 13, 1)


def test_an_ambiguous_short_name_is_refused_with_every_full_name(tmp_path):
    source = FOO + "\n" + FILES["Mathlib/Other.lean"]
    with pytest.raises(EditRequestError, match="ambiguous") as refused:
        splice_declaration(source, "bar", "theorem bar : True := trivial")
    assert "Foo.bar" in str(refused.value) and "Other.bar" in str(refused.value)
    edited, *_ = splice_declaration(source, "Other.bar", "theorem bar : True := by trivial")
    assert "theorem bar : True := by trivial\n\nend Other" in edited


# --- G1: axioms -----------------------------------------------------------------------------------

@pytest.mark.parametrize("axiom", ["sorryAx", "myCustomAxiom"])
def test_a_forbidden_axiom_in_the_edited_declaration_is_never_compiled(workspace, axiom):
    def respond(code, cwd):
        if "#print axioms Foo.qux" in code:
            return [("information", f"'Foo.qux' depends on axioms: [propext, {axiom}]")], 0
        return [], 0

    fake = FakeLean(respond)
    result = run(verifier(workspace, fake).verify_edit(**EDIT))
    assert result.forbidden_axioms == [axiom]
    assert result.outcome == "compile_errors" and result.success is False
    assert any(axiom in error for error in result.introduced_errors)


def test_axiom_checks_can_be_switched_off_and_never_touch_the_baseline(workspace):
    fake = FakeLean()
    v = verifier(workspace, fake)
    run(v.verify_edit(**EDIT, check_axioms=False))
    assert all("#print axioms" not in call[1] for call in fake.compiles())
    run(v.verify_edit(**EDIT))
    assert fake.compiles()[-1][1].rstrip().endswith("#print axioms Foo.qux")



def test_an_axiom_check_on_a_broken_declaration_adds_no_error_of_its_own(workspace):
    def respond(code, cwd):
        if "#print axioms" not in code:
            return [], 0
        return [("error", "type mismatch"), ("error", "unknown constant 'Foo.qux'", 99)], 1

    result = run(verifier(workspace, FakeLean(respond)).verify_edit(**EDIT))
    assert result.outcome == "compile_errors"
    assert [e.split(": ", 1)[1] for e in result.introduced_errors] == ["type mismatch"]


def test_a_failed_axiom_check_on_a_clean_declaration_is_a_warning_not_an_error(workspace):
    def respond(code, cwd):
        return ([("error", "unknown constant", 99)], 1) if "#print axioms" in code else ([], 0)

    result = run(verifier(workspace, FakeLean(respond)).verify_edit(**EDIT))
    assert result.outcome == "compiled" and result.introduced_errors == []
    assert any("axiom check failed" in w for w in result.introduced_warnings)


# Lean v4.27-v4.29 `module` files refuse `#print axioms`. Without the synthesized sorryAx
# information, a `sorry` edit on such a file would report `compiled`
# (`docs/todo/axiom-check-module-files.md`).
MODULE_REFUSAL = (
    "cannot use `#print axioms` in a `module`; consider temporarily removing "
    "the `module` header or placing the command in a separate file"
)
MODULE_FOO = "module\n\n" + FOO
MODULE_FILES = {**FILES, "Mathlib/Foo.lean": MODULE_FOO}
SORRY_EDIT = dict(path="Mathlib/Foo.lean", declaration="qux", new_declaration="theorem qux : True := sorry")


@pytest.fixture
def module_workspace(tmp_path) -> Path:
    return write_tree(tmp_path / "head", MODULE_FILES)


@pytest.mark.parametrize("sorry_warning", ["declaration uses 'sorry'", "declaration uses `sorry`"])
def test_sorry_in_a_module_file_is_still_a_forbidden_axiom(module_workspace, sorry_warning):
    seen = []

    def respond(code, cwd):
        if "#print axioms" not in code:
            return [], 0
        seen.append(code)
        return [("warning", sorry_warning, 10), ("error", MODULE_REFUSAL, 99)], 1

    fake = FakeLean(respond)
    result = run(verifier(module_workspace, fake).verify_edit(**SORRY_EDIT))
    assert result.outcome == "compile_errors" and result.success is False
    assert result.forbidden_axioms == ["sorryAx"]
    assert any("sorryAx" in e for e in result.introduced_errors)
    assert seen and seen[-1].lstrip().startswith("module") and "sorry" in seen[-1]
    assert seen[-1].rstrip().endswith("#print axioms Foo.qux")


def test_a_clean_edit_in_a_module_file_still_compiles_despite_the_refusal(module_workspace):
    seen = []

    def respond(code, cwd):
        if "#print axioms" not in code:
            return [], 0
        seen.append(code)
        return [("error", MODULE_REFUSAL, 99)], 1

    result = run(verifier(module_workspace, FakeLean(respond)).verify_edit(**EDIT))
    assert result.outcome == "compiled" and result.success is True
    assert result.forbidden_axioms == []
    assert any("axiom check failed" in w for w in result.introduced_warnings)
    assert seen and seen[-1].lstrip().startswith("module") and "by simp" in seen[-1] and "sorry" not in seen[-1]


def test_trailing_blank_lines_do_not_shift_appended_checks_into_the_source(tmp_path):
    """`with_axiom_checks` must base `last` on the stripped prefix: a file ending in two blank
    lines would otherwise count line numbers past them, and the refusal on an appended check
    would land at `line <= last`, be read as a source error, and reject a clean edit."""

    files = {**MODULE_FILES, "Mathlib/Foo.lean": MODULE_FOO + "\n\n"}
    ws = write_tree(tmp_path / "head", files)
    seen = []

    def respond(code, cwd):
        if "#print axioms" not in code:
            return [], 0
        seen.append(code)
        last_line = code.rstrip().count("\n") + 1
        return [("error", MODULE_REFUSAL, last_line)], 1

    result = run(verifier(ws, FakeLean(respond)).verify_edit(**EDIT))
    assert result.outcome == "compiled" and result.success is True
    assert result.forbidden_axioms == []
    assert any("axiom check failed" in w for w in result.introduced_warnings)
    assert seen and seen[-1].endswith("#print axioms Foo.qux\n")


def test_a_preexisting_sorry_elsewhere_does_not_reject_a_clean_edit(module_workspace):
    """An unrelated earlier `sorry` warning is in the baseline, so a clean edit's current
    `sorry`-warning count equals the baseline's: no synthesized sorryAx, outcome compiled."""

    def respond(code, cwd):
        messages = [("warning", "declaration uses 'sorry'", 8)]  # the preexisting bar sorry
        if "#print axioms" in code:
            return messages + [("error", MODULE_REFUSAL, 99)], 1
        return messages, 0

    result = run(verifier(module_workspace, FakeLean(respond)).verify_edit(**EDIT))
    assert result.outcome == "compiled" and result.success is True
    assert result.forbidden_axioms == []
    assert "declaration uses 'sorry'" not in " ".join(result.introduced_warnings)
    assert any("declaration uses 'sorry'" in w for w in result.preexisting_warnings)


def test_warn_sorry_false_bypass_in_a_module_file_is_still_rejected(module_workspace):
    """`set_option warn.sorry false` silences the `declaration uses 'sorry'` warning; without the
    bypass guard a sorry edit on a module file would read as compiled. Emit sorryAx pessimistically
    whenever the refusal fires on a source that suppresses the warning."""

    bypass_edit = dict(SORRY_EDIT, new_declaration="set_option warn.sorry false in\ntheorem qux : True := sorry")

    def respond(code, cwd):
        # No sorry warning (suppressed), only the refusal.
        return ([("error", MODULE_REFUSAL, 99)], 1) if "#print axioms" in code else ([], 0)

    result = run(verifier(module_workspace, FakeLean(respond)).verify_edit(**bypass_edit))
    assert result.outcome == "compile_errors" and result.success is False
    assert result.forbidden_axioms == ["sorryAx"]
    assert any("sorryAx" in e for e in result.introduced_errors)

# --- snippets and client comparison --------------------------------------------------------------

def test_parse_imports_reads_the_header_only():
    code = "/- Copyright\n  header -/\nmodule\n\npublic import Mathlib.A\nimport all Mathlib.B\n" \
           "-- note\nimport Mathlib.Foo\n\ndef x := 1\nimport Nope\n"
    assert parse_imports(code) == ["Mathlib.A", "Mathlib.B", "Mathlib.Foo"]


def test_a_snippet_importing_mathlib_discloses_the_unrebuilt_modules(workspace):
    v = verifier(workspace, FakeLean())
    result = run(v.verify_snippet(code="import Mathlib\n\nexample : a = 1 := rfl\n"))
    assert result.mode == "snippet" and result.outcome == "compiled"
    assert "Mathlib.B" in result.environment_note and "not rebuilt" in result.environment_note
    direct = run(v.verify_snippet(code="import Mathlib.Foo\n\nexample : True := trivial\n"))
    assert direct.environment_note is None


def test_compare_client_compiles_the_exact_snippet_on_base_and_head(workspace, base):
    code = "import Mathlib.Foo\n\nexample : Foo.bar = Foo.bar := rfl\n"
    fake = FakeLean(lambda c, cwd: ([("error", "unknown constant")], 1) if cwd == base else ([], 0))
    result = run(verifier(workspace, fake, base).compare_client(code=code))
    assert result.status == "compared"
    assert (result.base_compiles, result.head_compiles) == (False, True)
    assert result.base_errors and not result.head_errors
    assert sorted(str(call[2]) for call in fake.compiles()) == sorted([str(base), str(workspace)])
    assert all(call[1] == code for call in fake.compiles())


@pytest.mark.parametrize("imports", ["import Mathlib.B", "import Mathlib"])
def test_compare_client_is_inconclusive_when_imports_reach_an_unrebuilt_dependent(workspace, base, imports):
    fake = FakeLean()
    result = run(verifier(workspace, fake, base).compare_client(code=f"{imports}\n\nexample := b\n"))
    assert result.status == "inconclusive" and "Mathlib.B" in result.reason
    assert fake.compiles() == []


def test_compare_client_without_a_base_is_inconclusive(workspace):
    result = run(verifier(workspace, FakeLean()).compare_client(code="import Mathlib.A\n"))
    assert result.status == "inconclusive" and "base" in result.reason


# --- Invariant 22: declaration search -----------------------------------------------------------

UNICODE = """namespace Foo

theorem tensorμ : True := trivial

lemma α₁_le : True := trivial

theorem Measure.μ' : True := trivial

theorem tensorμ_comm : True := trivial

end Foo
"""


@pytest.mark.parametrize("query, full", [("tensorμ", "Foo.tensorμ"), ("α₁_le", "Foo.α₁_le"),
                                         ("Measure.μ'", "Foo.Measure.μ'"), ("Foo.tensorμ", "Foo.tensorμ")])
def test_declaration_search_takes_unicode_names_verbatim_and_reports_full_names(workspace, query, full):
    write_tree(workspace, {"Mathlib/Unicode.lean": UNICODE})
    hits = search_declarations(workspace, query)
    assert [hit.title for hit in hits] == [full]
    assert hits[0].metadata["path"] == "Mathlib/Unicode.lean" and hits[0].source == "declaration"


def test_declaration_search_never_reports_a_leaf_as_a_full_name(workspace):
    hits = search_declarations(workspace, "bar", changed_files=["target/Mathlib/Foo.lean"])
    assert [hit.title for hit in hits] == ["Foo.bar", "Other.bar"]
    assert [hit.metadata["in_pr"] for hit in hits] == [True, False]
    assert search_declarations(workspace, "bar", limit=1)[0].title in {"Foo.bar", "Other.bar"}


def test_declaration_search_refuses_prose(workspace):
    with pytest.raises(ValueError):
        search_declarations(workspace, "the new declaration should be removed")


# --- Invariant 7, 22, G8: the retrieval gate -------------------------------------------------------

CUTOFF = datetime(2026, 1, 1, tzinfo=timezone.utc)


class Corpus:
    def __init__(self, hits):
        self.hits, self.calls = hits, []

    async def __call__(self, query, *, cutoff_at, exclude_pr, limit):
        self.calls.append({"query": query, "cutoff_at": cutoff_at, "exclude_pr": exclude_pr, "limit": limit})
        return self.hits


def hit(i, *, pr=1, stamp="2025-06-01T00:00:00Z", snippet="text"):
    return SearchHit(source="history", ref_id=f"c{i}", snippet=snippet, timestamp=stamp,
                     metadata={"pr_number": pr})


@pytest.mark.parametrize("tool", ["history_search", "zulip_search"])
def test_a_missing_cutoff_refuses_the_read_and_still_traces_it(tool):
    corpus, rows = Corpus([hit(1)]), []
    session = ToolSession(history_search_fn=corpus, zulip_search_fn=corpus, trace_hook=rows.append)
    result = run(getattr(session, tool)("simp lemma naming"))
    assert result == {"success": False, "error": "no retrieval cutoff"}
    assert corpus.calls == []
    assert rows == session.trace and rows[0]["tool"] == tool and rows[0]["success"] is False


def test_the_gate_passes_exclude_pr_and_drops_late_undated_or_own_hits():
    corpus = Corpus([hit(1), hit(2, pr=42), hit(3, stamp="2026-02-01T00:00:00+00:00"), hit(4, stamp=None),
                     hit(5, stamp="last spring")])
    session = ToolSession(cutoff_at=CUTOFF, exclude_pr=42, history_search_fn=corpus)
    result = run(session.history_search("naming", limit=50))
    assert corpus.calls == [{"query": "naming", "cutoff_at": CUTOFF, "exclude_pr": 42, "limit": MAX_HITS}]
    assert result["result_ids"] == ["c1"] and result["dropped_by_gate"] == 4  # undated is not provably early
    assert session.trace[0]["exclude_pr"] == 42 and session.trace[0]["cutoff_at"] == CUTOFF.isoformat()


def test_search_results_are_capped_in_count_and_size():
    session = ToolSession(cutoff_at=CUTOFF, zulip_search_fn=Corpus([hit(i, snippet="x" * 1000) for i in range(20)]))
    result = run(session.zulip_search("anything"))
    assert result["count"] <= MAX_HITS and result["truncated"] is True
    assert sum(len(item["snippet"]) for item in result["results"]) <= MAX_RESULT_CHARS


def test_a_failing_corpus_is_reported_and_traced():
    def broken(query, **_):
        raise ConnectionError("index unavailable")

    session = ToolSession(cutoff_at=CUTOFF, history_search_fn=broken)
    result = run(session.history_search("x"))
    assert result["success"] is False and "index unavailable" in result["error"]
    assert session.trace[0]["success"] is False and "index unavailable" in session.trace[0]["error"]


# --- the session's edit record ---------------------------------------------------------------------

def test_every_edit_call_is_recorded_with_its_patch_and_every_call_is_traced(workspace):
    session = ToolSession(verifier=verifier(workspace, FakeLean()))
    ok = run(session.lean_verify_edit(**EDIT))
    refused = run(session.lean_verify_edit(path="Mathlib/Foo.lean", line_start=3))
    as_is = run(session.lean_verify_edit(path="Mathlib/Foo.lean", as_is=True))
    assert ok["success"] is True and refused["outcome"] == "invalid_request" and "success" not in as_is
    first, second = session.verified_edits
    assert first.ok and first.outcome == "compiled" and first.declaration == "qux"
    assert "+theorem qux : True := by simp" in first.patch and first.path == "Mathlib/Foo.lean"
    assert (first.line_start, first.line_end) == (12, 13)
    assert not second.ok and second.outcome == "invalid_request" and second.patch == ""
    assert [row["outcome"] for row in session.trace] == ["compiled", "invalid_request", "compiled"]


def test_a_tool_without_a_verifier_reports_instead_of_raising():
    session = ToolSession()
    result = run(session.lean_verify("example : True := trivial"))
    assert result["success"] is False and session.trace[0]["success"] is False


# --- G5: registration --------------------------------------------------------------------------------

def test_only_the_requested_tools_are_registered(workspace):
    from fastmcp import FastMCP

    mcp = FastMCP("review")
    session = ToolSession(verifier=verifier(workspace, FakeLean()), cutoff_at=CUTOFF,
                          history_search_fn=Corpus([]))
    granted = register_review_tools(mcp, session, ["lean_verify_edit", "declaration_search", "history_search"])
    names = sorted(tool.name for tool in run(mcp.list_tools()))
    assert granted == ["lean_verify_edit", "declaration_search", "history_search"]
    assert names == sorted(granted)


def test_an_unknown_or_unbacked_tool_is_refused_before_anything_registers(workspace):
    from fastmcp import FastMCP

    mcp = FastMCP("review")
    with pytest.raises(ValueError, match="unknown"):
        register_review_tools(mcp, ToolSession(), ["lean_verify", "code_hover"])
    with pytest.raises(ValueError, match="zulip_search"):
        register_review_tools(mcp, ToolSession(verifier=verifier(workspace, FakeLean())),
                              ["lean_verify", "zulip_search"])
    assert run(mcp.list_tools()) == []
    assert TOOL_NAMES == {"lean_verify_edit", "lean_verify", "lean_compare_client",
                          "declaration_search", "history_search", "zulip_search"}


def test_registered_tools_call_through_to_the_session(workspace):
    from fastmcp import FastMCP

    mcp = FastMCP("review")
    session = ToolSession(verifier=verifier(workspace, FakeLean()))
    register_review_tools(mcp, session, ["lean_verify_edit"])
    run(mcp.call_tool("lean_verify_edit", EDIT))
    assert len(session.verified_edits) == 1 and session.trace[0]["tool"] == "lean_verify_edit"


# --- workspaces ---------------------------------------------------------------------------------------

DIFF = """diff --git a/Mathlib/A.lean b/Mathlib/A.lean
--- a/Mathlib/A.lean
+++ b/Mathlib/A.lean
@@ -1,4 +1,4 @@
 /-
 Copyright header
 -/
-def a : Nat := 1
+def a : Nat := 2
"""


def pr_input(diff=DIFF, base_sha="b" * 40) -> PRInput:
    return PRInput(case_id="local@test", base_sha=base_sha, reviewed_head_sha="h" * 40, patch_sha256="p",
                   title=TextProvenance(text="t"), description=TextProvenance(text="d"), diff=diff,
                   changed_files=[FileChange(path="Mathlib/A.lean", status="modified", additions=1, deletions=1)])


def test_the_workspace_key_is_apes_so_existing_builds_resolve():
    assert compute_workspace_key("b" * 40, DIFF) == reviewed_workspace_key("b" * 40, DIFF)


def test_resolution_finds_the_reviewed_workspace_base_toolchain_and_rebuilt_modules(tmp_path):
    pr = pr_input()
    root = tmp_path / "workspaces"
    with pytest.raises(WorkspaceNotReadyError, match="not built"):
        resolve_reviewed_workspace(pr, workspaces_root=root)
    planned = resolve_reviewed_workspace(pr, workspaces_root=root, require_reviewed=False)
    assert not planned.is_reviewed and planned.rebuilt_modules == []

    write_tree(root / pr.base_sha, FILES)
    write_tree(root / compute_workspace_key(pr.base_sha, pr.diff), FILES)
    resolved = resolve_reviewed_workspace(pr, workspaces_root=root)
    assert resolved.is_reviewed and resolved.base_workspace_root == root / pr.base_sha
    assert resolved.rebuilt_modules == ["Mathlib.A"] and resolved.toolchain == "leanprover/lean4:v4.26.0"
    assert build_reviewed_workspace(pr, base_sha=pr.base_sha, diff=pr.diff, workspaces_root=root) == resolved


def test_a_failed_build_state_is_named_when_the_workspace_is_missing(tmp_path):
    pr = pr_input()
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    key = compute_workspace_key(pr.base_sha, pr.diff)
    (snapshots / f"{key}.state").write_text(json.dumps({"status": "failed", "error_message": "lake build boom"}))
    with pytest.raises(WorkspaceNotReadyError, match="boom"):
        resolve_reviewed_workspace(pr, workspaces_root=tmp_path / "workspaces")


@pytest.mark.skipif(shutil.which("patch") is None, reason="needs GNU patch")
def test_prepared_sources_carry_the_diff_and_leave_the_base_untouched(tmp_path):
    base_root = write_tree(tmp_path / "base", FILES)
    build_root = tmp_path / "build"
    prepare_reviewed_sources(build_root, base_root, diff=DIFF, changed_files=["Mathlib/A.lean"])
    assert "def a : Nat := 2" in (build_root / "Mathlib/A.lean").read_text()
    assert not (build_root / "Mathlib/A.lean").is_symlink()
    assert (build_root / "Mathlib/B.lean").is_symlink()
    assert "def a : Nat := 1" in (base_root / "Mathlib/A.lean").read_text()


@pytest.mark.skipif(shutil.which("patch") is None, reason="needs GNU patch")
def test_a_diff_that_does_not_apply_is_refused(tmp_path):
    base_root = write_tree(tmp_path / "base", {**FILES, "Mathlib/A.lean": "something else\n"})
    with pytest.raises(RuntimeError, match="does not apply"):
        prepare_reviewed_sources(tmp_path / "build", base_root, diff=DIFF, changed_files=["Mathlib/A.lean"])
