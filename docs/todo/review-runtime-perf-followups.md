# Review runtime performance: what the 2026-12-03 fixes left open

**Status**: open, 2026-12-03. Follows the three fixes on branch `ape-review-perf-core`: indexed
`declaration_search` off the event loop, the shared cold-Lean cache with direct `lean`, and one
`select` step shared by the conventions delivery modes.
**Cost**: none to investigate; item 4 needs a live run, and only the user starts those.

## Measured (zero spend, TangentCone workspace `b7a2822…+c3b2e5616d01`, load average ~77 on 64 cores)

| | before | after |
|---|---|---|
| `declaration_search`, every call | 10.8-27.4 s full scan, run on the event loop | warm lookup 0.08-6.8 ms in a thread; a cold index costs 16 s once per workspace, with the loop's worst stall 18.7 ms |
| 12 sessions × 4 warm searches at once | n/a | 32 ms in total; worst loop stall 1.6 ms |
| `verify_edit`, first verifier on a workspace | 51.9 s (setup-file 15.1 s; `lake env lean` 30.8 s and 36.7 s) | 40.7 s (`lake env` 7.2 s alongside setup-file 13.8 s; direct `lean` 21.4 s and 26.9 s) |
| `verify_edit`, any later verifier (new step, arm or model) | 51.9 s again | 25.8 s: one compile; no `lake env`, setup-file or baseline |
| conventions `select` per (case, model, sample) | 2 (raw, ranked) | 1; mock study: 20 entries for 40 conventions cells |

Index answers matched the full scan on 6 real queries, including `le` (8 hits) and `Continuous.add`
(0 hits). A broken edit gave identical `VerifyResult`s through `lake env lean` and direct `lean`.

## Open

1. **The first query for a broad leaf parses many files.** `Continuous.add` reaches 1,533
   candidate files on first touch (14.7 s in a thread; repeats take 4.6 ms). That much pure-Python
   parsing triggers one full GC (~130 ms under this load), which pauses the loop. The index itself
   no longer adds GC-tracked objects; a bare `gc.collect()` of this process's heap already takes
   66-81 ms. Options: parse in a subprocess, or `gc.freeze()` after imports in the CLI composition
   root. The second affects the whole process, so the user decides.
2. **Who pays for a shared `select`.** The generation that runs it records the cost. One that reuses
   it records `reused_from` and zero cost. No report sums trace cost today. A per-arm cost table
   would charge `select` to whichever arm ran first (in the mock pass that was always `raw`).
   Decide whether to amortize it before such a table exists.
3. **The shared `select` is kept on disk** (`<archive_root>/.cache/conventions_select/`), so it
   persists across runs. When a failed conventions generation is retried, it reuses its own earlier
   `select`. That is consistent with sealed generations being reused, but it means a retry does not
   resample `select`.
4. **Live effect not yet measured.** The 2026-12-03 diagnosis came from the live
   `nov10_two_model_repl` run: 98% of a 1,018 s window was spent with the event loop frozen. To
   confirm the fix, run the study live and compare the containment hooks' `Read`/`Grep`/`Glob`
   latency and the relay turn time (15.5 s → 77.1 s in that run) with that run.
