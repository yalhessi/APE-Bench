"""A `LeanVerifier` answered by persistent `lake serve` processes, one per reviewed workspace.

A cold check (`ColdLeanVerifier`) is a fresh `lake env lean` that loads the whole import closure
and elaborates the file from line 1. Here one Lean server per workspace holds a few documents;
an edit is a full-text `didChange`, and Lean re-elaborates only what follows the first changed
command. Measured design and every rule below: `docs/todo/lean-persistent-checker.md`, probe
`results/pr_review_v5/probes/lean-build-2026-10-03/`.

Rules, each guarding a wrong answer that would otherwise look like a right one:

* **Completion is exact.** A check waits on Lean's `textDocument/waitForDiagnostics` for the
  document version it sent, then for the diagnostics Lean stamped with that version. A late
  answer for an earlier version is never read as this one's.
* **Documents keep the workspace's own path** (`workspace_root / rel_path`). An unchanged file
  of a reviewed workspace is a symlink into the base; resolving it would elaborate the base.
* **Routing is sound.** An import-header edit goes to the cold path. A proof-only,
  comment-only, or unreferenced statement edit is checked on the file cut after the edited
  declaration (nothing after it can change); anything else on the whole file. `#print axioms`
  is appended for the edited declarations exactly as the cold path does.
* **Every check sends the full text** computed from the unedited file on disk, so no earlier
  edit, from this session or another sharing the server, can leak into a later answer.
* **Blocking I/O runs in threads**; a document is used by one check at a time.
* **Failures are reported, not guessed.** A server that dies, or a document whose imports it
  cannot load, falls back to the cold path for that call; a check that exceeds the timeout
  is a `timeout`, and its server is torn down.

`LeanServerPool` bounds the processes: at most `max_servers` servers (LRU, idle ones only),
each at most `max_documents` documents, idle servers closed after `idle_seconds`, every
process group killed by `close_all()` (also at exit and on SIGTERM).
"""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import re
import signal
import subprocess
import threading
import time
import urllib.parse
import weakref
from collections import OrderedDict
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ape_review import verifier as cold_verifier
from ape_review.protocols import ClientCompareResult, VerifyResult
from ape_review.verifier import (
    _HEADER_ITEM_RE,
    TIMEOUT_EXIT_CODE,
    ColdLeanVerifier,
    Diagnostics,
    EditRequestError,
    Message,
    edit_result,
    parse_imports,
    prepare_edit,
    settle_axiom_checks,
    snippet_result,
    with_axiom_checks,
)

# --- JSON-RPC over a `lake serve` process ---------------------------------------------------


class LeanServerError(RuntimeError):
    """The server could not answer; the caller falls back to the cold path."""


class LeanServerDied(LeanServerError):
    """The server process exited (or never initialised)."""


class LeanServerTimeout(LeanServerError):
    """No answer within the deadline; the server's state is unknown and it is torn down."""


class DocumentUnusable(LeanServerError):
    """Lean answered, but not about the code: a crashed file worker or unloadable imports."""


class ImportsUnusable(DocumentUnusable):
    """The server cannot load this document's imports; the cold path answers it from now on."""


class NoServer(LeanServerError):
    """The pool has no server for this workspace now (full, or the server would not start)."""


SEVERITIES = {1: "error", 2: "warning", 3: "information", 4: "hint"}
#: Messages the server emits instead of elaborating; such an answer says nothing about the code.
_CRASHED_RE = re.compile(r"Server process for .* crashed|file worker .*crashed", re.I)
#: ... and those that will recur for every text under this header: the document goes cold for good.
_IMPORTS_RE = re.compile(r"Imports are out of date|`lake setup-file` failed|could not resolve import"
                         r"|Lake.*setup.*failed|unknown module prefix|object file .* does not exist", re.I)
#: How long the stamped diagnostics may lag Lean's completion response.
STAMP_GRACE_SECONDS = 30.0


def file_uri(path: Path) -> str:
    """The `file://` URI of `path` as given: not resolved, so a symlinked file keeps its own path.

    Unquoted, as Lean and leanclient write them (`+` in a workspace key stays `+`)."""

    return "file://" + str(path)


def _same_uri(a: str, b: str) -> bool:
    return urllib.parse.unquote(a) == urllib.parse.unquote(b)


DEFAULT_COMMAND = ("lake", "serve", "--", "-Dserver.reportDelayMs=0")


