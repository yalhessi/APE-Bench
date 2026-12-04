# Match a review's findings to a maintainer's asks: the issue (v2)

`packet.json` holds one Mathlib pull request, the changes its maintainers asked the author to
make (`asks`), and one or more reviews of it under blind aliases (`reviews`, each `R1`, `R2`, ...).
Each review shows only its first findings, numbered by `index`; judge only what is shown.

For every review and every ask, decide whether a finding raises **the concern the maintainer
raised**: the specific problem or aspect of the code the ask is about. The remedy does not matter
here. A finding that names the same problem but proposes a different fix, or no fix, counts.

Questions on either side: an ask phrased as a question ("is this hypothesis needed?", "why not
`simp`?") is about the concern behind it, and a finding phrased as a question raises the concern
it asks about. Judge the concern, not the grammar.

- `reached`: a finding identifies that concern, at the place or in the scope the ask is about.
- `partial`: a finding is about the same place or topic, but identifies only part of the concern,
  or a neighbouring problem that would not lead the author to it.
- `no`: no shown finding does either.

## Two edge cases to resolve the same way every time

**Subsumed local edit (the complement of the resolution rule).** When the ask is about a local
name, a `have`, a `let`, a specific hypothesis or an intermediate step inside a proof block, a
finding that only replaces or deletes the whole proof block — without ever raising the local
naming or local-step concern itself — is `no` on this rubric, even though it may be `reached` on
`resolution_v2`. The author is not led to the maintainer's concern; the awkward local code
disappears only as a side effect of a wider rewrite.

**Generic verbosity complaint vs a named library lemma.** When the ask specifically points to an
existing library lemma the author should use (for example, "this is just `Nat.foo`"), a finding
that only complains the proof is verbose or proposes a different generalization — without naming
that existing library lemma or an equivalent one — is `partial`: it is about the same spot and
the same kind of concern, but it does not name the maintainer's actual lemma-reuse point. A
finding that names the right existing lemma (or an equally-specific alias) is `reached`.

Give `reached` and `partial` the `finding_index` of the finding that best supports it, and a
one-sentence `rationale`. Give `no` no `finding_index`. Return exactly one verdict per ask for
every review alias, using the asks' `ask_id`s, and no others. Judge each review on its own:
another review's findings never count for it.
