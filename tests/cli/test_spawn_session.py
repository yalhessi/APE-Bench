"""Exercise the spawn-session CLI with real Git worktrees and offline vendor CLIs."""

import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPAWN = ROOT / ".claude" / "skills" / "spawn-session" / "spawn.sh"

pytestmark = pytest.mark.skipif(not (shutil.which("jq") and shutil.which("git")), reason="spawn.sh needs jq and git")


def run(args, cwd, **env):
    full = {"PATH": "/usr/bin:/bin", "HOME": str(cwd), **env}
    return subprocess.run(["bash", str(SPAWN), *args], cwd=cwd, env=full, capture_output=True, text=True, timeout=12)


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return tmp_path


def test_defaults_are_the_spawning_sessions_latest_model_effort_and_mode(repo):
    entries = [
        {"type": "user", "permissionMode": "default"},
        {"type": "assistant", "message": {"model": "claude-sonnet-5-5"}, "effort": "medium"},
        {"type": "user", "permissionMode": "bypassPermissions"},
        {"type": "assistant", "message": {"model": "claude-opus-5-5"}, "effort": "xhigh"},
        {"type": "assistant", "message": {"model": "<synthetic>"}},
    ]
    transcript = repo / "t.jsonl"
    transcript.write_text("".join(json.dumps(e) + "\n" for e in entries))
    out = run(["defaults"], repo, SPAWN_TRANSCRIPT=str(transcript))
    assert out.returncode == 0, out.stderr
    assert out.stdout.split() == ["model=claude-opus-5-5", "effort=xhigh", "permission-mode=bypassPermissions"]


REFUSALS = {
    "spawned sessions do not spawn": (["start", "t1", "--brief", "b.md"], {"APE_SPAWNED_BY": "abc"}, "do not spawn"),
    "topic is branch-safe": (["start", "Bad Topic", "--brief", "b.md"], {}, "branch-safe"),
    "the brief is a file": (["start", "t1"], {}, "--brief <file> is required"),
    "effort is one claude accepts": (
        ["start", "t1", "--brief", "b.md", "--model", "m", "--effort", "huge", "--permission-mode", "auto"], {}, "effort 'huge'"),
    "no transcript, no silent default": (["start", "t1", "--brief", "b.md"], {}, "cannot find this session's transcript"),
    "bypass needs the CLI's own disclaimer": (
        ["start", "t1", "--brief", "b.md", "--model", "m", "--effort", "high", "--permission-mode", "bypassPermissions"],
        {}, "disclaimer accepted once"),
}


def test_report_is_the_last_text_and_wait_returns_once_it_is_not_busy(repo):
    sid = "f1d15fff-0000-0000-0000-000000000000"
    bin_ = repo / "bin"
    bin_.mkdir()
    fake = bin_ / "claude"  # `claude agents --json [--all]`: one idle background session
    row = {"name": "probe", "sessionId": sid, "kind": "background", "status": "idle", "cwd": str(repo)}
    fake.write_text(f"#!/bin/sh\necho '{json.dumps([row])}'\n")
    fake.chmod(0o755)
    project = repo / ".claude" / "projects" / "-x"
    project.mkdir(parents=True)
    entries = [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Report: done."}]}},
    ]
    (project / f"{sid}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in entries))
    path = f"{bin_}:/usr/bin:/bin"
    out = run(["report", "probe"], repo, PATH=path)
    assert out.returncode == 0, out.stderr
    assert out.stdout.splitlines()[-1] == "Report: done." and "idle" in out.stdout
    # Observe the Claude poll interval, then make the session idle on the next poll.
    fake.write_text(fake.read_text().replace('"idle"', '"busy"'))
    sleep = bin_ / "sleep"
    sleep.write_text('#!/bin/sh\necho "$1" >> polls\nsed -i s/busy/idle/ bin/claude\n')
    sleep.chmod(0o755)
    for key in ("f1d15fff", "gone"):
        out = run(["wait", key], repo, PATH=path)
        assert (out.returncode, out.stdout, out.stderr) == (0, "", "")
    assert (repo / "polls").read_text().splitlines() == ["5"]


@pytest.mark.parametrize("args", [[], ["unknown"], ["wait"], ["report", "id", "extra"], ["start", "t", "--bad"]])
def test_usage_errors_exit_two(repo, args):
    assert run(args, repo).returncode == 2


@pytest.mark.parametrize("args,env,message", REFUSALS.values(), ids=REFUSALS.keys())
def test_refuses_before_anything_is_created(repo, args, env, message):
    (repo / "b.md").write_text("Thread: x.\n")
    out = run(args, repo, **env)
    assert out.returncode != 0 and message in out.stderr, out.stderr
    assert not (repo / ".claude" / "worktrees").exists()


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True,
                          env={"HOME": str(cwd.parent), "PATH": "/usr/bin:/bin"}).stdout.strip()


