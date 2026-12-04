# Extract review conventions from earlier Mathlib reviews

Below are excerpts of Mathlib maintainer reviews written before {{cutoff_at}}: inline comments,
review summaries, pull request discussion and Zulip messages. Each excerpt starts with its
reference in square brackets.

Extract the conventions these reviewers enforce: reusable rules that a future pull request
could break, not remarks about one pull request.

For each convention give:

- **rule**: one sentence stating what Mathlib expects, specific enough to check against code
  (for example "State `Monotone` lemmas with `≤` in the hypothesis, not `<`").
- **situation**: when the rule applies, so a later reader can tell whether a diff triggers it.
- **kind**: `naming`, `formatting` (layout, docstrings, syntax style) or `substantive`
  (statements, generality, API design, placement, proofs).
- **source_refs**: the references of the excerpts that show reviewers asking for it. Cite only
  references that appear below.

Merge excerpts that ask for the same thing into one convention. Leave out requests that depend
on a single pull request's content, and rules no excerpt supports.

## Excerpts

{{excerpts}}
