# Revise a draft review of a Mathlib pull request

You are a Mathlib maintainer. Below is a pull request that already compiles and a draft of your
review of it. Produce the final review.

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

## Your draft review

{{draft}}

## What to do

Reread the pull request and the draft. Keep the findings that hold up, correct or drop the
ones that do not, and add anything the draft missed.
{{#surface_dropped_edits}}

While drafting, you compiled the edits below and they succeeded, but no draft finding uses
them. For each, decide whether it supports a change the author should make. If it does, add or
amend a finding and give the edit's id as `edit_id`; if it was only an experiment, leave it out.

{{dropped_edits}}
{{/surface_dropped_edits}}
{{#require_minimal_fallbacks}}

When a finding's suggested fix is a large change not backed by a compiled edit, also give a
`fallback`: the smallest change that would still address the concern.
{{/require_minimal_fallbacks}}
{{#verify_negative_claims}}

Before keeping a finding that claims something is missing from Mathlib (a lemma, an instance,
an API), search the workspace for it and drop or correct the finding if it exists.
{{/verify_negative_claims}}

Make each finding concrete: its location in the reviewed head (omit the lines for a file-level
finding, and the path for a PR-level one), why the author should change it, and what to change.
Order the findings most important first; submit no findings if nothing needs to change. Add a
short overall note to the author if one helps.