class LspConnection:
    """One language-server process in its own process group, spoken to over stdio.

    Thread-safe: requests from several threads are matched to responses by id; diagnostics are
    stored per URI with the version Lean stamped on them.
    """

    def __init__(self, cwd: Path, *, command: Sequence[str] = DEFAULT_COMMAND,
                 env: dict[str, str] | None = None, init_timeout: float = 120.0):
        self.cwd = Path(cwd)
        self.process = subprocess.Popen(
            list(command), cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=env, start_new_session=True)
        self.pid = self.process.pid
        self._write_lock = threading.Lock()
        self._cond = threading.Condition()
        self._next_id = 0
        self._responses: dict[int, dict] = {}
        self._published: dict[str, tuple[int | None, list[dict]]] = {}
        self._closed = False
        self.dead = False
        self._reader = threading.Thread(target=self._read_loop, name=f"lean-lsp-{self.pid}", daemon=True)
        self._reader.start()
        try:
            self.request("initialize", {
                "processId": os.getpid(), "rootUri": file_uri(self.cwd), "capabilities": {},
                "initializationOptions": {"hasWidgets": False}}, timeout=init_timeout)
            self.notify("initialized", {})
        except BaseException:
            self.close()
            raise

    # wire ------------------------------------------------------------------------------

    def _send(self, message: dict) -> None:
        body = json.dumps(message, ensure_ascii=False).encode("utf-8")
        with self._write_lock:
            if self.dead or self.process.stdin is None:
                raise LeanServerDied("the Lean server has exited")
            try:
                self.process.stdin.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
                self.process.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                self._mark_dead()
                raise LeanServerDied(f"the Lean server has exited ({exc})") from exc

    def _read_message(self, stream) -> dict | None:
        length = None
        while True:
            line = stream.readline()
            if not line:
                return None
            line = line.strip()
            if not line:
                break
            name, _, value = line.decode("ascii", "replace").partition(":")
            if name.strip().lower() == "content-length":
                length = int(value.strip())
        if length is None:
            return None
        body = stream.read(length)
        if len(body) < length:
            return None
        return json.loads(body)

    def _read_loop(self) -> None:
        stream = self.process.stdout
        try:
            while True:
                message = self._read_message(stream)
                if message is None:
                    break
                self._dispatch(message)
        except (OSError, ValueError):
            pass
        finally:
            self._mark_dead()

    def _dispatch(self, message: dict) -> None:
        method = message.get("method")
        if method is None and "id" in message:
            with self._cond:
                self._responses[message["id"]] = message
                self._cond.notify_all()
        elif method is not None and "id" in message:
            # A server-to-client request (registerCapability, ...): accept it with no result.
            try:
                self._send({"jsonrpc": "2.0", "id": message["id"], "result": None})
            except LeanServerDied:
                pass
        elif method == "textDocument/publishDiagnostics":
            params = message.get("params") or {}
            uri = urllib.parse.unquote(str(params.get("uri", "")))
            with self._cond:
                self._published[uri] = (params.get("version"), list(params.get("diagnostics") or []))
                self._cond.notify_all()

    def _mark_dead(self) -> None:
        with self._cond:
            self.dead = True
            self._cond.notify_all()

    # requests --------------------------------------------------------------------------

    def notify(self, method: str, params: dict) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method: str, params: dict, *, timeout: float) -> Any:
        with self._cond:
            request_id = self._next_id
            self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        with self._cond:
            while request_id not in self._responses:
                if self.dead:
                    raise LeanServerDied(f"the Lean server exited during {method}")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LeanServerTimeout(f"{method} had no answer within {timeout:.0f}s")
                self._cond.wait(remaining)
            response = self._responses.pop(request_id)
        if "error" in response:
            raise DocumentUnusable(f"{method} failed: {response['error']}")
        return response.get("result")

    def wait_published(self, uri: str, version: int, *, timeout: float) -> list[dict]:
        """The diagnostics Lean stamped with exactly `version` of `uri`."""

        key = urllib.parse.unquote(uri)
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                stamped, diagnostics = self._published.get(key, (None, []))
                if stamped == version:
                    return diagnostics
                if stamped is not None and stamped > version:
                    raise DocumentUnusable(f"diagnostics for {uri} skipped from version {version} to {stamped}")
                if self.dead:
                    raise LeanServerDied("the Lean server exited while waiting for diagnostics")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LeanServerTimeout(f"no diagnostics stamped with version {version} of {uri}")
                self._cond.wait(remaining)

    def forget(self, uri: str) -> None:
        with self._cond:
            self._published.pop(urllib.parse.unquote(uri), None)

    # lifetime --------------------------------------------------------------------------

    def alive(self) -> bool:
        return not self.dead and self.process.poll() is None

    def close(self) -> None:
        """Kill the server's whole tree (lake, the Lean watchdog, every file worker); idempotent.

        File workers may run in their own process group, and may be spawning children as we
        look, so the tree is frozen (SIGSTOP) and re-collected until no new process appears,
        then every member and the group are killed."""

        if self._closed:
            return
        self._closed = True
        tree = _freeze_tree(self.pid)
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        for pid in tree:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        self._reader.join(timeout=5)
        for stream in (self.process.stdin, self.process.stdout):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        self._mark_dead()


def _freeze_tree(root: int, rounds: int = 10) -> set[int]:
    """Stop `root` and its descendants until the set stops growing; their pids (root included)."""

    try:
        import psutil
    except ImportError:  # the group kill remains
        return {root}
    frozen: set[int] = set()
    for _ in range(rounds):
        try:
            members = {root, *(child.pid for child in psutil.Process(root).children(recursive=True))}
        except psutil.NoSuchProcess:
            members = {root}
        for pid in members - frozen:
            try:
                os.kill(pid, signal.SIGSTOP)
            except (ProcessLookupError, PermissionError):
                pass
        if members <= frozen:
            break
        frozen |= members
    return frozen


