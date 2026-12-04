# Match a review's findings to a maintainer's asks: the resolution (v2)

`packet.json` holds one Mathlib pull request, the changes its maintainers asked the author to
make (`asks`), and one or more reviews of it under blind aliases (`reviews`, each `R1`, `R2`, ...).
Each review shows only its first findings, numbered by `index`; judge only what is shown.

For every review and every ask, decide whether **doing what a finding asks would satisfy the
maintainer's request**. Different wording counts, and so does a different implementation that
meets what the ask requires; imitating the maintainer's text is not required. Naming the right
problem is not enough here: the finding's remedy must get the author to the requested result.

Questions on either side: an ask phrased as a question is satisfied by a finding that asks the
same question or makes the change the question points to ("is `h` needed?" is met by "drop `h`").
A finding phrased as a question counts as asking for the change it points to.

- `reached`: doing what the finding asks would satisfy the ask.
- `partial`: a finding addresses the same concern, but doing what it asks would satisfy the ask
  only in part, or by a remedy that does not meet what the maintainer asked for.
- `no`: no shown finding does either.

## Two edge cases to resolve the same way every time

**Alternative proof golf.** When an ask is a tactic-golf ask (shorten this proof, make this
`simp`-closed, inline this, etc.), an equal-or-shorter working proof golf using a *different*
tactic than the ask mentions counts as `reached`: the author's proof is now as short as the
maintainer wanted. When the ask instead names a specific library API or lemma the proof should
use (for example, "use `List.foo` here"), a proof golf that avoids that named API/lemma is
`partial`, even if it is shorter: the maintainer asked for that API, not just for any shorter
proof. Only a finding that uses the named API/lemma (or an equally-specific alias of it) is
`reached` in that case.

**Subsumed local edit.** When an ask is about a local name, a `have`, a `let`, a specific
hypothesis or an intermediate step inside a proof block, and a shown finding replaces or deletes
that whole proof block so the commented-on local hypothesis/step no longer exists in the new
code, count that finding as `reached`: the awkward local code the maintainer flagged is
eliminated. (A finding that only renames or reshuffles the same hypothesis inside the same block
is judged on its own merits.)

Give `reached` and `partial` the `finding_index` of the finding that best supports it, and a
one-sentence `rationale`. Give `no` no `finding_index`. Return exactly one verdict per ask for
every review alias, using the asks' `ask_id`s, and no others. Judge each review on its own:
another review's findings never count for it.
