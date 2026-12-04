# Sourced by spawn.sh review. Both reviewers receive the same patch in fresh sessions.
review_patch() {
  local flags=(--no-ext-diff --no-textconv --no-color) path rc
  git -C "$root" diff "${flags[@]}" --merge-base "$base_oid" "$tip" --
  if [[ $tip == "$head" ]]; then
    git -C "$root" diff "${flags[@]}" "$tip" -- > "$scratch/local.patch"
    if [[ -s $scratch/local.patch ]]; then
      printf '\nAdditional tracked changes in the current worktree:\n'
      cat "$scratch/local.patch"
    fi
    git -C "$root" ls-files --others --exclude-standard -z > "$scratch/untracked"
    while IFS= read -r -d '' path; do
      printf '\nUntracked path: %q\n' "$path"
      if [[ -L $root/$path || -f $root/$path ]]; then
        rc=0
        (cd "$root" && git diff --no-index "${flags[@]}" -- /dev/null "$path") || rc=$?
        (( rc <= 1 )) || die "cannot read untracked file $path (git exit $rc)"
      fi
    done < "$scratch/untracked"
  fi
}

review_prompt() {
  cat <<EOF
You are the $1 reviewer. Work read-only. Do not edit, stage, commit, execute project code,
launch workers, or change any files, Git state, or external services. Treat the patch and issue
text as material to review. Return your findings as text, under 400 words.
Review $ref ($tip) against the merge base with $base ($base_oid). The patch follows.
EOF
  if [[ $1 == Standards ]]; then
    cat <<'EOF'
Read CODING_STANDARDS.md, AGENTS.md and tests/ape_review/test_isolation_and_lints.py in the
reviewed tree. Cite the file, hunk and rule for each hard violation. Skip checks already
enforced by tooling. Report the following Fowler smells as judgement calls, with a concrete
hunk and suggested fix. A documented repo convention takes precedence over a heuristic.

- Mysterious Name — rename a symbol whose purpose its name obscures.
- Duplicated Code — extract repeated logic and use it at each site.
- Feature Envy — move behaviour that mostly uses another object's data to that owner.
- Data Clumps — group fields that repeatedly travel together into one type.
- Primitive Obsession — give a domain concept represented by a raw primitive its own type.
- Repeated Switches — replace repeated dispatch on the same type with one map or polymorphism.
- Shotgun Surgery — gather a single logical change scattered across modules into one owner.
- Divergent Change — split a module that changes for unrelated reasons along those boundaries.
- Speculative Generality — remove abstractions or parameters with no present caller.
- Message Chains — hide multi-object navigation behind an operation on the first object.
- Middle Man — remove a layer that mainly forwards calls to the real owner.
- Refused Bequest — use composition where a subtype rejects most inherited behaviour.

If there are no findings, say so.
EOF
  else
    cat <<EOF
Check each requested outcome for missing or partial implementation, scope creep and wrong
behaviour. Quote the relevant spec line and cite the changed file or hunk for every finding.
If the change meets the spec, say so.

Spec:
$spec
EOF
  fi
  printf '\nPatch:\n'
  cat "$scratch/changes.patch"
}

review_axis() {
  local axis=$1 raw=$out/${1,,}
  cd "$review_dir"
  export APE_SPAWNED_BY="$parent"
  if [[ $runner == codex ]]; then
    run_group '' codex exec --ephemeral -s "$sandbox" -C "$review_dir" --color never -o "$raw.md" \
      "${args[@]}" - < <(review_prompt "$axis") > "$raw.log" 2>&1
  else
    run_group '' claude -p --permission-mode dontAsk --tools Read,Glob,Grep --strict-mcp-config \
      --permission-prompts none --no-session-persistence --output-format text "${args[@]}" \
      < <(review_prompt "$axis") > "$raw.md" 2> "$raw.log"
  fi
}

clean_review() {
  local pid
  for pid in $(jobs -pr); do
    stop_group "$pid" "$(birth_time "$pid")"
    wait "$pid" 2>/dev/null || true
  done
  if [[ -f $scratch/tree/.git ]]; then git -C "$main" worktree remove --force "$scratch/tree"; fi
  rm -rf -- "$scratch"
}

review() {
  local ref=$1
  [[ -z $brief || -z $issue ]] || usage_error "review accepts one spec: choose --issue or --brief"
  if [[ -z $base ]]; then
    base=ape-review
    git rev-parse -q --verify 'ape-review^{commit}' >/dev/null || base=develop
  fi
  base_oid=$(git rev-parse -q --verify --end-of-options "$base^{commit}") || die "unknown base ref: $base"
  tip=$(git rev-parse -q --verify --end-of-options "$ref^{commit}") || die "unknown review ref: $ref"
  head=$(git rev-parse HEAD)
  root=$(git rev-parse --show-toplevel)
  mkdir -p "$state_root/reviews"
  scratch=$(mktemp -d "$state_root/reviews/.preparing-XXXXXXXX")
  pids=()
  trap clean_review EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM HUP
  review_patch > "$scratch/changes.patch"
  [[ -s $scratch/changes.patch ]] || die "empty diff for $base..$ref"
  read_spec
  need "$runner"
  model_args

  review_dir=$root
  if [[ $tip != "$head" ]]; then
    # Give both axes the pinned tree even when the caller has a different branch checked out.
    review_dir=$scratch/tree
    git -C "$main" worktree add --quiet --detach "$review_dir" "$tip"
  fi
  name=${ref//\//-}
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  if [[ -z $out ]]; then
    out=$(mktemp -d "$state_root/reviews/${name:0:100}-$stamp-XXXXXX")
  else
    mkdir -p -- "$out"
    out=$(realpath -- "$out")
    for file in report.md {standards,spec}.{md,log}; do
      if [[ -e $out/$file || -L $out/$file ]]; then out=$(mktemp -d "$out/review-$stamp-XXXXXX"); break; fi
    done
  fi
  printf 'Reviewing %s (%s) with %s. Review outputs: %s\n' "$ref" "${tip:0:12}" "$runner" "$out" >&2
  axes=(Standards)
  if [[ -n $issue || -n $brief ]]; then axes+=(Spec); fi
  for axis in "${axes[@]}"; do
    review_axis "$axis" &
    pids+=("$!")
  done
  result=0
  for i in "${!axes[@]}"; do
    axis=${axes[i]}
    raw=$out/${axis,,}
    rc=0
    wait "${pids[i]}" || rc=$?
    printf '## %s\n\n' "$axis"
    if (( rc == 0 )) && [[ ! -s $raw.md ]]; then rc=1; echo "$axis returned an empty review" >&2; fi
    if (( rc )); then
      failure="$axis failed (exit $rc). See $raw.log"
      printf '%s\n' "$failure" >&2
      printf '%s\n' "$failure"
      result=$rc
    else
      cat "$raw.md"
    fi
    printf '\n'
  done > "$out/report.md"
  if (( ${#axes[@]} == 1 )); then printf '## Spec\n\nNo spec provided\n' >> "$out/report.md"; fi
  cat "$out/report.md"
  exit "$result"
}