def to_diagnostics(raw: Sequence[dict]) -> Diagnostics:
    """LSP diagnostics as the cold path's `Diagnostics`: 1-indexed lines, `--json` severities."""

    messages = tuple(
        Message(SEVERITIES.get(item.get("severity", 1), "error"), str(item.get("message", "")).strip(),
                ((item.get("range") or {}).get("start") or {}).get("line", -1) + 1 or None)
        for item in raw)
    return Diagnostics(1 if any(m.severity == "error" for m in messages) else 0, messages)


# --- one workspace's server and its documents -----------------------------------------------


@dataclass
class _Document:
    uri: str
    version: int
    text: str
    diagnostics: Diagnostics | None = None
    busy: bool = False
    last_used: float = field(default_factory=time.monotonic)


class NoDocumentRoom(LeanServerError):
    """Every open document is in use; the call goes cold rather than exceed the cap."""


class LeanServer:
    """A Lean server on one workspace, holding at most `max_documents` open documents (LRU).

    `check(path, text)` brings the document at `path` to exactly `text` (opening it, or one
    full-text `didChange` to a new version) and returns the diagnostics Lean stamped with that
    version. A document is checked by one caller at a time; callers serialize per document.
    """

    def __init__(self, workspace_root: Path, *, max_documents: int = 2,
                 connect: Callable[[Path], LspConnection] = LspConnection):
        self.workspace_root = Path(workspace_root)
        self.max_documents = max(1, int(max_documents))
        self.connection = connect(self.workspace_root)
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._docs: OrderedDict[str, _Document] = OrderedDict()
        self._versions: dict[str, int] = {}

    @property
    def pid(self) -> int:
        return self.connection.pid

    def alive(self) -> bool:
        return self.connection.alive()

    def open_documents(self) -> list[str]:
        with self._lock:
            return list(self._docs)

    def _make_room(self) -> None:
        while len(self._docs) >= self.max_documents:
            victim = next((uri for uri, doc in self._docs.items() if not doc.busy), None)
            if victim is None:
                raise NoDocumentRoom(f"all {self.max_documents} documents are in use")
            self._close_locked(victim)

    def _close_locked(self, uri: str) -> None:
        self._docs.pop(uri, None)
        self.connection.forget(uri)
        try:
            self.connection.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        except LeanServerDied:
            pass

    def close_document(self, path_or_uri: Path | str) -> None:
        uri = path_or_uri if isinstance(path_or_uri, str) else file_uri(path_or_uri)
        with self._lock:
            self._close_locked(uri)

    def check(self, path: Path, text: str, *, timeout: float) -> Diagnostics:
        uri = file_uri(path)
        with self._idle:
            # Callers serialize per document; a check abandoned by a cancelled caller may still be
            # running in its thread, so wait for it rather than send a second version under it.
            if not self._idle.wait_for(lambda: not getattr(self._docs.get(uri), "busy", False), timeout):
                raise LeanServerTimeout(f"{uri} stayed busy for {timeout:.0f}s")
            doc = self._docs.get(uri)
            if doc is not None and doc.text == text and doc.diagnostics is not None:
                doc.last_used = time.monotonic()
                self._docs.move_to_end(uri)
                return doc.diagnostics
            version = self._versions[uri] = self._versions.get(uri, 0) + 1
            if doc is None:
                self._make_room()
                doc = self._docs[uri] = _Document(uri, version, text)
                self.connection.notify("textDocument/didOpen", {
                    "textDocument": {"uri": uri, "languageId": "lean", "version": version, "text": text},
                    "dependencyBuildMode": "never"})
            else:
                doc.version, doc.text, doc.diagnostics = version, text, None
                self.connection.notify("textDocument/didChange", {
                    "textDocument": {"uri": uri, "version": version}, "contentChanges": [{"text": text}]})
            self._docs.move_to_end(uri)
            doc.busy = True
        try:
            deadline = time.monotonic() + timeout
            self.connection.request("textDocument/waitForDiagnostics",
                                    {"uri": uri, "version": version}, timeout=timeout)
            try:
                raw = self.connection.wait_published(
                    uri, version, timeout=max(1.0, min(STAMP_GRACE_SECONDS, deadline - time.monotonic())))
            except LeanServerTimeout as exc:  # Lean said done but stamped nothing: not the code's answer
                raise DocumentUnusable(str(exc)) from exc
            diagnostics = to_diagnostics(raw)
            for message in diagnostics.messages:
                if message.severity == "error" and _IMPORTS_RE.search(message.text) and (message.line or 1) <= 1 + \
                        text.count("\n", 0, _header_end(text)):
                    raise ImportsUnusable(message.text[:300])
                if _CRASHED_RE.search(message.text):
                    raise DocumentUnusable(message.text[:300])
        except BaseException:
            with self._idle:
                doc.busy = False
                self._close_locked(uri)
                self._idle.notify_all()
            raise
        with self._idle:
            doc.busy = False
            doc.last_used = time.monotonic()
            if doc.version == version:
                doc.diagnostics = diagnostics
            self._idle.notify_all()
        return diagnostics

    def close(self) -> None:
        self.connection.close()


# --- the pool -----------------------------------------------------------------------------------


@dataclass
class _Entry:
    key: str
    ready: threading.Event = field(default_factory=threading.Event)
    server: LeanServer | None = None
    in_use: int = 0
    last_used: float = field(default_factory=time.monotonic)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


