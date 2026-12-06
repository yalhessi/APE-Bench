#!/usr/bin/env bash
# One worker per topic worktree. See SKILL.md for the worker and review lifecycles.
set -euo pipefail
shopt -s nullglob

die() { printf 'spawn-session: %s\n' "$*" >&2; exit 1; }
usage_error() { printf 'spawn-session: %s\n' "$*" >&2; exit 2; }
need() { command -v "$1" >/dev/null || die "needs $1"; }
need jq
common=$(git rev-parse --path-format=absolute --git-common-dir) || die "run inside the repository"
main=$(dirname "$common")
trees=$main/.claude/worktrees
state_root=$trees/.spawn-state
parent=${CLAUDE_CODE_SESSION_ID:-${CODEX_THREAD_ID:-unknown}}

transcript_of() {
  if [[ -d $HOME/.claude/projects ]]; then
    find "$HOME/.claude/projects" -maxdepth 2 -name "$1.jsonl" -print -quit
  fi
}

defaults() {
  local t=${SPAWN_TRANSCRIPT:-}
  if [[ -z $t && -n ${CLAUDE_CODE_SESSION_ID:-} ]]; then t=$(transcript_of "$CLAUDE_CODE_SESSION_ID"); fi
  [[ -n $t && -r $t ]] || die "cannot find this session's transcript; pass --model, --effort and --permission-mode"
  model=$(jq -r 'select(.type=="assistant") | .message.model | select(. != "<synthetic>") // empty' "$t" | tail -1)
  effort=$(jq -r 'select(.type=="assistant") | .effort // empty' "$t" | tail -1)
  effort=${effort:-${CLAUDE_EFFORT:-}}
  mode=$(jq -r '.permissionMode // empty' "$t" | tail -1)
}

options() {
  while (( $# )); do
    [[ $# -ge 2 && -n $2 ]] || usage_error "missing value for $1"
    case "$action/$1" in
      */--brief) brief=$2 ;; */--issue) issue=$2 ;; */--runner) runner=$2 ;;
      */--base) base=$2 ;; */--model) model=$2 ;; */--effort) effort=$2 ;;
      */--sandbox) sandbox=$2 ;; start/--permission-mode) mode=$2 ;; review/--out) out=$2 ;;
      *) usage_error "unknown argument: $1" ;;
    esac
    shift 2
  done
  case "$runner" in claude|codex) ;; *) usage_error "--runner accepts claude or codex" ;; esac
}

read_spec() {
  spec=''
  if [[ -n $issue ]]; then
    [[ $issue =~ ^[1-9][0-9]*$ ]] || usage_error "--issue needs a positive issue number"
    need gh
    local json repo=${APE_GH_REPO:-yalhessi/APE-Bench}
    json=$(gh issue view "$issue" --repo "$repo" --json number,title,body,labels) ||
      die "could not read $repo#$issue; check gh authentication and repository access"
    spec=$(jq -er --argjson n "$issue" 'select(.number==$n) |
      "GitHub issue #\(.number): \(.title)\nLabels: \(.labels | map(.name) | join(", "))\n\n\(.body // "")"' <<<"$json") ||
      die "invalid response for $repo#$issue"
  fi
  if [[ -n $brief ]]; then
    [[ -f $brief && -s $brief && -r $brief ]] || die "cannot read nonempty brief: $brief"
    spec+=${spec:+$'\n\n'}$(cat -- "$brief")
  fi
}

claude_defaults() {
  local given_model=$model given_effort=$effort given_mode=$mode
  if [[ -z $model || -z $effort || -z $mode ]]; then defaults; fi
  model=${given_model:-$model} effort=${given_effort:-$effort} mode=${given_mode:-$mode}
  [[ -n $model ]] || die "no model given and none found in this session's transcript"
  case "$effort" in low|medium|high|xhigh|max) ;; *) usage_error "effort '$effort' is not one of low medium high xhigh max" ;; esac
  case "$mode" in acceptEdits|auto|bypassPermissions|manual|dontAsk|plan) ;; *) usage_error "invalid Claude permission mode '$mode'" ;; esac
  if [[ $mode == bypassPermissions ]] &&
     ! jq -e '.bypassPermissionsModeAccepted' "$HOME/.claude.json" >/dev/null 2>&1 &&
     ! jq -e '.skipDangerousModePermissionPrompt' "$HOME/.claude/settings.json" >/dev/null 2>&1; then
    die "--bg in bypassPermissions needs the disclaimer accepted once: run claude --dangerously-skip-permissions in a terminal, or pass another --permission-mode"
  fi
}

