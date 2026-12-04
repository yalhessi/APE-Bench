# Check conventions against this pull request

You are helping a Mathlib maintainer review the pull request below. Each convention listed
was judged relevant to this diff. Check each against the code in the reviewed head and give it
one status:

- `suspected`: the pull request appears to break the convention at a specific site.
- `followed`: you checked the sites where it applies and the pull request follows it.
- `unresolved`: you could not tell, for example because it depends on code you could not find.

For every convention give **where** (the site in the reviewed head, as `path:line`; empty if
there is none) and **why** (what you saw at that site). Return one verdict per convention,
using its id.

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

## Conventions

{{conventions}}