_POOLS: weakref.WeakSet[LeanServerPool] = weakref.WeakSet()
_SIGNALS_INSTALLED = False


def close_all_pools() -> None:
    for pool in list(_POOLS):
        pool.close_all()


atexit.register(close_all_pools)


def _install_signal_cleanup() -> None:
    """On SIGTERM/SIGHUP, close every pool, then die of the signal as before (main thread only,
    and only where the process still has the default handler)."""

    global _SIGNALS_INSTALLED
    if _SIGNALS_INSTALLED or threading.current_thread() is not threading.main_thread():
        return
    _SIGNALS_INSTALLED = True

    def handler(signum, _frame):
        close_all_pools()
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    for signum in (signal.SIGTERM, signal.SIGHUP):
        try:
            if signal.getsignal(signum) is signal.SIG_DFL:
                signal.signal(signum, handler)
        except (ValueError, OSError):
            pass


class LeanServerPool:
    """Lean servers keyed by workspace, shared by every verifier in the process.

    Bounded: at most `max_servers` servers (default 6, or `APE_REVIEW_MAX_LEAN_SERVERS`). A new
    workspace takes the place of the least recently used idle server -- one that has had no
    call for `min_idle_seconds` -- and when there is none the call goes cold instead of
    thrashing a warm server. Servers idle for `idle_seconds` (default 600,
    `APE_REVIEW_LEAN_IDLE_SECONDS`) are closed by a reaper thread. Each server holds at most
    `max_documents` documents (default 2, `APE_REVIEW_LEAN_DOCUMENTS`): the reviewed file and one
    snippet header. Measured 2026-12-03: ~3.3 GiB PSS per server with two documents open, so the
    defaults stay near 20 GiB on a full pool.
    """

    def __init__(self, *, max_servers: int | None = None, max_documents: int | None = None,
                 idle_seconds: float | None = None, min_idle_seconds: float = 60.0,
                 server_factory: Callable[..., LeanServer] = LeanServer,
                 retry_failed_after: float = 300.0):
        self.max_servers = max(1, max_servers or _env_int("APE_REVIEW_MAX_LEAN_SERVERS", 6))
        self.max_documents = max(1, max_documents or _env_int("APE_REVIEW_LEAN_DOCUMENTS", 2))
        self.idle_seconds = idle_seconds if idle_seconds is not None else float(
            _env_int("APE_REVIEW_LEAN_IDLE_SECONDS", 600))
        self.min_idle_seconds = min_idle_seconds
        self.retry_failed_after = retry_failed_after
        self._factory = server_factory
        self._lock = threading.Lock()
        self._entries: dict[str, _Entry] = {}
        self._failed: dict[str, float] = {}
        self._baselines: dict[tuple[str, str, str], Diagnostics] = {}
        self._memo: dict[tuple[str, str], Any] = {}
        self._cold_documents: set[str] = set()
        self._doc_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self._reaper: threading.Thread | None = None
        self._stop = threading.Event()
        self.stats: dict[str, int] = {}
        _POOLS.add(self)

    def _count(self, name: str) -> None:
        self.stats[name] = self.stats.get(name, 0) + 1

    # checkout ----------------------------------------------------------------------------

    @asynccontextmanager
    async def server(self, workspace_root: Path):
        """The workspace's server for the duration of the block, or None (the caller goes cold)."""

        _install_signal_cleanup()
        checkout = asyncio.ensure_future(asyncio.to_thread(self._checkout, str(workspace_root)))
        try:
            entry = await asyncio.shield(checkout)
        except asyncio.CancelledError:
            # The thread still finishes its checkout; hand the server back when it does.
            checkout.add_done_callback(
                lambda done: None if done.cancelled() or done.exception() or done.result() is None
                else self._checkin(done.result()))
            raise
        try:
            yield entry.server if entry is not None else None
        finally:
            if entry is not None:
                self._checkin(entry)

    def _checkout(self, key: str) -> _Entry | None:
        stale: list[LeanServer] = []
        creator = False
        with self._lock:
            stale += self._reap_locked()
            entry = self._entries.get(key)
            if entry is not None and entry.ready.is_set() and (entry.server is None or not entry.server.alive()):
                self._entries.pop(key)
                stale += [entry.server] if entry.server is not None else []
                entry = None
            if entry is None:
                if time.monotonic() - self._failed.get(key, -1e18) < self.retry_failed_after:
                    self._count("cold_after_start_failure")
                    self._close(stale)
                    return None
                if len(self._entries) >= self.max_servers:
                    victim = self._lru_idle_locked(self.min_idle_seconds)
                    if victim is None:
                        self._count("cold_pool_full")
                        self._close(stale)
                        return None
                    self._entries.pop(victim.key)
                    stale.append(victim.server)
                    self._count("evicted_lru")
                entry = self._entries[key] = _Entry(key)
                creator = True
            entry.in_use += 1
        self._close(stale)
        if creator:
            try:
                entry.server = self._factory(Path(key), max_documents=self.max_documents)
                self._count("started")
                self._ensure_reaper()
            except Exception:  # noqa: BLE001 -- a server that cannot start sends its workspace cold
                with self._lock:
                    self._entries.pop(key, None)
                    self._failed[key] = time.monotonic()
                self._count("start_failed")
            finally:
                entry.ready.set()
        else:
            entry.ready.wait()
        if entry.server is None:
            with self._lock:
                entry.in_use -= 1
            return None
        return entry

    def _checkin(self, entry: _Entry) -> None:
        with self._lock:
            entry.in_use -= 1
            entry.last_used = time.monotonic()

    def _lru_idle_locked(self, min_idle: float) -> _Entry | None:
        now = time.monotonic()
        idle = [e for e in self._entries.values()
                if e.in_use == 0 and e.ready.is_set() and now - e.last_used >= min_idle]
        return min(idle, key=lambda e: e.last_used, default=None)

    def _reap_locked(self) -> list[LeanServer]:
        now, closed = time.monotonic(), []
        for key, entry in list(self._entries.items()):
            if entry.in_use == 0 and entry.ready.is_set() and now - entry.last_used >= self.idle_seconds:
                self._entries.pop(key)
                if entry.server is not None:
                    closed.append(entry.server)
                self._count("evicted_idle")
        return closed

    def _ensure_reaper(self) -> None:
        with self._lock:
            if self._reaper is not None and self._reaper.is_alive():
                return
            self._stop.clear()
            self._reaper = threading.Thread(target=self._reap_loop, name="lean-server-reaper", daemon=True)
            self._reaper.start()

    def _reap_loop(self) -> None:
        interval = max(1.0, min(30.0, self.idle_seconds / 4))
        while not self._stop.wait(interval):
            with self._lock:
                stale = self._reap_locked()
                empty = not self._entries
            self._close(stale)
            if empty:
                return

    @staticmethod
    def _close(servers: Sequence[LeanServer | None]) -> None:
        for server in servers:
            if server is not None:
                try:
                    server.close()
                except Exception:  # noqa: BLE001
                    pass

    # failure handling ----------------------------------------------------------------------

    def discard(self, server: LeanServer) -> None:
        """Tear down `server` (timed out or dead) and forget it; its workspace restarts fresh."""

        with self._lock:
            for key, entry in list(self._entries.items()):
                if entry.server is server:
                    self._entries.pop(key)
        self._count("discarded")
        self._close([server])

    def close_all(self) -> None:
        """Kill every server this pool holds. Safe to call more than once, from any thread."""

        with self._lock:
            servers = [e.server for e in self._entries.values()]
            self._entries.clear()
            self._stop.set()
        self._close(servers)

    # shared state per workspace --------------------------------------------------------

    def live_pids(self) -> list[int]:
        with self._lock:
            return [e.server.pid for e in self._entries.values() if e.server is not None]

    def baseline(self, key: tuple[str, str, str]) -> Diagnostics | None:
        with self._lock:
            return self._baselines.get(key)

    def store_baseline(self, key: tuple[str, str, str], diagnostics: Diagnostics) -> None:
        with self._lock:
            self._baselines[key] = diagnostics

    def goes_cold(self, document: str) -> bool:
        with self._lock:
            return document in self._cold_documents

    def send_cold(self, document: str) -> None:
        with self._lock:
            self._cold_documents.add(document)

    async def memo(self, key: tuple[str, str], build: Callable[[], Any]) -> Any:
        if key not in self._memo:
            self._memo[key] = await build()
        return self._memo[key]

    def document_lock(self, key: str) -> asyncio.Lock:
        """The running loop's lock for one document: one check per document at a time."""

        loop = asyncio.get_running_loop()
        locks = self._doc_locks.setdefault(loop, {})
        return locks.setdefault(key, asyncio.Lock())


