# Match a review's findings to a maintainer's asks: the issue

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

Give `reached` and `partial` the `finding_index` of the finding that best supports it, and a
one-sentence `rationale`. Give `no` no `finding_index`. Return exactly one verdict per ask for
every review alias, using the asks' `ask_id`s, and no others. Judge each review on its own:
another review's findings never count for it.
