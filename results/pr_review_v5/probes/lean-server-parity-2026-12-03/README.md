# The server Lean backend against the cold one, on five toolchain eras (2026-12-03)

No spend: local Lean only. Shared 64-core box at load ~75-80 (other users' jobs), workspaces on
Kerberos NFSv4.2, so absolute seconds carry that noise.

**What was checked.** `ServerLeanVerifier` (`verifier_backend: server`, `src/ape_review/verifier_server.py`)
and `ColdLeanVerifier` were given the same eight calls on one changed file of each of five prebuilt
reviewed workspaces, cold first, then server (one pool, one server per workspace):
`as_is`; a theorem's proof with `skip` added (`valid_proof`, cut route); the same theorem proved by
`exact (rfl : (0 : Nat) = 1)` (`failing_proof`) and by `sorry` (`sorry_proof`); a new theorem
inserted before it (`whole_valid`, whole-file route); three snippets under `import <the file's module>`
(the first opens the header with a `#check` and a `sorry` theorem; then `2 + 2 = 4 := by decide`;
then `example : ω = ω := rfl`, which tests that Mathlib's `autoImplicit false` reaches a snippet).
A call agrees when outcome, compiles, success, introduced errors and warnings (multisets, `↦`/`=>`
and whitespace normalised) and forbidden axioms are equal.

```
python -m ape_review.verifier_parity <workspace>:<file> ... --out parity.jsonl [--concurrent 8]
```

## Result: 40 / 40 the same answer; 0 processes left

`parity.jsonl`, `run.log` (final code; the two fixes below applied).

| toolchain | file | as_is | valid | failing | sorry | whole | snippet open | snippet warm | snippet ω |
|---|---|---|---|---|---|---|---|---|---|
| v4.23.0-rc2 | Dynamics/PeriodicPts/Lemmas | ✓ ok | ✓ ok | ✓ err | ✓ err, sorryAx | ✓ ok | ✓ err, sorryAx | ✓ ok | ✓ err |
| v4.24.0 | Analysis/SpecialFunctions/Log/PosLog | ✓ ok | ✓ ok | ✓ err | ✓ err, sorryAx | ✓ ok | ✓ err, sorryAx | ✓ ok | ✓ err |
| v4.27.0-rc1 | Analysis/SpecialFunctions/Complex/Arctan (`module`) | ✓ ok | ✓ ok | ✓ err | ✓ **ok** | ✓ ok | ✓ err, sorryAx | ✓ ok | ✓ err |
| v4.29.0-rc6 | Order/Interval/Set/Disjoint (`module`) | ✓ ok | ✓ ok | ✓ err | ✓ **ok** | ✓ ok | ✓ err, sorryAx | ✓ ok | ✓ err |
| v4.34.0-rc1 | Data/Nat/Prime/Basic (`module`) | ✓ ok | ✓ ok | ✓ err | ✓ err, sorryAx | ✓ ok | ✓ err, sorryAx | ✓ ok | ✓ ok |

The **bold** cells are a defect both backends share, not a disagreement: on v4.27 and v4.29 module
files Lean refuses `#print axioms`, so a `sorry` edit reads as compiled
(`docs/todo/axiom-check-module-files.md`). The `failing_proof` rows carry `sorryAx` on the non-module
files too (an elaboration error leaves the theorem sorried), equal on both sides.

**Seconds, cold → server** (one call each; the server's first call opens the file and its
diagnostics are the baseline, as the cold path's first call compiles it):

| toolchain | as_is (open) | valid | failing | sorry | whole | snippet open | snippet warm | snippet ω |
|---|---|---|---|---|---|---|---|---|
| v4.23.0-rc2 | 35.2 → 26.6 | 21.7 → 0.38 | 21.8 → 0.11 | 21.8 → 0.11 | 22.0 → 0.31 | 22.9 → 28.1 | 21.6 → 0.02 | 21.6 → 0.02 |
| v4.24.0 | 44.8 → 33.4 | 26.6 → 0.87 | 26.9 → 0.80 | 27.4 → 0.77 | 27.5 → 1.02 | 29.2 → 38.5 | 26.8 → 0.02 | 20.2 → 0.02 |
| v4.27.0-rc1 | 50.0 → 32.5 | 31.1 → 1.32 | 30.9 → 0.44 | 29.1 → 0.44 | 30.8 → 1.29 | 36.9 → 38.6 | 30.8 → 0.03 | 32.8 → 0.03 |
| v4.29.0-rc6 | 34.1 → 18.6 | 19.1 → 0.14 | 19.0 → 0.17 | 19.5 → 0.14 | 19.0 → 0.17 | 20.2 → 20.4 | 19.8 → 0.02 | 19.4 → 0.02 |
| v4.34.0-rc1 | 59.0 → 23.1 | 20.2 → 0.66 | 20.4 → 0.25 | 20.3 → 0.23 | 21.5 → 0.57 | 39.5 → 61.4 | 19.8 → 0.03 | 21.3 → 0.02 |
| **median** | **44.8 → 26.6** | cut (15): **21.8 → 0.38** | | | whole (5): **22.0 → 0.57** | **~23 → ~38** | warm snippets (10): **21.6 → 0.02** | |

A snippet under a header no document has open is *slower* than cold (opening a document loads the
import closure through the server; the 2026-10-03 probe saw the same, 8.2 → 8.5 s). Pre-warming the
reviewed module's header at session start is the untried remedy.

**Memory.** The pool kept every server live through the run (two documents each: the file and one
snippet header): PSS of all server trees 2.3, 6.7, 10.9, 13.4, 16.6 GiB after one to five servers,
~3.3 GiB per server -- more than the probe's 1.45 GB for a one-document session. The defaults were
set from this: at most 6 servers x 2 documents, about 20 GiB on a full pool (`APE_REVIEW_MAX_LEAN_SERVERS`,
`APE_REVIEW_LEAN_DOCUMENTS`). The run used the earlier default of 3 documents but opened only 2.

## What the first pass found (`run1_parity.jsonl`, `run1.log`): 26 / 40, all on the cut route

Both differences were the server's, and both are fixed in `src/` (commits `9d7ec8a7`, `e4e67016`):

1. **The cut drops the file's closing `end`s**, so Mathlib's `linter.style.missingEnd` warned "unclosed
   sections or namespaces" at the cut's end of file -- an introduced warning the edit never caused
   (9 calls). Warnings at or past the cut's end of file are now dropped.
2. **Appended `#print axioms` lines were numbered in the cut file.** On v4.27/v4.29 module files the
   refused check becomes an "axiom check failed" warning on that line, which then rendered with a
   different line number than the cold whole-file compile (5 calls). They are now renumbered as in
   the whole edited file.

## Eight cells at once on one warm server

`concurrent8.jsonl`, `concurrent8.log`: on v4.24 and v4.29, after the sequential pass, eight fresh
verifiers sent all eight calls at once (64 per workspace) to the one warm server: **128 / 128 the
same answer as the sequential server call**, one live server per workspace, batch wall 15.8 s and
4.9 s, **no recorded process alive after `close_all()`**. The first such run (`concurrent8_run1.*`,
also 128 / 128) reported one recorded pid still alive 2 s after `close_all()`, gone shortly after:
most likely a child spawned after `close()` took its snapshot of the tree. `close()` now freezes the
tree with SIGSTOP until no new process appears, then kills every member (`8943fb9e`); the rerun above
is with that code, and the harness now waits up to 10 s for reaping and names any survivor.

## Reproduce

```
export PYTHONPATH=$PWD/src:$PWD
W=data/code_execute/repos/mathlib4/workspaces
ape/bin/python -m ape_review.verifier_parity \
  $W/e1a06ff64a663f6e55b80a82cd543c66fdb48f4c+6092b24e2f4b:Mathlib/Dynamics/PeriodicPts/Lemmas.lean \
  $W/a77a0aeac5e8e691c32a65b878b02574930b5f90+304744da43f2:Mathlib/Analysis/SpecialFunctions/Log/PosLog.lean \
  $W/473b57441bc20a2e6d10ff18d4f10afdb025a57e+8f934922bdc5:Mathlib/Analysis/SpecialFunctions/Complex/Arctan.lean \
  $W/4b627f0349938c16df37afa592c456b0a7a74fef+6d111510fcad:Mathlib/Order/Interval/Set/Disjoint.lean \
  $W/dc30148764c51703bf88996506d6731c04393b85+bf53004893c7:Mathlib/Data/Nat/Prime/Basic.lean \
  --out /tmp/parity.jsonl                                    # ~45 min at this load, no spend
```