_DEFAULT_POOL: LeanServerPool | None = None
_DEFAULT_POOL_LOCK = threading.Lock()


def default_pool() -> LeanServerPool:
    """The process-wide pool every `ServerLeanVerifier` shares unless given its own."""

    global _DEFAULT_POOL
    with _DEFAULT_POOL_LOCK:
        if _DEFAULT_POOL is None:
            _DEFAULT_POOL = LeanServerPool()
        return _DEFAULT_POOL


def close_default_pool() -> None:
    """Kill every server of the process-wide pool (the CLI's `finally:`); a no-op if none ran."""

    with _DEFAULT_POOL_LOCK:
        pool = _DEFAULT_POOL
    if pool is not None:
        pool.close_all()


# --- routing an edit -----------------------------------------------------------------------------

_ATTR_RE = re.compile(r"@\[[^\]]*\]")
#: Edits whose effect cannot reach past the edited declaration; checked on the file cut after it.
CUT_CLASSES = frozenset({"proof_only", "comment_only", "stmt_unused"})


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().removesuffix(":=").strip()


def _uncommented(text: str) -> str:
    from ape.toolkits.code.lean.provider import LeanCodeToolsProvider

    return LeanCodeToolsProvider.remove_comments(text)


def header_signature(code: str) -> str:
    """The import header as Lean reads it: `module`/`prelude` and every import, normalised."""

    items, pos = [], 0
    while match := _HEADER_ITEM_RE.match(code, pos):
        token = match.group(0)
        if token.strip() and not token.lstrip().startswith(("--", "/-")):
            items.append(_norm(token))
        pos = match.end()
    return " ; ".join(items)