# The stubs record the actual process arguments, prompt, environment and cwd. All call records
# live outside the repository so validation of an empty or dirty worktree exercises real Git.
STUB = '''#!/usr/bin/python3
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

cli = Path(sys.argv[0]).name
args = sys.argv[1:]
calls = Path(os.environ["CALLS"])

def save(name, data):
    temp = calls / (name + ".tmp")
    temp.write_text(json.dumps(data))
    temp.replace(calls / name)

def value(flag):
    return args[args.index(flag) + 1]

if cli == "gh":
    save("gh", args)
    if os.getenv("GH_FAIL"):
        sys.exit("not authenticated")
    print(json.dumps({"number": 42, "title": "Define the gate", "labels": [{"name": "stage:infra"}],
                      "body": "Keep both axes independent."}))
elif cli == "claude" and args[0] == "agents":
    if os.getenv("DAEMON_DOWN"):
        sys.exit("Claude daemon unavailable")
    rows = calls / "agents.json"
    print(rows.read_text() if rows.exists() else "[]")
elif cli == "claude" and args[0] == "stop":
    save("stop", args[1])
    save("agents.json", [])
elif cli == "claude" and "--bg" in args:
    sid = "ab12cd34-0000-0000-0000-000000000000"
    save("worker", {"args": args, "cwd": os.getcwd(), "parent": os.getenv("APE_SPAWNED_BY")})
    save("agents.json", [{"name": value("-n"), "sessionId": sid, "kind": "background",
                          "status": "idle", "cwd": os.getcwd()}])
    project = Path.home() / ".claude/projects/temp"
    project.mkdir(parents=True, exist_ok=True)
    (project / (sid + ".jsonl")).write_text(json.dumps({"type": "assistant", "message":
        {"content": [{"type": "text", "text": "Claude finished"}]}}))
    print("backgrounded · " + sid[:8] + " · " + value("-n"))
elif "--ephemeral" in args or (cli == "claude" and "-p" in args):
    prompt = sys.stdin.read()
    axis = "standards" if "Standards reviewer" in prompt.splitlines()[0] else "spec"
    save(axis, {"args": args, "prompt": prompt, "pid": os.getpid(), "cwd": os.getcwd(), "sample": Path("sample").read_text(),
                "head": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()})
    if os.getenv("HOLD_REVIEW"):
        time.sleep(15)
    if os.getenv("BARRIER"):
        peer = calls / ("spec" if axis == "standards" else "standards")
        deadline = time.monotonic() + 4
        while not peer.exists():
            if time.monotonic() > deadline:
                sys.exit("review axes did not overlap")
            time.sleep(0.02)
    print("runner diagnostic", file=sys.stderr)
    if os.getenv("FAIL_AXIS") == axis:
        sys.exit(9)
    message = axis.title() + " finding\\n"
    if cli == "claude":
        print(message, end="")
    else:
        Path(value("-o")).write_text(message)
elif cli == "codex" and args[0] == "exec" and "--ephemeral" not in args:
    prompt = sys.stdin.read()
    save("worker", {"args": args, "prompt": prompt, "cwd": os.getcwd(), "parent": os.getenv("APE_SPAWNED_BY")})
    if os.getenv("LEAVE_CHILD"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        save("child", subprocess.Popen(["sleep", "30"]).pid)
    if os.getenv("BLOCK"):
        child = subprocess.Popen(["sleep", "30"])
        save("child", child.pid)
        deadline = time.monotonic() + 10
        while not (calls / "release").exists():
            if time.monotonic() > deadline:
                sys.exit("test did not release worker")
            time.sleep(0.02)
        child.terminate()
        child.wait()
    if os.getenv("FAIL"):
        print("worker diagnostic", flush=True)
        sys.exit(7)
    Path(value("-o")).write_text("Codex finished\\n")
else:
    sys.exit("unexpected CLI: " + repr(args))
'''


