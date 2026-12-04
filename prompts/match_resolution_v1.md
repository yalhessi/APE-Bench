# Match a review's findings to a maintainer's asks: the resolution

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

Give `reached` and `partial` the `finding_index` of the finding that best supports it, and a
one-sentence `rationale`. Give `no` no `finding_index`. Return exactly one verdict per ask for
every review alias, using the asks' `ask_id`s, and no others. Judge each review on its own:
another review's findings never count for it.
