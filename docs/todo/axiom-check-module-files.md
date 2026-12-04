# A `sorry` edit reads as compiled in module-system files (Lean v4.27–v4.29 eras)

**Status** — closed 2026-12-04 by #18 (candidate (a)); regression tests cover both backends in
`tests/ape_review/test_verifier_and_tools.py` and `tests/ape_review/test_verifier_server.py`
**Cost** — code only; no spend
**Motivating example** — `results/pr_review_v5/probes/lean-server-parity-2026-12-03/run1_parity.jsonl`:
a theorem's proof replaced by `sorry` in `Mathlib/Analysis/SpecialFunctions/Complex/Arctan.lean`
(v4.27.0-rc1) and `Mathlib/Order/Interval/Set/Disjoint.lean` (v4.29.0-rc6) comes back
`outcome: compiled, success: true, forbidden_axioms: []`, from **both** the cold and the server
backend. Both files start with `module`. Lean refuses the appended check there ("cannot use
`#print axioms` in a `module`; consider temporarily removing the `module` header or placing the
command in a separate file"), and `settle_axiom_checks` turns an error on an appended line into an
"axiom check failed" warning when the code has no errors of its own, so the forbidden-axiom rule
never fires. The only trace is the `declaration uses 'sorry'` warning. Same edit on non-module
files (v4.23, v4.24) and on a v4.34 module file: `compile_errors`, `sorryAx`. Also seen in an
earlier probe on `Mathlib/Analysis/InnerProductSpace/Positive.lean` (33337's workspace, v4.27).

**What is observed vs inferred** — observed: the outcomes above, on 2 of 3 module files. Inferred,
untested: every v4.27–v4.29-era module file behaves the same (the message is Lean's, not the
file's); v4.34 lifted the restriction (one file).

**What would close it** — a `sorry` (or custom-axiom) edit in a module file is never `compiled`.
Candidates, cheapest first: (a) when the axiom check failed *because of the module system*, treat
an introduced `declaration uses 'sorry'` warning on a checked declaration as `sorryAx` (catches
sorry, not custom axioms); (b) run the check in a separate non-module document importing the
edited module -- impossible for an unbuilt edit; (c) check the edited text with the `module`
header removed (changes visibility semantics, so only for the axiom check). Decide with a
two-era test (v4.27, v4.29) through `python -m ape_review.verifier_parity`.

**Risk** — today a reviewer can be told a sorry-based edit compiled on the eras that use the
module system before v4.34; `mechanically_verified` would then mark a finding `compiled`.