@pytest.fixture
def project(tmp_path):
    repo = tmp_path / "project with spaces"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "ape-review")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.org")
    hooks = repo / ".claude/hooks"
    hooks.mkdir(parents=True)
    (hooks / "lib.sh").write_text('sessions_sharing_tree() { echo "${OTHER_SESSIONS:-}"; }\n')
    shutil.copy2(ROOT / ".claude/worktree-setup.sh", repo / ".claude")
    shutil.copy2(ROOT / ".gitignore", repo)
    (repo / "sample").write_text("baseline\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "baseline")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for cli in ("claude", "codex", "gh"):
        path = bin_dir / cli
        path.write_text(STUB)
        path.chmod(0o755)
    (tmp_path / "calls").mkdir()
    (tmp_path / "brief").write_text("Build the selection gate.\n")
    return repo


def spawn(repo, *args, ok=True, **env):
    result = run(args, repo, PATH=f"{repo.parent / 'bin'}:/usr/bin:/bin",
                 HOME=str(repo.parent), CALLS=str(repo.parent / "calls"), **env)
    assert (result.returncode == 0) == ok, (result.stdout, result.stderr)
    return result


def call(repo, name):
    return json.loads((repo.parent / "calls" / name).read_text())


def wait_for(path):
    deadline = time.monotonic() + 5
    while not path.exists():
        assert time.monotonic() < deadline, path
        time.sleep(0.02)


def test_bash_syntax():
    for script in (SPAWN, SPAWN.with_name("review.sh")):
        subprocess.run(["bash", "-n", script], check=True)


def test_codex_lifecycle(project):
    brief = project.parent / "brief"
    args = ["start", "worker", "--runner", "codex", "--brief", brief]
    result = spawn(project, *args, "--effort", "high", "--model", "m", "--sandbox", "workspace-write",
                   BLOCK="1", CODEX_THREAD_ID="parent")
    trees = project / ".claude/worktrees"
    wt = trees / "worker"
    state = trees / ".spawn-state/worker"
    meta = json.loads((state / "run.json").read_text())
    assert meta["id"] in result.stdout and meta["pid"] > 0 and meta["started_at"]
    assert (meta["topic"], meta["branch"], meta["runner"], meta["worktree"]) == ("worker", "worker", "codex", str(wt))
    wait_for(project.parent / "calls/child")
    worker = call(project, "worker")
    assert worker["cwd"] == str(wt) and worker["parent"] == "parent"
    assert brief.read_text().strip() in worker["prompt"]
    assert worker["args"] == ["exec", "-C", str(wt), "--color", "never", "-o", str(state / "last_message.md"),
                              "-s", "workspace-write", "--model", "m", "-c", 'model_reasoning_effort="high"', "-"]
    assert "worker\tcodex\trunning" in spawn(project, "status").stdout
    assert "already working" in spawn(project, *args, ok=False).stderr
    (project.parent / "calls/release").touch()
    waited = spawn(project, "wait", meta["id"][:8], SPAWN_WAIT_INTERVAL="0.02")
    assert waited.stdout == waited.stderr == ""
    report = spawn(project, "report", "worker").stdout
    assert "done" in report and "Codex finished" in report
    assert f"worker\tcodex\tdone\tworker\t{wt}" in spawn(project, "status").stdout
    assert Path(meta["exit_file"]).read_text().strip() == "0"
    (wt / "unsaved").write_text("keep me")
    assert "dirty" in spawn(project, "finish", "worker", ok=False).stderr and (wt / "unsaved").is_file()
    spawn(project, "finish", "worker", "--force")
    assert not wt.exists() and not state.exists() and str(wt) not in git(project, "worktree", "list")
    assert git(project, "rev-parse", "worker") == git(project, "rev-parse", "ape-review")


@pytest.mark.parametrize("with_brief", [False, True])
def test_issue_worker(project, with_brief):
    extra = ["--brief", project.parent / "brief"] if with_brief else []
    spawn(project, "start", "ticket", "--runner", "codex", "--issue", "42", *extra, APE_GH_REPO="fork/repo")
    spawn(project, "wait", "ticket")
    assert call(project, "gh") == ["issue", "view", "42", "--repo", "fork/repo", "--json", "number,title,body,labels"]
    worker = call(project, "worker")
    assert all(s in worker["prompt"] for s in ("Define the gate", "stage:infra", "Keep both axes independent.", "Refs #42"))
    assert ("Build the selection gate." in worker["prompt"]) == with_brief
    assert "danger-full-access" in worker["args"] and "--model" not in worker["args"] and "-c" not in worker["args"]
    meta = json.loads((project / ".claude/worktrees/.spawn-state/ticket/run.json").read_text())
    assert meta["issue"] == 42
    spawn(project, "finish", "ticket")


def test_claude_worker_keeps_native_session_and_topic_branch(project):
    git(project, "branch", "existing")
    spawn(project, "start", "existing", "--brief", project.parent / "brief", "--model", "m", "--effort", "medium",
          "--permission-mode", "auto", CLAUDE_CODE_SESSION_ID="parent")
    worker = call(project, "worker")
    assert worker["parent"] == "parent"
    assert json.loads(worker["args"][worker["args"].index("--settings") + 1])["env"]["APE_SPAWNED_BY"] == "parent"
    assert spawn(project, "wait", "ab12cd34").stdout == ""
    meta = json.loads((project / ".claude/worktrees/.spawn-state/existing/run.json").read_text())
    assert Path(meta["last_message"]).is_file() and meta["exit_file"] is None
    report = spawn(project, "report", "existing").stdout
    assert "idle" in report and "Claude finished" in report
    assert "existing\tclaude\tdone" in spawn(project, "status").stdout
    assert "live session" in spawn(project, "start", "existing", "--runner", "codex", "--issue", "42", ok=False).stderr
    spawn(project, "finish", "existing")
    assert call(project, "stop").startswith("ab12cd34") and git(project, "branch", "--list", "existing")


def test_worker_failures_and_nesting(project):
    args = ["start", "worker", "--runner", "codex", "--issue", "42"]
    assert "do not spawn" in spawn(project, *args, APE_SPAWNED_BY="child", ok=False).stderr
    without_gh = project.parent / "without-gh"
    without_gh.mkdir()
    for tool in ("bash", "git", "dirname", "jq"):
        (without_gh / tool).symlink_to(shutil.which(tool))
    missing = run(args, project, PATH=str(without_gh))
    assert missing.returncode != 0 and "needs gh" in missing.stderr
    assert "authentication" in spawn(project, *args, GH_FAIL="1", ok=False).stderr
    assert not (project / ".claude/worktrees").exists()
    spawn(project, *args, FAIL="1")
    waited = spawn(project, "wait", "worker")
    assert waited.stdout == waited.stderr == ""
    # Reporting must follow the recorded artifact paths after the files move.
    path = project / ".claude/worktrees/.spawn-state/worker/run.json"
    meta = json.loads(path.read_text())
    for field in ("exit_file", "log"):
        artifact = Path(meta[field])
        meta[field] = str(artifact.rename(project.parent / artifact.name))
    path.write_text(json.dumps(meta))
    result = spawn(project, "report", "worker", ok=False)
    assert result.returncode == 7 and "failed (exit 7)" in result.stdout and "worker diagnostic" in result.stdout
    assert "worker\tcodex\tfailed" in spawn(project, "status").stdout
    spawn(project, "finish", "worker")


def test_failed_metadata_write_reaps_started_codex_group(project):
    # Delay the failed rename until the worker has created its own child.
    mv = project.parent / "bin/mv"
    mv.write_text("""#!/bin/sh
case "$*" in
  */run.json)
    while [ ! -f "$CALLS/child" ]; do sleep 0.02; done
    ps -o pgid= -p "$(cat "$CALLS/child")" > "$CALLS/pgid"
    exit 1 ;;
esac
exec /bin/mv "$@"
""")
    mv.chmod(0o755)
    result = spawn(project, "start", "c", "--runner", "codex", "--brief", project.parent / "brief",
                   BLOCK="1", ok=False)
    assert "could not record worker" in result.stderr
    assert not (project / ".claude/worktrees/.spawn-state/c/run.json").exists()
    assert not Path(f"/proc/{call(project, 'pgid')}").exists()
    child_stat = Path(f"/proc/{call(project, 'child')}/stat")
    assert not child_stat.exists() or child_stat.read_text().split()[2] == "Z"


def test_codex_reuses_an_unoccupied_worktree_even_if_claude_is_offline(project):
    wt = project / ".claude/worktrees/existing"
    git(project, "worktree", "add", "-qb", "existing", str(wt))
    args = ["start", "existing", "--runner", "codex", "--brief", project.parent / "brief"]
    denied = spawn(project, *args, OTHER_SESSIONS="123", DAEMON_DOWN="1", ok=False)
    assert "pids 123" in denied.stderr
    spawn(project, *args, DAEMON_DOWN="1")
    spawn(project, "wait", "existing", DAEMON_DOWN="1")
    assert "existing\tcodex\tdone" in spawn(project, "status", DAEMON_DOWN="1").stdout
    spawn(project, "finish", "existing", DAEMON_DOWN="1")
    assert not wt.exists()


def test_finish_stops_a_running_process_tree_and_preserves_uncommitted_work(project):
    start = ["start", "c", "--runner", "codex", "--brief", project.parent / "brief"]
    spawn(project, *start, BLOCK="1")
    calls = project.parent / "calls"
    wait_for(calls / "child")
    wt = project / ".claude/worktrees/c"
    (wt / "sample").write_text("edited\n")
    assert "dirty" in spawn(project, "finish", "c", ok=False).stderr
    assert "running" in spawn(project, "report", "c").stdout
    git(wt, "commit", "-qam", "save work")
    saved = git(wt, "rev-parse", "HEAD")
    spawn(project, "finish", "c")
    child_stat = Path(f"/proc/{call(project, 'child')}/stat")
    assert not child_stat.exists() or child_stat.read_text().split()[2] == "Z"
    assert not wt.exists() and git(project, "rev-parse", "c") == saved
    spawn(project, *start)
    spawn(project, "wait", "c")
    assert git(wt, "rev-parse", "HEAD") == saved
    spawn(project, "finish", "c")


def test_completed_worker_reaps_children_and_finish_ignores_a_recycled_pid(project):
    spawn(project, "start", "c", "--runner", "codex", "--brief", project.parent / "brief", LEAVE_CHILD="1")
    spawn(project, "wait", "c")
    child_stat = Path(f"/proc/{call(project, 'child')}/stat")
    assert not child_stat.exists() or child_stat.read_text().split()[2] == "Z"
    path = project / ".claude/worktrees/.spawn-state/c/run.json"
    with subprocess.Popen(["sleep", "15"], start_new_session=True) as unrelated:
        try:
            meta = json.loads(path.read_text())
            path.write_text(json.dumps({**meta, "pid": unrelated.pid, "birth": "stale"}))
            spawn(project, "finish", "c")
            assert unrelated.poll() is None
        finally:
            unrelated.terminate()


def committed_topic(project):
    git(project, "switch", "-qc", "topic/review")
    (project / "sample").write_text("feature implementation\n")
    git(project, "commit", "-qam", "implement gate")
    tip = git(project, "rev-parse", "HEAD")
    git(project, "switch", "-q", "ape-review")
    return tip


@pytest.mark.parametrize("runner", ["codex", "claude"])
def test_review_both_axes_in_parallel_at_branch_tip(project, runner):
    tip = committed_topic(project)
    (project / "base-only").write_text("later baseline work\n")
    git(project, "add", "base-only")
    git(project, "commit", "-qm", "advance the base independently")
    (project / "sample").write_text("unrelated work in the caller\n")
    before = git(project, "worktree", "list", "--porcelain")
    out = project.parent / "review output"
    options = ["--sandbox", "read-only"] if runner == "codex" else []
    result = spawn(project, "review", "topic/review", "--base", "ape-review", "--runner", runner,
                   "--brief", project.parent / "brief", "--out", out, "--model", "m", "--effort", "high",
                   *options, BARRIER="1")
    assert git(project, "worktree", "list", "--porcelain") == before
    assert result.stdout == (out / "report.md").read_text()
    assert result.stdout.split() == ["##", "Standards", "Standards", "finding", "##", "Spec", "Spec", "finding"]
    for axis in ("standards", "spec"):
        record = call(project, axis)
        args = record["args"]
        assert record["head"] == tip and record["sample"] == "feature implementation\n"
        assert "+feature implementation" in record["prompt"]
        assert "base-only" not in record["prompt"] and "unrelated work" not in record["prompt"]
        assert "read-only" in record["prompt"] and "under 400 words" in record["prompt"]
        assert args[args.index("--model") + 1] == "m"
        if runner == "codex":
            assert args[:4] == ["exec", "--ephemeral", "-s", "read-only"] and args[-1] == "-"
            assert args[args.index("-C") + 1] == record["cwd"]
            assert args[args.index("-o") + 1] == str(out / f"{axis}.md")
            assert args[args.index("-c") + 1] == 'model_reasoning_effort="high"'
        else:
            assert args[:3] == ["-p", "--permission-mode", "dontAsk"]
            assert set(args[args.index("--tools") + 1].split(",")) == {"Read", "Glob", "Grep"}
            assert "--no-session-persistence" in args and args[args.index("--effort") + 1] == "high"
        assert (out / f"{axis}.md").read_text() == f"{axis.title()} finding\n"
        assert "runner diagnostic" in (out / f"{axis}.log").read_text()
    standards = call(project, "standards")["prompt"]
    assert all(source in standards for source in ("CODING_STANDARDS.md", "AGENTS.md",
                                                  "tests/ape_review/test_isolation_and_lints.py"))
    assert all(smell in standards for smell in ("Mysterious Name", "Duplicated Code", "Feature Envy", "Data Clumps",
                                                "Primitive Obsession", "Repeated Switches", "Shotgun Surgery",
                                                "Divergent Change", "Speculative Generality", "Message Chains",
                                                "Middle Man", "Refused Bequest"))
    assert "Build the selection gate." in call(project, "spec")["prompt"] and "Build the selection gate." not in standards


@pytest.mark.parametrize("runner", ["codex", "claude"])
def test_review_refuses_bad_refs_and_empty_diff_before_dispatch(project, runner):
    for branch, base, message in (("missing", "ape-review", "unknown review ref"), ("ape-review", "bad", "unknown base ref"),
                                  ("ape-review", "ape-review", "empty diff")):
        result = spawn(project, "review", branch, "--runner", runner, "--base", base, "--issue", "42", ok=False)
        assert message in result.stderr
    assert not list((project.parent / "calls").iterdir())


@pytest.mark.parametrize("runner", ["codex", "claude"])
def test_untracked_only_review_skips_spec(project, runner):
    (project / "new file").write_text("untracked implementation\n")
    result = spawn(project, "review", "HEAD", "--runner", runner)
    assert result.stdout.endswith("## Spec\n\nNo spec provided\n")
    assert not (project.parent / "calls/spec").exists()
    raw_dir, = (project / ".claude/worktrees/.spawn-state/reviews").iterdir()
    assert raw_dir.name.startswith("HEAD-") and (raw_dir / "standards.md").is_file()
    standards = call(project, "standards")
    assert standards["cwd"] == str(project) and "with ape-review (" in standards["prompt"]
    assert "+untracked implementation" in standards["prompt"]
    if runner == "codex":
        assert "danger-full-access" in standards["args"]


@pytest.mark.parametrize("failed", ["standards", "spec"])
def test_review_issue_and_axis_failure(project, failed):
    git(project, "branch", "-m", "ape-review", "develop")
    (project / "sample").write_text("staged line\n")
    git(project, "add", "sample")
    with (project / "sample").open("a") as stream:
        stream.write("working tree line\n")
    result = spawn(project, "review", "HEAD", "--issue", "42", FAIL_AXIS=failed, BARRIER="1", ok=False)
    assert result.returncode == 9 and f"{failed.title()} failed (exit 9)" in result.stderr
    peer = "Spec" if failed == "standards" else "Standards"
    assert f"{peer} finding" in result.stdout and "## Spec" in result.stdout and "## Standards" in result.stdout
    spec = call(project, "spec")["prompt"]
    assert "stage:infra" in spec and "Keep both axes independent." in spec
    assert "+staged line" in spec and "+working tree line" in spec and "with develop (" in spec
    assert call(project, "gh") == ["issue", "view", "42", "--repo", "yalhessi/APE-Bench", "--json", "number,title,body,labels"]


def test_interrupted_review_reaps_both_axes_and_removes_its_detached_worktree(project):
    committed_topic(project)
    before = git(project, "worktree", "list", "--porcelain")
    calls = project.parent / "calls"
    env = {"HOME": str(project.parent), "PATH": f"{project.parent / 'bin'}:/usr/bin:/bin",
           "CALLS": str(calls), "HOLD_REVIEW": "1"}
    with subprocess.Popen(["bash", SPAWN, "review", "topic/review", "--brief", project.parent / "brief"],
                          cwd=project, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            for axis in ("standards", "spec"):
                wait_for(calls / axis)
        finally:
            process.terminate()
            process.communicate(timeout=5)
        assert process.returncode == 143
    assert git(project, "worktree", "list", "--porcelain") == before
    for axis in ("standards", "spec"):
        assert not Path(f"/proc/{call(project, axis)['pid']}").exists()