model_args() {
  args=()
  if [[ -n $model ]]; then args+=(--model "$model"); fi
  if [[ -n $effort ]]; then
    case "$runner" in
      codex) args+=(-c "model_reasoning_effort=\"$effort\"") ;;
      claude) args+=(--effort "$effort") ;;
    esac
  fi
}

topic_paths() {
  [[ $topic =~ ^[a-z0-9._][a-z0-9._-]*$ ]] && git check-ref-format --branch "$topic" >/dev/null 2>&1 ||
    usage_error "topic must be a branch-safe name: lower case, digits, . _ -"
  wt=$trees/$topic
  state_dir=$state_root/$topic
}

lock_topic() {
  # Keep the lock inode across finish/restart. Detached workers close descriptor 9.
  mkdir -p "$state_root/.locks"
  exec 9>"$state_root/.locks/$topic"
  flock -n 9 || die "another start or finish is in progress for '$topic'"
}

claude_agents() {
  command -v claude >/dev/null && claude agents --json "$@" 9>&-
}

active_agents() {
  local rows
  if rows=$(claude_agents); then printf '%s\n' "$rows"
  elif [[ -f $state_dir/run.json ]] && jq -e '.runner=="claude"' "$state_dir/run.json" >/dev/null; then
    die "cannot check the tracked Claude session in $wt"
  else
    echo '[]'  # Codex can operate with the worktree process check alone.
  fi
}

claude_row() {
  jq -c --arg k "$1" '[.[] | select(.name==$k or (.sessionId // "" | startswith($k)))] | last // empty'
}

# Linux process start time is stable across exec and distinguishes a reused PID.
birth_time() {
  sed -En 's/^.*\) [^ZX] //p' "/proc/$1/stat" 2>/dev/null | cut -d' ' -f19 || true
}

owned_codex() {
  local pid birth
  read -r pid birth < <(jq -r '[.pid,.birth] | @tsv' <<<"$1")
  [[ $pid =~ ^[1-9][0-9]*$ && -n $birth && $(birth_time "$pid") == "$birth" ]]
}

# Called in a background shell. Keep a session leader until its CLI and leftover children exit.
run_group() {
  exec nohup setsid bash -c '
    exit_file=$1; shift
    trap ":" TERM
    rc=0; "$@" || rc=$?
    if pkill -TERM -A -g "$$"; then
      sleep 0.1
      pkill -KILL -A -g "$$" || :
    fi
    if [[ -n $exit_file ]]; then
      printf "%s\n" "$rc" > "$exit_file.tmp" && mv -- "$exit_file.tmp" "$exit_file"
    fi
    exit "$rc"
  ' spawn-session "$@"
}

stop_group() {
  local pid=$1 birth=$2
  [[ -n $birth && $(birth_time "$pid") == "$birth" ]] || return 0
  # A freshly forked shell may still be entering setsid.
  kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || return 0
  for _ in {1..20}; do
    [[ $(birth_time "$pid") == "$birth" ]] || return 0
    sleep 0.1
  done
  if [[ $(birth_time "$pid") == "$birth" ]]; then
    kill -KILL -- "-$pid" 2>/dev/null || [[ $(birth_time "$pid") != "$birth" ]] || die "could not stop pid $pid"
  fi
}

check_tree() {
  [[ $(git -C "$wt" rev-parse --show-toplevel) == "$wt" &&
     $(git -C "$wt" rev-parse --path-format=absolute --git-common-dir) == "$common" &&
     $(git -C "$wt" symbolic-ref --short HEAD) == "$topic" ]] ||
    die "$wt is not the registered worktree for branch $topic"
}

other_sessions() {
  (cd "$wt" && bash -c 'source "$1"; sessions_sharing_tree' _ "$main/.claude/hooks/lib.sh")
  local p cwd
  for p in $(pgrep -u "$UID" -x codex || true); do
    cwd=$(readlink "/proc/$p/cwd") || continue
    if [[ $cwd == "$wt" || $cwd == "$wt/"* ]]; then echo "$p"; fi
  done
}