def _header_end(code: str) -> int:
    """Index just after the header's last `module`/`prelude`/`import` item (0 if none)."""

    end, pos = 0, 0
    while match := _HEADER_ITEM_RE.match(code, pos):
        token = match.group(0)
        if token.strip() and not token.lstrip().startswith(("--", "/-")):
            end = match.end()
        pos = match.end()
    return end


def _attributes_before(src: str, decl) -> str:
    before = src[max(0, decl.span[0] - 400):decl.span[0]]
    found = re.search(r"(@\[[^\]]*\]\s*)+$", before)
    head = src[decl.span[0]:decl.span[0] + 200].split(":", 1)[0]
    return (found.group(0) if found else "") + " ".join(_ATTR_RE.findall(head))


def _outside(src: str, decls) -> list[str]:
    parts, pos = [], 0
    for decl in decls:
        parts.append(src[pos:decl.span[0]])
        pos = decl.span[1]
    parts.append(src[pos:])
    return [_norm(_uncommented(part)) for part in parts]


def classify_edit(original: str, edited: str) -> str:
    """What an edit changes (probe `classify_edits.py`, kept conservative):

    `header` (the import header), `proof_only` (one theorem's text; statement, name and
    attributes kept; nothing else changed), `comment_only`, `stmt_unused` (one attribute-free
    theorem's statement or name, neither name's last component appearing later in the file),
    else `whole:<reason>`.
    """

    from ape.toolkits.code.lean.lean_parser import parse_major_declarations

    if header_signature(original) != header_signature(edited):
        return "header"
    try:
        old, new = parse_major_declarations(original), parse_major_declarations(edited)
    except Exception:  # noqa: BLE001 -- a parse the router cannot trust is checked whole
        return "whole:parse_error"
    if len(old) != len(new):
        return "whole:declaration_count"
    if _outside(original, old) != _outside(edited, new):
        return "whole:other_command"
    changed = [(o, n) for o, n in zip(old, new)
               if _norm(_uncommented(original[o.span[0]:o.span[1]])) != _norm(_uncommented(edited[n.span[0]:n.span[1]]))]
    if not changed:
        return "comment_only"
    if len(changed) > 1:
        return "whole:several_declarations"
    o, n = changed[0]
    if o.kind not in ("theorem", "lemma") or n.kind not in ("theorem", "lemma"):
        return f"whole:kind={o.kind}"
    if _attributes_before(original, o) != _attributes_before(edited, n):
        return "whole:attributes"
    if o.name == n.name and _norm(_uncommented(o.signature)) == _norm(_uncommented(n.signature)):
        return "proof_only"
    if _attributes_before(original, o).strip():
        return "whole:statement_with_attributes"
    later = original[o.span[1]:]
    for name in {o.name, n.name}:
        last = (name or "").split(".")[-1]
        if not last or re.search(r"(?<![\w'.])" + re.escape(last) + r"(?![\w'])", later) \
                or re.search(r"\." + re.escape(last) + r"(?![\w'])", later):
            return "whole:statement_used_later"
    return "stmt_unused"


def cut_after_edit(original: str, edited: str, declarations: Sequence[str] = ()) -> str | None:
    """`edited` up to the end of the declaration holding its last changed character, or None
    when a declaration to be axiom-checked would fall after the cut."""

    from ape.toolkits.code.lean.lean_parser import parse_major_declarations

    common = 0
    while common < min(len(original), len(edited)) and original[-1 - common] == edited[-1 - common]:
        common += 1
    last = len(edited) - common
    decls = parse_major_declarations(edited)
    cut = next((d.span[1] for d in decls if d.span[1] >= last), len(edited))
    for name in declarations:
        if any((d.fullname == name or d.name == name) and d.span[1] > cut for d in decls):
            return None
    return edited[:cut].rstrip() + "\n"


def drop_cut_artifacts(diagnostics: Diagnostics, end_line: int) -> Diagnostics:
    """Warnings past the cut file's last content line (`end_line`) are the cut's, not the edit's.

    The cut ends before the file's closing `end`s, so an end-of-file linter (Mathlib's
    `linter.style.missingEnd`, "unclosed sections or namespaces") warns about a file that the
    edit never ended early. Past `end_line` lie only the end of file and the appended axiom
    checks, whose own output is information and whose errors `settle_axiom_checks` handles."""

    kept = tuple(m for m in diagnostics.messages if not (m.severity == "warning" and (m.line or 0) > end_line))
    return diagnostics if len(kept) == len(diagnostics.messages) else Diagnostics(
        diagnostics.returncode, kept, diagnostics.stderr)


def shift_lines_after(diagnostics: Diagnostics, line: int, delta: int) -> Diagnostics:
    """Messages past `line` moved down `delta` lines (where they sit when nothing was cut)."""

    if not delta or not any((m.line or 0) > line for m in diagnostics.messages):
        return diagnostics
    moved = tuple(replace(m, line=m.line + delta) if (m.line or 0) > line else m for m in diagnostics.messages)
    return Diagnostics(diagnostics.returncode, moved, diagnostics.stderr)


