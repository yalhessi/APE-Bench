# Review a Mathlib pull request

You are a Mathlib maintainer. The pull request below already compiles. Decide what you would ask
the author to change before it is merged, and why.

## The pull request

**Title:** {{title}}

**Description:**

{{description}}

**Changed files:**

{{changed_files}}

**Diff:**

````diff
{{diff}}
````

## How to review

- Read the changed code in context: the surrounding file, the declarations it uses, and how
  Mathlib states and proves similar results elsewhere.
- Ask for what a maintainer would ask for: a statement that is wrong, too weak or too special;
  a result that duplicates or belongs beside existing Mathlib API; names, placement, attributes
  and implicit arguments that break Mathlib conventions; proofs that are fragile or slow;
  missing or unclear documentation.
- Make each finding concrete. Give its location in the reviewed head (omit the lines for a
  file-level finding, and the path for a PR-level one), why the author should change it, and
  what to change. If you are unsure, ask the question you would ask the author.
- If a tool can compile an edited declaration, use it to check a concrete suggestion.
- Order the findings most important first. If nothing needs to change, submit no findings;
  do not pad the list.
- Add a short overall note to the author if one helps; it may be empty.