prepare_tree() {
  local live others
  live=$(active_agents)
  if jq -e --arg t "$topic" --arg w "$wt" 'any(.[]; .name==$t or .cwd==$w)' <<<"$live" >/dev/null; then
    die "a live session already has name '$topic' or worktree '$wt'"
  fi
  if [[ -f $state_dir/run.json ]] && owned_codex "$(cat "$state_dir/run.json")"; then
    die "a Codex worker is already working in $wt"
  fi
  if [[ -e $wt ]]; then
    check_tree
    others=$(other_sessions)
    [[ -z $others ]] || die "a session is already working in $wt (pids $others): one working tree per session"
  elif git -C "$main" show-ref --verify -q "refs/heads/$topic"; then
    git -C "$main" worktree add -q "$wt" "$topic"
  else
    git -C "$main" worktree add -q -b "$topic" "$wt" "$base"
  fi
  "$main/.claude/worktree-setup.sh" "$wt" >/dev/null
}

start() {
  [[ -z ${APE_SPAWNED_BY:-} ]] || die "spawned sessions do not spawn (parent $APE_SPAWNED_BY); name the follow-on thread in your report"
  topic_paths
  [[ -n $brief || -n $issue ]] || usage_error "--brief <file> is required unless --issue <N> is supplied"
  read_spec
  if [[ $runner == claude ]]; then claude_defaults; fi
  need "$runner"
  model_args
  lock_topic
  prepare_tree
  mkdir -p "$state_dir"
  local rules id started pid=null birth='' log=$state_dir/run.log last=$state_dir/last_message.md exit_file=$state_dir/exit_code
  rules="You were started by session $parent through spawn-session. Follow AGENTS.md and CLAUDE.md.
Work only on the assigned thread, on branch $topic in $wt.
Do not start sessions yourself; name any follow-on threads in your report.
Commit at each step boundary with explicit paths. Never merge, push, rewrite history, or delete branches.
Spend nothing: no --execute or paid calls unless the brief explicitly authorizes that exact command.
Do not ask interactive questions. End with commit hashes, measurements, remaining work and decisions."
  if [[ -n $issue ]]; then rules+=$'\n'"Include Refs #$issue in every commit message."; fi
  cd "$wt"
  started=$(date -u +%FT%TZ)
  if [[ $runner == claude ]]; then
    local launch native_row
    launch=$(APE_SPAWNED_BY="$parent" claude --bg -n "$topic" "${args[@]}" --permission-mode "$mode" \
      --settings "$(jq -cn --arg p "$parent" '{env:{APE_SPAWNED_BY:$p}}')" \
      --append-system-prompt "$rules" -- "$spec" 9>&- 2>&1) || die "claude --bg failed: $launch"
    id=$(sed -nE 's/^backgrounded · ([0-9a-fA-F-]+) · .*/\1/p' <<<"$launch")
    [[ -n $id ]] || die "claude --bg did not report a session id: $launch"
    native_row=$(claude_agents --all | claude_row "$id") || native_row=''
    if [[ -n $native_row ]]; then
      id=$(jq -r .sessionId <<<"$native_row")
      pid=$(jq -c '.pid // null' <<<"$native_row")
    fi
    printf '%s\n' "$launch" > "$log"
    rm -f -- "$last" "$exit_file"
    last=$(transcript_of "$id")
    exit_file=''  # Claude reports daemon status rather than a process exit code.
  else
    id=$(cat /proc/sys/kernel/random/uuid)
    rm -f -- "$exit_file" "$last"
    APE_SPAWNED_BY="$parent" run_group "$exit_file" codex exec -C "$wt" --color never -o "$last" -s "$sandbox" "${args[@]}" - \
      <<<"$rules"$'\n\n'"$spec" >"$log" 2>&1 9>&- &
    pid=$!
    birth=$(birth_time "$pid")
  fi
  if ! jq -n --arg topic "$topic" --arg runner "$runner" --arg id "$id" --argjson pid "$pid" --arg birth "$birth" \
    --arg wt "$wt" --arg started "$started" --arg log "$log" --arg last "$last" \
    --argjson issue "${issue:-null}" --arg exit_file "$exit_file" \
    '{topic:$topic, runner:$runner, id:$id, pid:$pid, birth:$birth, branch:$topic, worktree:$wt,
      started_at:$started, log:$log, last_message:($last | select(length>0) // null), issue:$issue,
      exit_file:($exit_file | select(length>0) // null)}' \
    > "$state_dir/run.tmp" || ! mv -T -- "$state_dir/run.tmp" "$state_dir/run.json"; then
    if [[ $runner == codex ]]; then
      stop_group "$pid" "$birth"
      wait "$pid" 2>/dev/null || true
    fi
    if [[ -f $state_dir/run.tmp ]]; then rm -f -- "$state_dir/run.tmp"; fi
    die "could not record worker in $state_dir/run.json"
  fi
  printf 'spawned %s · %s\n  runner %s  branch %s  worktree %s\n' "$topic" "$id" "$runner" "$topic" "$wt"
  if [[ $runner == claude ]]; then
    printf '  model %s  effort %s  permission-mode %s\n  watch: claude logs %s   open: claude attach %s\n' "$model" "$effort" "$mode" "$id" "$id"
  fi
  printf '  report: %s report %s\n' "$0" "$id"
}

lookup() {
  local files=("$state_root"/*/run.json)
  jq -sc --arg k "$1" 'map(select(.topic==$k))[0] // map(select(.id | startswith($k)))[0] // empty' "${files[@]}" </dev/null
}

inspect() {
  # Sets the fields shared by report, wait and status. Native Claude remains authoritative for --bg.
  local record=$1 key=$2 native=$3 exit_file
  row='' detail='' rc=0
  if [[ -n $record ]]; then
    read -r topic runner id < <(jq -r '[.topic,.runner,.id] | @tsv' <<<"$record")
    wt=$(jq -r .worktree <<<"$record")
  else
    runner=claude id=$key
  fi
  if [[ $runner == claude ]]; then
    row=$(claude_row "$id" <<<"$native")
    if [[ -n $row ]]; then
      topic=$(jq -r .name <<<"$row"); wt=$(jq -r .cwd <<<"$row"); id=$(jq -r .sessionId <<<"$row")
      detail=$(jq -r .status <<<"$row")
      case "$detail" in
        busy|running|starting) status=running ;;
        failed|error|crashed) status=failed; rc=1 ;;
        *) status=done ;;
      esac
    elif [[ -n $record && -z $native ]]; then
      status=unavailable detail="cannot query Claude" rc=1
    elif [[ -n $record ]]; then
      status=failed detail="session disappeared" rc=1
    else
      status=missing
    fi
  elif owned_codex "$record"; then
    status=running
  else
    exit_file=$(jq -r .exit_file <<<"$record")
    if [[ -s $exit_file ]]; then
      rc=$(cat -- "$exit_file")
      if [[ $rc == 0 ]]; then status=done; else status=failed detail="exit $rc"; fi
    else
      status=failed detail="worker disappeared" rc=1
    fi
  fi
}

wait_worker() {
  local key=$1 record native
  record=$(lookup "$key")
  if [[ $(jq -r .runner <<<"$record") == codex ]]; then
    while owned_codex "$record"; do sleep "${SPAWN_WAIT_INTERVAL:-1}"; done
  else
    while native=$(claude_agents --all 2>/dev/null); do
      inspect "$record" "$key" "$native"
      [[ $status == running ]] || break
      sleep 5
    done
  fi
  return 0
}

report() {
  local key=$1 record native='' last log message
  record=$(lookup "$key")
  if [[ $(jq -r .runner <<<"$record") != codex ]]; then native=$(claude_agents --all) || native=''; fi
  inspect "$record" "$key" "$native"
  [[ $status != missing ]] || die "no session '$key'"
  local kind=''
  if [[ -n $row ]]; then kind=$(jq -r '.kind // empty' <<<"$row"); fi
  printf '%s · %.8s · %s%s · %s%s · %s\n' "$topic" "$id" "$runner" "${kind:+ · $kind}" "$status" "${detail:+ ($detail)}" "$wt"
  last=$(jq -r '.last_message // empty' <<<"$record")
  if [[ $runner == claude ]]; then
    if [[ ! -f $last ]]; then last=$(transcript_of "$id"); fi
    if [[ -f $last ]]; then
      message=$(jq -rs '[.[] | select(.type=="assistant") | [.message.content[]? | select(.type=="text") | .text] |
        join("") | select(length>0)] | last // empty' "$last")
      if [[ -n $message ]]; then printf '%s\n' "$message"; return "$rc"; fi
    fi
  fi
  if [[ $runner == codex && -s $last ]]; then cat -- "$last"
  elif [[ -n $record ]]; then
    log=$(jq -r .log <<<"$record")
    tail -n 12 -- "$log"
  else echo '(no message yet)'; fi
  return "$rc"
}

list_status() {
  local native file record
  native=$(claude_agents --all) || native=''
  printf 'NAME\tRUNNER\tSTATUS\tBRANCH\tWORKTREE\n'
  for file in "$state_root"/*/run.json; do
    record=$(cat "$file"); inspect "$record" '' "$native"
    printf '%s\t%s\t%s\t%s\t%s\n' "$topic" "$runner" "$status" "$topic" "$wt"
  done
  # Include background workers from before run.json existed.
  while IFS= read -r record; do
    id=$(jq -r .sessionId <<<"$record"); inspect '' "$id" "$native"
    if [[ -d $wt && ! -f $state_root/$topic/run.json ]]; then
      printf '%s\tclaude\t%s\t%s\t%s\n' "$topic" "$status" "$topic" "$wt"
    fi
  done < <(jq -c --arg root "$trees/" '.[] | select(.kind=="background" and .cwd==($root+.name))' <<<"$native")
}

finish() {
  topic_paths
  lock_topic
  check_tree
  local dirty record='' live row='' id='' pid birth others
  dirty=$(git -C "$wt" status --porcelain --untracked-files=all)
  [[ -z $dirty || $force == --force ]] || die "dirty worktree $wt; commit the changes or pass --force to discard them"
  live=$(active_agents)
  if [[ -f $state_dir/run.json ]]; then record=$(cat "$state_dir/run.json"); fi
  if [[ -z $record || $(jq -r .runner <<<"$record") == claude ]]; then
    id=$topic
    if [[ -n $record ]]; then id=$(jq -r .id <<<"$record"); fi
    row=$(claude_row "$id" <<<"$live" | jq -c --arg wt "$wt" 'select(.cwd==$wt and .kind=="background")')
  fi
  id=$(jq -r .sessionId <<<"$row")
  if jq -e --arg w "$wt" --arg id "$id" 'any(.[]; .cwd==$w and .sessionId!=$id)' <<<"$live" >/dev/null; then
    die "another session is still in $wt"
  fi
  if [[ -n $record && $(jq -r .runner <<<"$record") == codex ]]; then
    read -r pid birth < <(jq -r '[.pid,.birth] | @tsv' <<<"$record")
    stop_group "$pid" "$birth"
  fi
  if [[ -n $id ]]; then claude stop "$id"; fi
  others=$(other_sessions)
  [[ -z $others ]] || die "another session is still in $wt (pids $others)"
  git -C "$main" worktree remove ${force:+"$force"} "$wt"
  rm -f -- "$state_dir"/{run.json,run.tmp,exit_code,exit_code.tmp,last_message.md,run.log}
  if [[ -d $state_dir ]]; then rmdir --ignore-fail-on-non-empty -- "$state_dir"; fi
  printf 'removed worktree %s; branch %s retained\n' "$wt" "$topic"
}

action=${1:-}
topic=${2:-}
brief='' issue='' model='' effort='' mode='' out='' sandbox=danger-full-access
case "$action" in
  defaults)
    (( $# == 1 )) || usage_error "usage: spawn.sh defaults"
    defaults
    printf 'model=%s\neffort=%s\npermission-mode=%s\n' "$model" "$effort" "$mode" ;;
  start|review)
    [[ -n $topic ]] || usage_error "usage: spawn.sh $action <topic-or-ref> [options]"
    shift 2
    if [[ $action == start ]]; then runner=claude base=ape-review; else runner=codex base=''; fi
    options "$@"
    if [[ $action == start ]]; then start; else
      source "$(dirname "${BASH_SOURCE[0]}")/review.sh"
      review "$topic"
    fi ;;
  report|wait)
    [[ $# == 2 && -n $topic ]] || usage_error "usage: spawn.sh $action <id|name>"
    if [[ $action == wait ]]; then wait_worker "$topic"; else report "$topic"; fi ;;
  status) (( $# == 1 )) || usage_error "usage: spawn.sh status"; list_status ;;
  finish)
    force=${3:-}
    [[ -n $topic && $# -le 3 && ( -z $force || $force == --force ) ]] || usage_error "usage: spawn.sh finish <topic> [--force]"
    finish ;;
  *) usage_error "usage: spawn.sh {defaults|start|report|wait|status|review|finish} (see SKILL.md)" ;;
esac