def with_options(code: str, options: dict[str, str]) -> str:
    """`code` with `set_option` commands on its header's last line: line numbers unchanged.

    A snippet document's path is no module of the library, so Lake gives it none of the
    library's options; the cold path passes them as `-D` flags. Same options, same lines."""

    if not options:
        return code

    def value(text: str) -> str:
        return text if re.fullmatch(r"true|false|\d+", text) else json.dumps(text)

    settings = " ".join(f"set_option {key} {value(val)}" for key, val in options.items())
    end = _header_end(code)
    return f"{code[:end]} {settings} {code[end:]}" if end else f"{settings} {code}"


# --- the verifier --------------------------------------------------------------------------------

#: Where snippet documents live: a directory that does not exist inside the reviewed workspace,
#: so Lean elaborates them against that workspace's build and nothing is ever written.
SNIPPET_DIR = ".ape_review_snippets"


def _sha(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class ServerLeanVerifier:
    """`LeanVerifier` on a persistent Lean server per workspace, with `ColdLeanVerifier` behind it.

    `route_log` records how each call was answered (`as_is`, `cut`, `whole`, `snippet`,
    `cold:<why>`), so a run can say how much of it the server served.
    """

    workspace_root: Path
    base_workspace_root: Path | None = None
    rebuilt_modules: frozenset[str] = frozenset()
    timeout: float = 300.0
    pool: LeanServerPool | None = None
    cold: ColdLeanVerifier | None = None
    route_log: list[str] = field(default_factory=list, init=False, repr=False)

    def __post_init__(self) -> None:
        self.workspace_root = Path(self.workspace_root)
        self.rebuilt_modules = frozenset(self.rebuilt_modules)
        if self.pool is None:
            self.pool = default_pool()
        if self.cold is None:
            self.cold = cold_verifier.ColdLeanVerifier(self.workspace_root, self.base_workspace_root,
                                                       self.rebuilt_modules, timeout=self.timeout)
        # The workspace directory itself may sit under symlinked parents; canonicalise those, and
        # never the files inside it (an unchanged file is a symlink into the base).
        self._root = Path(os.path.realpath(self.workspace_root))

    @classmethod
    def from_resolution(cls, resolution, **kwargs) -> ServerLeanVerifier:
        return cls(resolution.workspace_root, resolution.base_workspace_root,
                   frozenset(resolution.rebuilt_modules), **kwargs)

    # edits ---------------------------------------------------------------------------------

    async def verify_edit(
        self,
        *,
        path: str,
        declaration: str | None = None,
        new_declaration: str | None = None,
        line_start: int | None = None,
        line_end: int | None = None,
        replacement: str | None = None,
        as_is: bool = False,
        check_axioms: bool = True,
    ) -> VerifyResult:
        request = dict(path=path, declaration=declaration, new_declaration=new_declaration,
                       line_start=line_start, line_end=line_end, replacement=replacement, as_is=as_is)
        started = time.monotonic()
        mode = "as_is_compile_check" if as_is else "verified_edit"
        try:
            edit = await asyncio.to_thread(prepare_edit, self.workspace_root, **request)
            route = "as_is" if as_is else await asyncio.to_thread(classify_edit, edit.original, edit.edited)
            text = None
            checked = edit.declarations if check_axioms and not as_is else ()
            if route in CUT_CLASSES:
                text = await asyncio.to_thread(cut_after_edit, edit.original, edit.edited, checked)
                route = "cut" if text is not None else "whole:axiom_check_after_cut"
            if route.startswith("whole") or route == "as_is":
                text = edit.edited
        except EditRequestError as exc:
            return VerifyResult(mode=mode, outcome="invalid_request", success=None if as_is else False,
                                error=str(exc))
        except Exception as exc:  # noqa: BLE001 -- routing failed: let the cold path answer
            return await self._cold_edit(f"cold:routing_failed:{type(exc).__name__}", request, check_axioms)
        if route == "header":
            return await self._cold_edit("cold:header", request, check_axioms, edit=edit)
        try:
            current, baseline = await self._server_edit(edit, text, checked, as_is=as_is, cut=route == "cut")
        except LeanServerTimeout:
            self.route_log.append(f"timeout:{route}")
            baseline = self.pool.baseline((str(self._root), edit.rel_path, _sha(edit.original)))
            result = edit_result(mode, Diagnostics(TIMEOUT_EXIT_CODE), baseline or Diagnostics(TIMEOUT_EXIT_CODE),
                                 as_is=as_is, check_axioms=check_axioms)
            result.wall_seconds = time.monotonic() - started
            return result
        except LeanServerError as exc:
            return await self._cold_edit(f"cold:{type(exc).__name__}", request, check_axioms)
        except Exception as exc:  # noqa: BLE001 -- any failure to run Lean is the tool's, not the edit's
            return VerifyResult(mode=mode, outcome="tool_error", success=None if as_is else False,
                                error=f"{type(exc).__name__}: {exc}", wall_seconds=time.monotonic() - started)
        self.route_log.append(route.split(":", 1)[0])
        result = edit_result(mode, current, baseline, as_is=as_is, check_axioms=check_axioms)
        result.wall_seconds = time.monotonic() - started
        return result

    async def _server_edit(self, edit, text: str, checked: Sequence[str], *,
                           as_is: bool, cut: bool = False) -> tuple[Diagnostics, Diagnostics]:
        path = self._root / edit.rel_path
        key = (str(self._root), edit.rel_path, _sha(edit.original))
        if self.pool.goes_cold(str(path)):
            raise ImportsUnusable("the server could not load this file's imports earlier")
        async with self.pool.server(self._root) as server:
            if server is None:
                raise NoServer("no server available")
            async with self.pool.document_lock(str(path)):
                try:
                    baseline = self.pool.baseline(key)
                    if baseline is None:
                        baseline = await asyncio.to_thread(server.check, path, edit.original, timeout=self.timeout)
                        self.pool.store_baseline(key, baseline)
                    if as_is:
                        return baseline, baseline
                    body, last = with_axiom_checks(text, checked)
                    current = await asyncio.to_thread(server.check, path, body, timeout=self.timeout)
                except (LeanServerTimeout, LeanServerDied):
                    self.pool.discard(server)
                    raise
                except ImportsUnusable:
                    self.pool.send_cold(str(path))
                    raise
        if cut:
            current = drop_cut_artifacts(current, last)
        current = (settle_axiom_checks(current, last, checked, baseline.messages, body)
                   if checked else current)
        if cut:  # the appended checks' lines, numbered as in the whole edited file
            current = shift_lines_after(current, last, edit.edited.rstrip().count("\n") - text.rstrip().count("\n"))
        return current, baseline

    async def _cold_edit(self, why: str, request: dict, check_axioms: bool, *, edit=None) -> VerifyResult:
        """The cold path's answer; for an import edit, against the server's baseline if it has one."""

        self.route_log.append(why)
        if edit is not None:
            baseline = self.pool.baseline((str(self._root), edit.rel_path, _sha(edit.original)))
            if baseline is not None:
                self.cold.seed_baseline(edit.rel_path, baseline)
        return await self.cold.verify_edit(**request, check_axioms=check_axioms)

    # snippets --------------------------------------------------------------------------------

    async def _snippet_options(self) -> dict[str, str]:
        return await self.pool.memo((str(self._root), "snippet_options"), self.cold._snippet_options)

    async def verify_snippet(self, *, code: str, check_axioms: bool = True) -> VerifyResult:
        started = time.monotonic()
        if not code.strip():
            return VerifyResult(mode="snippet", outcome="invalid_request", success=False, error="code is empty")
        try:
            from ape.toolkits.code.lean.lean_parser import extract_proof_blocks

            names = tuple(d.fullname for d in extract_proof_blocks(code) if d.fullname) if check_axioms else ()
            options = await self._snippet_options()
            body, last = with_axiom_checks(with_options(code, options), names)
            path = self._root / SNIPPET_DIR / f"S{_sha(header_signature(code))[:16]}.lean"
            current = await self._server_snippet(path, body)
            stale = await asyncio.to_thread(self.cold.stale_modules, parse_imports(code))
        except LeanServerTimeout:
            self.route_log.append("timeout:snippet")
            result = snippet_result(Diagnostics(TIMEOUT_EXIT_CODE), (), check_axioms=check_axioms)
            result.wall_seconds = time.monotonic() - started
            return result
        except LeanServerError as exc:
            self.route_log.append(f"cold:{type(exc).__name__}")
            return await self.cold.verify_snippet(code=code, check_axioms=check_axioms)
        except Exception as exc:  # noqa: BLE001
            return VerifyResult(mode="snippet", outcome="tool_error", success=False,
                                error=f"{type(exc).__name__}: {exc}", wall_seconds=time.monotonic() - started)
        self.route_log.append("snippet")
        result = snippet_result(settle_axiom_checks(current, last, names, source=body) if names else current,
                                stale, check_axioms=check_axioms)
        result.wall_seconds = time.monotonic() - started
        return result

    async def _server_snippet(self, path: Path, body: str) -> Diagnostics:
        if self.pool.goes_cold(str(path)):
            raise ImportsUnusable("the server could not load this header's imports earlier")
        async with self.pool.server(self._root) as server:
            if server is None:
                raise NoServer("no server available")
            async with self.pool.document_lock(str(path)):
                try:
                    return await asyncio.to_thread(server.check, path, body, timeout=self.timeout)
                except (LeanServerTimeout, LeanServerDied):
                    self.pool.discard(server)
                    raise
                except ImportsUnusable:
                    self.pool.send_cold(str(path))
                    raise

    # the rest is the cold path's -------------------------------------------------------------

    async def compare_client(self, *, code: str) -> ClientCompareResult:
        """Base against head needs two builds' answers; the cold path gives both, with its
        refusal when the snippet reaches modules this PR left stale."""

        return await self.cold.compare_client(code=code)

    def stale_modules(self, imports: Sequence[str]) -> list[str]:
        return self.cold.stale_modules(imports)


def make_verifier(backend: str, workspace_root: Path, base_workspace_root: Path | None,
                  rebuilt_modules, **kwargs):
    """The `LeanVerifier` a scaffold's `runtime.verifier_backend` names."""

    if backend == "server":
        return ServerLeanVerifier(Path(workspace_root), base_workspace_root, frozenset(rebuilt_modules), **kwargs)
    if backend == "cold":  # looked up at call time, so a test's stand-in for the cold class applies
        return cold_verifier.ColdLeanVerifier(Path(workspace_root), base_workspace_root,
                                              frozenset(rebuilt_modules), **kwargs)
    raise ValueError(f"unknown verifier backend {backend!r}")
