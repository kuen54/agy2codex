#!/usr/bin/env python3
"""Zero-dependency Codex `app-server` v2 JSON-RPC 2.0 backend for agy2codex.

Implements:
1. Newline-delimited JSON-RPC 2.0 transport (`stdio://` child process and
   `unix://PATH` daemon socket) with background reader thread and thread-safe
   request/notify/respond primitives (`AppServerClient`).
2. Schema-accurate bidirectional ServerRequest handler (`handle_server_request`)
   covering v2 approvals, legacy v1 approvals, permission requests, user-input
   requests, MCP elicitations, dynamic tool calls, and unknown methods without
   ever hanging headless turns.
3. Real-time notification normalizer & dual stream writer (`NotificationNormalizer`)
   emitting both `codex exec --json`-compatible events (for `round-N-events.jsonl`
   and `events.jsonl`) and rich timestamped live events (for `stream.jsonl`).
4. Private `0600` Unix domain socket Job Control IPC (`JobControlServer` and
   `send_control_command`) with macOS 104-byte `AF_UNIX` path-length guard
   supporting `ping`, `steer`, and `interrupt`.
5. Managed detached Git worktree helpers (`create_managed_worktree` /
   `remove_managed_worktree`).
6. High-level dataclass-driven round runner (`AppServerRoundConfig`,
   `AppServerRoundResult`, `run_app_server_round`) ready for `_supervise`.

Python 3.9+ standard library only. Never touches `~/.codex/config.toml` or
reads secret/auth files.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

import agy2codex_workspace as workspace

# ---------------------------------------------------------------------------
# Constants & Exceptions
# ---------------------------------------------------------------------------

DEFAULT_CLIENT_NAME = "agy2codex"
DEFAULT_CLIENT_VERSION = "2.0.0"

# Bounded backoff (~4.2s total) for transient thread-writer lock conflicts on thread/resume.
DEFAULT_RESUME_CONFLICT_RETRY_DELAYS: Tuple[float, ...] = (0.2, 0.4, 0.8, 1.2, 1.6)

# macOS sockaddr_un.sun_path is 104 bytes including NUL; keep safe headroom.
MAX_UNIX_SOCK_PATH_BYTES = 96

SCRUBBED_CHILD_ENV_VARS = frozenset(
    {
        "ANTIGRAVITY_CSRF_TOKEN",
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_AGENT",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_ROOT_CONVERSATION_ID",
        "ANTIGRAVITY_SOURCE_METADATA",
    }
)

JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CAMEL_BOUNDARY_1_RE = re.compile(r"(.)([A-Z][a-z]+)")
_CAMEL_BOUNDARY_2_RE = re.compile(r"([a-z0-9])([A-Z])")

# Map v2 ThreadItem.type camelCase names to `codex exec --json` snake_case names
V2_ITEM_TYPE_TO_EXEC = {
    "userMessage": "user_message",
    "hookPrompt": "hook_prompt",
    "agentMessage": "agent_message",
    "functionCallOutput": "function_call_output",
    "plan": "todo_list",
    "reasoning": "reasoning",
    "commandExecution": "command_execution",
    "fileChange": "file_change",
    "mcpToolCall": "mcp_tool_call",
    "dynamicToolCall": "dynamic_tool_call",
    "collabAgentToolCall": "collab_tool_call",
    "subAgentActivity": "sub_agent_activity",
    "webSearch": "web_search",
    "imageView": "image_view",
    "sleep": "sleep",
    "imageGeneration": "image_generation",
    "enteredReviewMode": "entered_review_mode",
    "exitedReviewMode": "exited_review_mode",
    "contextCompaction": "context_compaction",
}


class AppServerError(RuntimeError):
    """Base error for codex app-server backend failures."""


class AppServerRpcError(AppServerError):
    """JSON-RPC 2.0 error returned by codex app-server."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        self.code = code
        self.message = message
        self.data = data
        detail = f"JSON-RPC error {code}: {message}"
        if data is not None:
            detail = f"{detail} ({data})"
        super().__init__(detail)


class AppServerTransportError(AppServerError):
    """Transport failure (EOF, broken pipe, socket error, process crash)."""


class AppServerTimeoutError(AppServerError):
    """Timed out waiting for a JSON-RPC response."""


class AppServerSpawnAbortedError(AppServerError):
    """Raised by spawn_under_lock to abort spawning before Popen."""


class AppServerTurnStartAbortedError(AppServerError):
    """Raised by send_turn_start_under_lock to abort before sending turn/start."""


class WorktreeError(RuntimeError):
    """Error creating or removing a managed Git worktree."""


def _is_thread_writer_conflict_error(exc: BaseException) -> bool:
    """Return True if exc is a Codex thread-store active-writer lock conflict RPC error."""
    if not isinstance(exc, AppServerRpcError):
        return False
    msg_low = str(exc.message or "").lower()
    return (
        "already has an active writer" in msg_low
        or "thread-store conflict" in msg_low
    )


# ---------------------------------------------------------------------------
# General helpers
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def validate_unix_app_server_url(url: str) -> str:
    cleaned = url.strip() if isinstance(url, str) else ""
    if not cleaned.startswith("unix:///") or cleaned.endswith("/") or "\x00" in cleaned:
        raise ValueError("Expected unix:///absolute/socket/path without NUL or trailing slash")
    return cleaned


def is_confirmed_unknown_method_error(exc: BaseException) -> bool:
    if not isinstance(exc, AppServerRpcError):
        return False
    if exc.code == -32601:
        return True
    if exc.code != -32600:
        return False
    message = str(exc.message or "").lower().strip()
    return bool(re.fullmatch(
        r"(?:invalid request:\s*)?(?:unknown method|method not found|unrecognized method|unsupported method)"
        r"(?:(?:\s*:\s*|\s+)[`'\" ]*thread/inject_items[`'\" ]*)?[.!]?", message
    ))


def _required_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def build_inject_items_payload(entries: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    if not isinstance(entries, Sequence) or not entries:
        raise ValueError("Expected non-empty injection entries")
    items = []
    for entry in entries:
        if not isinstance(entry, Mapping) or entry.get("role") not in ("user", "assistant"):
            raise ValueError("Expected user or assistant entry")
        role = entry["role"]
        _required_text(entry.get("text"), "entry text")
        text_type = "input_text" if role == "user" else "output_text"
        items.append({"type": "message", "role": role,
                      "content": [{"type": text_type, "text": entry["text"]}]})
    return items


def _validate_inject_items(items: Any) -> None:
    if not isinstance(items, Sequence) or not items or not all(isinstance(i, dict) for i in items):
        raise ValueError("Expected a non-empty sequence of injection item objects")


def compute_context_telemetry(
    token_usage: Optional[Dict[str, Any]], *,
    baseline_token_usage: Optional[Dict[str, Any]] = None,
    is_fresh_thread: bool = False, is_fork: bool = False,
) -> Dict[str, Any]:
    """Use inclusive token counters. Cached and reasoning tokens are subsets."""
    usage = token_usage if isinstance(token_usage, dict) else {}
    last, window = usage.get("last"), usage.get("modelContextWindow")

    def fill(key: str) -> Optional[float]:
        count = last.get(key) if isinstance(last, dict) else None
        if type(window) is int and window > 0 and type(count) is int and count >= 0:
            try:
                return round(count / window * 100.0, 1)
            except OverflowError:
                return None
        return None

    result: Dict[str, Any] = {
        "contextWindowFillPct": fill("totalTokens"),
        "lastInputFillPct": fill("inputTokens"),
        "roundTokenUsage": None,
    }
    total = usage.get("total")
    if is_fork or not isinstance(total, dict):
        return result
    baseline = baseline_token_usage
    if isinstance(baseline, dict):
        baseline = baseline.get("total", baseline)
        if not isinstance(baseline, dict):
            return result
    elif baseline is not None or not is_fresh_thread:
        return result
    counters = ["inputTokens", "cachedInputTokens", "outputTokens",
                "reasoningOutputTokens", "totalTokens"]
    if "cacheWriteInputTokens" in total and (baseline is None or "cacheWriteInputTokens" in baseline):
        counters.append("cacheWriteInputTokens")
    delta = {}
    for key in counters:
        cur = total.get(key)
        base = baseline.get(key) if baseline is not None else 0
        if type(cur) is not int or type(base) is not int or not 0 <= base <= cur:
            return result
        delta[key] = cur - base
    result["roundTokenUsage"] = delta
    return result


def _truncate(text: str, max_len: int = 64) -> str:
    collapsed = re.sub(r"\s+", " ", text).strip()
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 1].rstrip() + "…"


def _camel_to_snake(name: str) -> str:
    s1 = _CAMEL_BOUNDARY_1_RE.sub(r"\1_\2", name)
    return _CAMEL_BOUNDARY_2_RE.sub(r"\1_\2", s1).lower()


def _unwrap_shell_command(cmd: str) -> str:
    s = cmd.strip()
    m = re.match(r"^(?:/\S+/)?(?:z|ba|da|a)?sh\s+-[a-zA-Z]*c\s+(.*)$", s)
    if m:
        rest = m.group(1).strip()
        try:
            tokens = shlex.split(rest)
            if len(tokens) == 1:
                return tokens[0].strip()
        except ValueError:
            pass
        if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in ("'", '"'):
            return rest[1:-1].strip()
        return rest
    return s


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(path))
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def build_child_codex_env(
    base_env: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    src = os.environ if base_env is None else base_env
    return {k: v for k, v in src.items() if k not in SCRUBBED_CHILD_ENV_VARS}


def _validate_job_id(job_id: str) -> str:
    if (
        not isinstance(job_id, str)
        or not JOB_ID_RE.fullmatch(job_id)
        or ".." in job_id
        or "/" in job_id
        or "\\" in job_id
    ):
        raise ValueError(f"Invalid job ID: {job_id!r}")
    return job_id


def _validate_run_id(run_id: str) -> str:
    if (
        not isinstance(run_id, str)
        or not JOB_ID_RE.fullmatch(run_id)
        or ".." in run_id
        or "/" in run_id
        or "\\" in run_id
    ):
        raise ValueError(f"Invalid run ID: {run_id!r}")
    return run_id


def validate_disabled_plugin_ids(
    disabled_plugin_ids: Optional[Sequence[str]],
) -> Optional[List[str]]:
    """Validate tri-state disabledPluginIds.

    - None -> None (omit key from turn/start so server preserves previous list)
    - []   -> []   (explicitly send [] so server clears previous list)
    - [...] -> validated list of non-empty non-whitespace plugin IDs
    """
    if disabled_plugin_ids is None:
        return None
    if isinstance(disabled_plugin_ids, (str, bytes)):
        raise ValueError(
            "disabled_plugin_ids must be a sequence of plugin ID strings, not a string"
        )
    validated: List[str] = []
    for item in disabled_plugin_ids:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(
                f"Invalid disabled plugin ID {item!r}: must be a non-empty non-whitespace string"
            )
        validated.append(item.strip())
    return validated


def build_user_input(
    prompt_text: str,
    images: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """Build v2 `UserInput[]` items matching `TurnStartParams`/`TurnSteerParams`."""
    items: List[Dict[str, Any]] = []
    if prompt_text or not images:
        items.append({"type": "text", "text": prompt_text})
    for raw_img in images or ():
        if not raw_img:
            continue
        expanded = os.path.expanduser(str(raw_img))
        if not os.path.isabs(expanded):
            expanded = os.path.abspath(expanded)
        items.append({"type": "localImage", "path": expanded})
    return items


def map_mode_to_policies(
    mode: str,
    cwd: Optional[str] = None,
) -> Dict[str, Any]:
    """Map agy2codex mode ('yolo' | 'workspace' | 'readonly') to exact v2 protocol fields.

    Returns dict with:
      - approvalPolicy: AskForApproval ("never")
      - sandbox: SandboxMode ("danger-full-access" | "workspace-write" | "read-only")
      - sandboxPolicy: SandboxPolicy (
            {"type": "dangerFullAccess"}
            | {"type": "workspaceWrite", ...}
            | {"type": "readOnly"}
        )
    """
    if mode == "yolo":
        return {
            "approvalPolicy": "never",
            "sandbox": "danger-full-access",
            "sandboxPolicy": {"type": "dangerFullAccess"},
        }
    if mode == "workspace":
        policy: Dict[str, Any] = {"type": "workspaceWrite"}
        if cwd:
            abs_cwd = os.path.abspath(os.path.expanduser(cwd))
            policy["writableRoots"] = [abs_cwd]
        return {
            "approvalPolicy": "never",
            "sandbox": "workspace-write",
            "sandboxPolicy": policy,
        }
    if mode == "readonly":
        return {
            "approvalPolicy": "never",
            "sandbox": "read-only",
            "sandboxPolicy": {"type": "readOnly"},
        }
    raise ValueError(
        f"Unsupported mode: {mode!r}; expected 'yolo', 'workspace', or 'readonly'"
    )


# ---------------------------------------------------------------------------
# 2. Bidirectional ServerRequest Handler
# ---------------------------------------------------------------------------


def handle_server_request(
    method: str,
    params: Any,
    *,
    mode: str = "yolo",
    approval_policy: Optional[str] = None,
    expected_thread_id: Optional[str] = None,
    expected_turn_id: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[int, str]]]:
    """Produce a schema-valid response or JSON-RPC error for a server request.

    Returns `(result_dict, None)` for a normal JSON-RPC response, or
    `(None, (error_code, error_message))` for a JSON-RPC error response.
    Never blocks or hangs.

    Approval and permission requests are strictly scoped: even when
    `mode == "yolo"`, unattributed or foreign-thread/foreign-turn requests
    are always declined. Non-yolo modes (including `"workspace"`, `"readonly"`,
    and `"read-only"`) unconditionally decline all approvals and grant empty
    permissions.
    """
    p = params if isinstance(params, dict) else {}
    exp_tid = (
        expected_thread_id.strip()
        if isinstance(expected_thread_id, str) and expected_thread_id.strip()
        else None
    )
    exp_turn = (
        expected_turn_id.strip()
        if isinstance(expected_turn_id, str) and expected_turn_id.strip()
        else None
    )

    def _v2_approval_allowed() -> bool:
        if mode != "yolo":
            return False
        if exp_tid is None or exp_turn is None:
            return False
        req_tid = p.get("threadId")
        req_turn = p.get("turnId")
        return (
            isinstance(req_tid, str)
            and req_tid == exp_tid
            and isinstance(req_turn, str)
            and req_turn == exp_turn
        )

    def _v1_approval_allowed() -> bool:
        if mode != "yolo":
            return False
        if exp_tid is None:
            return False
        req_cid = p.get("conversationId")
        if not isinstance(req_cid, str) or req_cid != exp_tid:
            return False
        if "turnId" in p and p.get("turnId") is not None:
            req_turn = p.get("turnId")
            if exp_turn is None or not isinstance(req_turn, str) or req_turn != exp_turn:
                return False
        return True

    if method == "item/commandExecution/requestApproval":
        return ({"decision": "accept" if _v2_approval_allowed() else "decline"}, None)

    if method == "item/fileChange/requestApproval":
        return ({"decision": "accept" if _v2_approval_allowed() else "decline"}, None)

    if method in ("execCommandApproval", "applyPatchApproval"):
        if _v1_approval_allowed():
            return ({"decision": "approved"}, None)
        return (
            {
                "decision": {
                    "denied": {
                        "rejection": (
                            "Declined by non-interactive agy2codex approval policy."
                        )
                    }
                }
            },
            None,
        )

    if method == "item/permissions/requestApproval":
        if _v2_approval_allowed():
            requested = p.get("permissions")
            granted = requested if isinstance(requested, dict) else {}
            return ({"permissions": granted, "scope": "turn"}, None)
        return ({"permissions": {}, "scope": "turn"}, None)

    if method == "item/tool/requestUserInput":
        questions = p.get("questions")
        answers: Dict[str, Dict[str, List[str]]] = {}
        fallback_note = (
            "Non-interactive headless delegation: cannot ask the user directly. "
            "Finish this turn with status='need_parent_input' and put your "
            "question in question_for_parent."
        )
        if isinstance(questions, list):
            for q in questions:
                if isinstance(q, dict) and isinstance(q.get("id"), str) and q["id"]:
                    answers[q["id"]] = {"answers": [fallback_note]}
        return ({"answers": answers}, None)

    if method == "mcpServer/elicitation/request":
        return ({"action": "decline"}, None)

    if method == "item/tool/call":
        return (
            {
                "success": False,
                "errorMessage": (
                    "Dynamic tool calls are not supported in headless agy2codex mode."
                ),
            },
            None,
        )

    return (None, (-32601, f"Method not supported by headless agy2codex client: {method}"))


# ---------------------------------------------------------------------------
# 1. Transport & JSON-RPC 2.0 Client
# ---------------------------------------------------------------------------


class _PendingRequest:
    __slots__ = ("event", "result", "error", "transport_error", "on_result")

    def __init__(self, on_result: Optional[Callable[[Any], None]] = None) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.error: Optional[Dict[str, Any]] = None
        self.transport_error: Optional[Exception] = None
        self.on_result = on_result


class AppServerClient:
    """Newline-delimited JSON-RPC 2.0 client for `codex app-server`.

    Supports both:
    - `stdio://` (spawns `[codex_bin, "app-server", "--listen", "stdio://", ...]`)
    - `unix://PATH` (connects to an existing `codex app-server --listen unix://PATH`)
    """

    def __init__(
        self,
        *,
        codex_bin: Optional[str] = None,
        listen_url: str = "stdio://",
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        stderr_file: Optional[Path] = None,
        extra_args: Optional[Sequence[str]] = None,
        mode: str = "yolo",
        approval_policy: Optional[str] = None,
        expected_thread_id: Optional[str] = None,
        expected_turn_id: Optional[str] = None,
        on_notification: Optional[Callable[[str, Any], None]] = None,
        on_server_request: Optional[Callable[[Union[int, str], str, Any], None]] = None,
        on_eof: Optional[Callable[[Optional[Exception]], None]] = None,
        on_callback_error: Optional[Callable[[Exception], None]] = None,
        connect_timeout: float = 10.0,
        spawn_under_lock: Optional[Callable[[Callable[[], Any]], Any]] = None,
    ) -> None:
        if listen_url != "stdio://":
            listen_url = validate_unix_app_server_url(listen_url)
        self.listen_url = listen_url
        self.mode = mode
        self.approval_policy = approval_policy
        self._on_notification = on_notification
        self._on_server_request = on_server_request
        self._on_eof = on_eof
        self._on_callback_error = on_callback_error

        self._scope_lock = threading.Lock()
        self._expected_thread_id: Optional[str] = (
            expected_thread_id.strip()
            if isinstance(expected_thread_id, str) and expected_thread_id.strip()
            else None
        )
        self._expected_turn_id: Optional[str] = (
            expected_turn_id.strip()
            if isinstance(expected_turn_id, str) and expected_turn_id.strip()
            else None
        )

        self._write_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: Dict[Union[int, str], _PendingRequest] = {}
        self._next_id = 1
        self._closing = False
        self._closed = False
        self._stop_event = threading.Event()
        self._eof_event = threading.Event()
        self._reader_drained = threading.Event()
        self._eof_error: Optional[Exception] = None
        self._callback_error: Optional[Exception] = None

        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._proc_start: Optional[str] = None
        self._sock: Optional[socket.socket] = None
        self._stderr_fh: Optional[Any] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._exit_code: Optional[int] = None

        self._write_wake_r: Optional[int] = None
        self._write_wake_w: Optional[int] = None
        self._read_wake_r: Optional[int] = None
        self._read_wake_w: Optional[int] = None

        try:
            wr, ww = os.pipe()
            self._write_wake_r, self._write_wake_w = wr, ww
            os.set_blocking(wr, False)
            os.set_blocking(ww, False)

            rr, rw = os.pipe()
            self._read_wake_r, self._read_wake_w = rr, rw
            os.set_blocking(rr, False)
            os.set_blocking(rw, False)
        except OSError:
            self._close_wake_pipe()
            raise

        try:
            if listen_url == "stdio://":
                if not codex_bin:
                    raise ValueError("codex_bin is required for stdio:// transport")
                argv: List[str] = [
                    codex_bin,
                    "app-server",
                    "--listen",
                    "stdio://",
                ]
                if extra_args:
                    argv.extend(extra_args)

                stderr_target: Any = subprocess.DEVNULL
                if stderr_file is not None:
                    stderr_file.parent.mkdir(parents=True, exist_ok=True)
                    self._stderr_fh = stderr_file.open("ab")
                    stderr_target = self._stderr_fh

                def _do_spawn() -> subprocess.Popen[bytes]:
                    return subprocess.Popen(
                        argv,
                        cwd=cwd,
                        env=build_child_codex_env(env),
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=stderr_target,
                        start_new_session=True,
                        bufsize=0,
                    )

                try:
                    if spawn_under_lock is not None:
                        self._proc = spawn_under_lock(_do_spawn)
                    else:
                        self._proc = _do_spawn()
                except AppServerSpawnAbortedError:
                    if self._stderr_fh is not None:
                        try:
                            self._stderr_fh.close()
                        except OSError:
                            pass
                        self._stderr_fh = None
                    raise
                except OSError as exc:
                    if self._stderr_fh is not None:
                        try:
                            self._stderr_fh.close()
                        except OSError:
                            pass
                        self._stderr_fh = None
                    raise AppServerTransportError(
                        f"Failed to spawn codex app-server: {exc}"
                    ) from exc
                except BaseException:
                    if self._stderr_fh is not None:
                        try:
                            self._stderr_fh.close()
                        except OSError:
                            pass
                        self._stderr_fh = None
                    raise
                assert self._proc is not None
                self._proc_start = workspace.pid_start_time(self._proc.pid)
                assert self._proc.stdin is not None
                assert self._proc.stdout is not None
                os.set_blocking(self._proc.stdin.fileno(), False)
                os.set_blocking(self._proc.stdout.fileno(), False)
            elif listen_url.startswith("unix://"):
                sock_path = listen_url[len("unix://") :]
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    sock.settimeout(connect_timeout)
                    sock.connect(sock_path)
                    sock.setblocking(False)
                except OSError as exc:
                    try:
                        sock.close()
                    except OSError:
                        pass
                    raise AppServerTransportError(
                        f"Failed to connect to app-server socket {sock_path}: {exc}"
                    ) from exc
                self._sock = sock
            else:
                raise ValueError(
                    f"Unsupported listen_url {listen_url!r}; expected 'stdio://' or 'unix://PATH'"
                )
        except Exception:
            if self._proc is not None:
                try:
                    workspace.signal_owned_child(self._proc, signal.SIGKILL, self._proc_start)
                    self._proc.wait(timeout=1.0)
                except Exception:
                    pass
                self._proc = None
            self._close_wake_pipe()
            raise

        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name="agy2codex-appserver-reader",
            daemon=True,
        )
        self._reader_thread.start()

    def set_approval_scope(
        self,
        thread_id: Optional[str],
        turn_id: Optional[str] = None,
    ) -> None:
        """Bind or clear the active `(thread_id, turn_id)` scope for approval checks."""
        norm_tid = (
            thread_id.strip()
            if isinstance(thread_id, str) and thread_id.strip()
            else None
        )
        norm_turn = (
            turn_id.strip()
            if isinstance(turn_id, str) and turn_id.strip()
            else None
        )
        with self._scope_lock:
            self._expected_thread_id = norm_tid
            self._expected_turn_id = norm_turn

    def get_approval_scope(self) -> Tuple[Optional[str], Optional[str]]:
        with self._scope_lock:
            return self._expected_thread_id, self._expected_turn_id

    def _signal_write_wakeup(self) -> None:
        wfd = self._write_wake_w
        if wfd is not None:
            try:
                os.write(wfd, b"\x01")
            except OSError:
                pass

    def _signal_read_wakeup(self) -> None:
        wfd = self._read_wake_w
        if wfd is not None:
            try:
                os.write(wfd, b"\x01")
            except OSError:
                pass

    def _signal_wakeup(self) -> None:
        self._signal_write_wakeup()
        self._signal_read_wakeup()

    def _close_wake_pipe(self) -> None:
        for attr in ("_write_wake_r", "_write_wake_w", "_read_wake_r", "_read_wake_w"):
            fd = getattr(self, attr, None)
            if fd is not None:
                setattr(self, attr, None)
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _fail_all_pending(self, err: Exception) -> None:
        with self._pending_lock:
            pending_items = list(self._pending.values())
            self._pending.clear()
        for pend in pending_items:
            pend.transport_error = err
            pend.event.set()

    def _mark_transport_broken(self, err: Exception) -> None:
        if self._eof_error is None:
            self._eof_error = err
        self._eof_event.set()
        self._signal_wakeup()
        self._fail_all_pending(err)

    @property
    def pid(self) -> Optional[int]:
        return self._proc.pid if self._proc is not None else None

    @property
    def returncode(self) -> Optional[int]:
        if self._proc is not None:
            rc = self._proc.poll()
            if rc is not None:
                self._exit_code = rc
        return self._exit_code

    @property
    def is_eof(self) -> bool:
        return self._eof_event.is_set()

    @property
    def callback_error(self) -> Optional[Exception]:
        return self._callback_error

    def __enter__(self) -> "AppServerClient":
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()

    def _send_raw(
        self,
        payload: Dict[str, Any],
        *,
        deadline: Optional[float] = None,
        timeout: float = 30.0,
    ) -> None:
        encoded = (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        if deadline is None:
            deadline = time.monotonic() + max(0.01, float(timeout))

        # Acquire write lock within the shared end-to-end deadline
        acquired = False
        while not acquired:
            if self._closing or self._closed or self._eof_event.is_set():
                raise AppServerTransportError("App-server transport is closed")
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise AppServerTimeoutError(
                    "Timed out waiting to acquire write lock for app-server transport"
                )
            acquired = self._write_lock.acquire(timeout=min(0.05, rem))

        sent = 0
        try:
            if self._closing or self._closed or self._eof_event.is_set():
                raise AppServerTransportError("App-server transport is closed")

            view = memoryview(encoded)
            total = len(encoded)

            while sent < total:
                if self._closing or self._closed or self._eof_event.is_set():
                    raise AppServerTransportError(
                        "App-server transport closed during write"
                    )
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise AppServerTimeoutError(
                        "Timed out writing to app-server transport"
                    )

                wake_r = self._write_wake_r
                if self._proc is not None:
                    stdin = self._proc.stdin
                    if stdin is None or stdin.closed:
                        raise AppServerTransportError("App-server stdin is closed")
                    try:
                        wfd = stdin.fileno()
                    except (ValueError, OSError) as exc:
                        raise AppServerTransportError(
                            f"App-server stdin is closed: {exc}"
                        ) from exc
                elif self._sock is not None:
                    try:
                        wfd = self._sock.fileno()
                    except (ValueError, OSError) as exc:
                        raise AppServerTransportError(
                            f"App-server socket is closed: {exc}"
                        ) from exc
                    if wfd < 0:
                        raise AppServerTransportError("App-server socket is closed")
                else:
                    raise AppServerTransportError("No active app-server transport")

                rlist_in = [wake_r] if wake_r is not None else []
                try:
                    rlist, wlist, _ = select.select(rlist_in, [wfd], [], min(0.1, rem))
                except (ValueError, OSError) as exc:
                    raise AppServerTransportError(
                        f"App-server transport closed during write wait: {exc}"
                    ) from exc

                if self._closing or self._closed or self._eof_event.is_set() or rlist:
                    raise AppServerTransportError(
                        "App-server transport closed during write"
                    )
                if not wlist:
                    continue

                try:
                    if self._proc is not None:
                        n = os.write(wfd, view[sent:])
                    else:
                        assert self._sock is not None
                        n = self._sock.send(view[sent:])
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError as exc:
                    if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                        continue
                    raise AppServerTransportError(
                        f"Failed writing to app-server transport: {exc}"
                    ) from exc

                if n <= 0:
                    raise AppServerTransportError(
                        "App-server transport write returned 0 bytes"
                    )
                sent += n
        except Exception as exc:
            # Once a partial line escapes, no subsequent writer may reuse this fd.
            if sent:
                self._mark_transport_broken(exc)
                self._close_write_transport()
            raise
        finally:
            self._write_lock.release()

    def _close_write_transport(self) -> None:
        if self._proc is not None and self._proc.stdin is not None:
            with suppress(OSError):
                self._proc.stdin.close()
        if self._sock is not None:
            with suppress(OSError):
                self._sock.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                self._sock.close()

    def request(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 30.0,
        *,
        _on_result: Optional[Callable[[Any], None]] = None,
        _send_wrapper: Optional[Callable[[Callable[[], None]], None]] = None,
        _write_timeout: Optional[float] = None,
    ) -> Any:
        timeout_s = max(0.01, float(timeout))
        deadline = time.monotonic() + timeout_s
        pending = _PendingRequest(on_result=_on_result)
        with self._pending_lock:
            if self._closing or self._closed or self._eof_event.is_set():
                raise AppServerTransportError(
                    f"Cannot send '{method}': app-server transport is closed"
                )
            req_id = self._next_id
            self._next_id += 1
            self._pending[req_id] = pending

        msg: Dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": {} if params is None else params,
        }

        def _do_send() -> None:
            write_deadline = (
                min(deadline, time.monotonic() + max(0.05, float(_write_timeout)))
                if _write_timeout is not None
                else deadline
            )
            self._send_raw(msg, deadline=write_deadline)

        try:
            if _send_wrapper is not None:
                _send_wrapper(_do_send)
            else:
                _do_send()
        except Exception:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise

        remaining = deadline - time.monotonic()
        if remaining <= 0 or not pending.event.wait(timeout=remaining):
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise AppServerTimeoutError(
                f"Timed out after {timeout}s waiting for JSON-RPC response to '{method}'"
            )

        if pending.transport_error is not None:
            raise AppServerTransportError(
                f"Transport closed while awaiting '{method}': {pending.transport_error}"
            ) from pending.transport_error

        if pending.error is not None:
            err = pending.error
            code = err.get("code", -32000)
            message = str(err.get("message") or "Unknown JSON-RPC error")
            data = err.get("data")
            raise AppServerRpcError(int(code), message, data=data)

        return pending.result

    def notify(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        timeout: float = 10.0,
    ) -> None:
        msg: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send_raw(msg, timeout=timeout)

    def respond(
        self,
        req_id: Union[int, str],
        result: Any,
        *,
        timeout: float = 10.0,
    ) -> None:
        self._send_raw({"jsonrpc": "2.0", "id": req_id, "result": result}, timeout=timeout)

    def respond_error(
        self,
        req_id: Union[int, str],
        code: int,
        message: str,
        data: Any = None,
        *,
        timeout: float = 10.0,
    ) -> None:
        err: Dict[str, Any] = {"code": int(code), "message": str(message)}
        if data is not None:
            err["data"] = data
        self._send_raw({"jsonrpc": "2.0", "id": req_id, "error": err}, timeout=timeout)

    # -- Protocol lifecycle & v2 typed helpers --

    def initialize(
        self,
        *,
        client_name: str = DEFAULT_CLIENT_NAME,
        client_version: str = DEFAULT_CLIENT_VERSION,
        experimental_api: bool = True,
        timeout: float = 15.0,
    ) -> Dict[str, Any]:
        deadline = time.monotonic() + max(0.01, float(timeout))
        params = {
            "clientInfo": {
                "name": client_name,
                "version": client_version,
            },
            "capabilities": {
                "experimentalApi": bool(experimental_api),
            },
        }
        result = self.request("initialize", params, timeout=max(0.01, deadline - time.monotonic()))
        rem = max(0.01, deadline - time.monotonic())
        self.notify("initialized", timeout=rem)
        return result if isinstance(result, dict) else {}

    def thread_start(
        self,
        cwd: Optional[str] = None,
        model: Optional[str] = None,
        approval_policy: Optional[Union[str, Dict[str, Any]]] = None,
        sandbox: Optional[str] = None,
        service_tier: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
        developer_instructions: Optional[str] = None,
        ephemeral: bool = False,
        *,
        timeout: float = 30.0,
    ) -> Tuple[str, Dict[str, Any]]:
        params: Dict[str, Any] = {}
        if cwd is not None:
            params["cwd"] = cwd
        if model is not None:
            params["model"] = model
        if approval_policy is not None:
            params["approvalPolicy"] = approval_policy
        if sandbox is not None:
            params["sandbox"] = sandbox
        if service_tier is not None:
            params["serviceTier"] = service_tier
        if config is not None:
            params["config"] = config
        if isinstance(developer_instructions, str) and developer_instructions.strip():
            params["developerInstructions"] = developer_instructions.strip()
        if ephemeral:
            params["ephemeral"] = True

        resp = self.request("thread/start", params, timeout=timeout)
        if not isinstance(resp, dict):
            raise AppServerError(f"Unexpected thread/start response: {resp!r}")
        thread = resp.get("thread")
        tid = thread.get("id") if isinstance(thread, dict) else None
        if not isinstance(tid, str) or not tid.strip():
            raise AppServerError(f"thread/start response missing thread.id: {resp!r}")
        return tid.strip(), resp

    def thread_resume(
        self,
        thread_id: str,
        cwd: Optional[str] = None,
        model: Optional[str] = None,
        approval_policy: Optional[Union[str, Dict[str, Any]]] = None,
        sandbox: Optional[str] = None,
        service_tier: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
        developer_instructions: Optional[str] = None,
        *,
        timeout: float = 30.0,
    ) -> Tuple[str, Dict[str, Any]]:
        params: Dict[str, Any] = {"threadId": thread_id}
        if cwd is not None:
            params["cwd"] = cwd
        if model is not None:
            params["model"] = model
        if approval_policy is not None:
            params["approvalPolicy"] = approval_policy
        if sandbox is not None:
            params["sandbox"] = sandbox
        if service_tier is not None:
            params["serviceTier"] = service_tier
        if config is not None:
            params["config"] = config
        if isinstance(developer_instructions, str) and developer_instructions.strip():
            params["developerInstructions"] = developer_instructions.strip()

        resp = self.request("thread/resume", params, timeout=timeout)
        if not isinstance(resp, dict):
            raise AppServerError(f"Unexpected thread/resume response: {resp!r}")
        thread = resp.get("thread")
        tid = thread.get("id") if isinstance(thread, dict) else None
        if not isinstance(tid, str) or not tid.strip():
            raise AppServerError(f"thread/resume response missing thread.id: {resp!r}")
        tid = tid.strip()
        if tid != thread_id:
            raise AppServerError(
                f"thread/resume returned mismatched thread.id: expected {thread_id!r}, got {tid!r}"
            )
        return tid, resp

    def thread_read(
        self,
        thread_id: str,
        *,
        include_turns: bool = True,
        timeout: float = 10.0,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "threadId": thread_id,
            "includeTurns": bool(include_turns),
        }
        resp = self.request("thread/read", params, timeout=timeout)
        if not isinstance(resp, dict) or not isinstance(resp.get("thread"), dict):
            raise AppServerError(f"Unexpected thread/read response: {resp!r}")
        return resp

    def thread_inject_items(
        self, thread_id: str, items: Sequence[Dict[str, Any]], *, timeout: float = 30.0,
    ) -> Dict[str, Any]:
        thread_id = _required_text(thread_id, "thread_id")
        _validate_inject_items(items)
        return self.request("thread/inject_items", {"threadId": thread_id, "items": list(items)},
                            timeout=timeout)

    def thread_fork(
        self, thread_id: str, *, last_turn_id: Optional[str] = None,
        cwd: Optional[str] = None, developer_instructions: Optional[str] = None,
        model: Optional[str] = None, sandbox: Optional[str] = None,
        approval_policy: Optional[Union[str, Dict[str, Any]]] = None,
        service_tier: Optional[str] = None, config: Optional[Dict[str, Any]] = None,
        ephemeral: bool = False, exclude_turns: Optional[bool] = None,
        timeout: float = 30.0,
    ) -> Tuple[str, Dict[str, Any]]:
        thread_id = _required_text(thread_id, "thread_id")
        params = {
            "threadId": thread_id, "lastTurnId": last_turn_id, "cwd": cwd,
            "developerInstructions": developer_instructions, "model": model,
            "sandbox": sandbox, "approvalPolicy": approval_policy,
            "serviceTier": service_tier, "config": config, "ephemeral": ephemeral,
            "excludeTurns": exclude_turns,
        }
        resp = self.request("thread/fork", {k: v for k, v in params.items() if v is not None},
                            timeout=timeout)
        thread = resp.get("thread") if isinstance(resp, dict) else None
        tid = thread.get("id") if isinstance(thread, dict) else None
        if not isinstance(tid, str) or not tid.strip() or tid.strip() == thread_id:
            raise AppServerError("thread/fork must return a distinct new thread.id")
        return tid.strip(), resp

    def turn_start(
        self,
        thread_id: str,
        input_items: Sequence[Dict[str, Any]],
        cwd: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        service_tier: Optional[str] = None,
        approval_policy: Optional[Union[str, Dict[str, Any]]] = None,
        sandbox_policy: Optional[Dict[str, Any]] = None,
        output_schema: Optional[Dict[str, Any]] = None,
        disabled_plugin_ids: Optional[Sequence[str]] = None,
        *,
        timeout: float = 30.0,
        _send_wrapper: Optional[Callable[[Callable[[], None]], None]] = None,
        _write_timeout: Optional[float] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        validated_plugins = validate_disabled_plugin_ids(disabled_plugin_ids)
        params: Dict[str, Any] = {
            "threadId": thread_id,
            "input": list(input_items),
        }
        if cwd is not None:
            params["cwd"] = cwd
        if model is not None:
            params["model"] = model
        if effort is not None:
            params["effort"] = effort
        if service_tier is not None:
            params["serviceTier"] = service_tier
        if approval_policy is not None:
            params["approvalPolicy"] = approval_policy
        if sandbox_policy is not None:
            params["sandboxPolicy"] = sandbox_policy
        if output_schema is not None:
            params["outputSchema"] = output_schema
        if validated_plugins is not None:
            params["disabledPluginIds"] = validated_plugins

        resp = self.request(
            "turn/start",
            params,
            timeout=timeout,
            _send_wrapper=_send_wrapper,
            _write_timeout=_write_timeout,
        )
        if not isinstance(resp, dict):
            raise AppServerError(f"Unexpected turn/start response: {resp!r}")
        turn = resp.get("turn")
        turn_id = turn.get("id") if isinstance(turn, dict) else None
        if not isinstance(turn_id, str) or not turn_id.strip():
            raise AppServerError(f"turn/start response missing turn.id: {resp!r}")
        return turn_id.strip(), resp

    def turn_steer(
        self,
        thread_id: str,
        expected_turn_id: str,
        input_items: Sequence[Dict[str, Any]],
        *,
        timeout: float = 30.0,
        client_user_message_id: Optional[str] = None,
        _write_timeout: Optional[float] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        params: Dict[str, Any] = {
            "threadId": thread_id,
            "expectedTurnId": expected_turn_id,
            "input": list(input_items),
        }
        if isinstance(client_user_message_id, str) and client_user_message_id.strip():
            params["clientUserMessageId"] = client_user_message_id.strip()
        resp = self.request("turn/steer", params, timeout=timeout, _write_timeout=_write_timeout)
        if not isinstance(resp, dict):
            raise AppServerError(f"Unexpected turn/steer response: {resp!r}")
        turn_id = resp.get("turnId")
        if not isinstance(turn_id, str) or not turn_id.strip():
            raise AppServerError(f"turn/steer response missing turnId: {resp!r}")
        turn_id = turn_id.strip()
        if turn_id != expected_turn_id:
            raise AppServerError(
                f"turn/steer returned mismatched turnId: expected {expected_turn_id!r}, got {turn_id!r}"
            )
        return turn_id, resp

    def turn_interrupt(
        self,
        thread_id: str,
        turn_id: str,
        *,
        timeout: float = 15.0,
    ) -> Dict[str, Any]:
        params = {
            "threadId": thread_id,
            "turnId": turn_id,
        }
        resp = self.request("turn/interrupt", params, timeout=timeout)
        return resp if isinstance(resp, dict) else {}

    def model_list(
        self,
        *,
        include_hidden: Optional[bool] = None,
        limit: Optional[int] = None,
        model_provider: Optional[str] = None,
        timeout: float = 15.0,
    ) -> List[Dict[str, Any]]:
        models: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        seen_cursors: Set[str] = set()
        while True:
            params: Dict[str, Any] = {}
            if cursor is not None:
                params["cursor"] = cursor
            if include_hidden is not None:
                params["includeHidden"] = bool(include_hidden)
            if limit is not None:
                params["limit"] = int(limit)
            if model_provider is not None:
                params["modelProvider"] = model_provider
            resp = self.request("model/list", params, timeout=timeout)
            if not isinstance(resp, dict):
                break
            page = resp.get("data")
            if isinstance(page, list):
                for item in page:
                    if isinstance(item, dict):
                        models.append(item)
            next_cursor = resp.get("nextCursor")
            if (
                not isinstance(next_cursor, str)
                or not next_cursor
                or next_cursor in seen_cursors
            ):
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return models

    # -- Reader loop & teardown --

    def drain_notifications(self, timeout: float = 1.0) -> bool:
        """Wake the reader and wait until it finishes all currently readable lines."""
        self._reader_drained.clear()
        if self._eof_event.is_set():
            return self._eof_error is None
        self._signal_read_wakeup()
        drained = self._reader_drained.wait(timeout) or self._eof_event.is_set()
        return drained and self._eof_error is None

    def _iter_raw_lines(self) -> Any:
        buf = bytearray()
        while not self._stop_event.is_set():
            wake_r = self._read_wake_r
            if self._proc is not None:
                stdout = self._proc.stdout
                if stdout is None or stdout.closed:
                    raise AppServerTransportError("App-server stdout closed before EOF")
                rfd = stdout.fileno()
            elif self._sock is not None:
                rfd = self._sock.fileno()
            else:
                raise AppServerTransportError("Missing app-server reader transport")

            rlist_in = [rfd] + ([wake_r] if wake_r is not None else [])
            rlist, _, _ = select.select(rlist_in, [], [], 0.25)

            if self._stop_event.is_set():
                break
            if not rlist:
                continue
            if rfd not in rlist:
                # Leave the wake byte pending while rfd is readable. Reaching
                # here means callbacks for the previous batch have also returned.
                if wake_r is not None:
                    try:
                        os.read(wake_r, 4096)
                    except OSError:
                        pass
                    self._reader_drained.set()
                if self._stop_event.is_set() or self._eof_event.is_set():
                    break
                continue

            try:
                if self._proc is not None:
                    chunk = os.read(rfd, 65536)
                else:
                    assert self._sock is not None
                    chunk = self._sock.recv(65536)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
                raise

            if not chunk:
                if buf and not self._closing:
                    yield bytes(buf)
                break
            # During graceful stdio:// close, keep draining stdout to EOF without
            # buffering/dispatching post-close trailing notifications.
            if self._closing:
                buf.clear()
                continue
            buf.extend(chunk)
            while True:
                nl = buf.find(b"\n")
                if nl < 0:
                    break
                line = bytes(buf[: nl + 1])
                del buf[: nl + 1]
                yield line

    def _reader_loop(self) -> None:
        eof_exc: Optional[Exception] = None
        try:
            for raw_bytes in self._iter_raw_lines():
                if self._closing or self._stop_event.is_set():
                    continue
                text = raw_bytes.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                self._dispatch_message(msg)
        except Exception as exc:
            if not self._closed and not self._closing:
                eof_exc = exc
        finally:
            if self._eof_error is None:
                self._eof_error = eof_exc
            self._eof_event.set()
            self._reader_drained.set()
            # Wake every pending request immediately so callers never wait until timeout
            err_to_report = self._eof_error or AppServerTransportError(
                "App-server closed connection (EOF)"
            )
            self._fail_all_pending(err_to_report)
            if self._on_eof is not None:
                try:
                    self._on_eof(self._eof_error)
                except Exception:
                    pass

    def _dispatch_message(self, msg: Dict[str, Any]) -> None:
        has_id = "id" in msg and msg["id"] is not None
        has_method = isinstance(msg.get("method"), str)

        # 1. Response to a client request
        if has_id and not has_method and ("result" in msg or "error" in msg):
            req_id = msg["id"]
            with self._pending_lock:
                pend = self._pending.pop(req_id, None)
            if pend is not None:
                if "error" in msg and msg["error"] is not None:
                    pend.error = (
                        msg["error"]
                        if isinstance(msg["error"], dict)
                        else {"code": -32000, "message": str(msg["error"])}
                    )
                else:
                    pend.result = msg.get("result")
                    if pend.on_result is not None:
                        try:
                            pend.on_result(pend.result)
                        except Exception:
                            pass
                pend.event.set()
            return

        # 2. Bidirectional ServerRequest (server -> client, expects response)
        if has_id and has_method:
            req_id = msg["id"]
            method = msg["method"]
            params = msg.get("params")
            if self._on_server_request is not None:
                try:
                    self._on_server_request(req_id, method, params)
                except Exception as exc:
                    try:
                        self.respond_error(
                            req_id, -32603, f"Client server-request handler error: {exc}"
                        )
                    except AppServerError:
                        pass
            else:
                exp_tid, exp_turn = self.get_approval_scope()
                result, err = handle_server_request(
                    method,
                    params,
                    mode=self.mode,
                    approval_policy=self.approval_policy,
                    expected_thread_id=exp_tid,
                    expected_turn_id=exp_turn,
                )
                try:
                    if err is not None:
                        self.respond_error(req_id, err[0], err[1])
                    else:
                        self.respond(req_id, result)
                except AppServerError:
                    pass
            return

        # 3. ServerNotification
        if has_method:
            method = msg["method"]
            params = msg.get("params")
            if self._on_notification is not None:
                try:
                    self._on_notification(method, params)
                except Exception as exc:
                    self._callback_error = exc
                    if self._on_callback_error is not None:
                        try:
                            self._on_callback_error(exc)
                        except Exception:
                            pass

    def close(
        self,
        terminate_timeout: float = 2.0,
        *,
        grace_timeout: Optional[float] = None,
    ) -> Optional[int]:
        with self._close_lock:
            already_closing = self._closing
            self._closing = True
            if self._proc is None:
                # unix:// (or no child): stop reader immediately
                self._closed = True
                self._stop_event.set()

        # Wake any blocked writer immediately (for stdio://, keep reader draining stdout!)
        self._signal_write_wakeup()
        if self._proc is None:
            self._signal_read_wakeup()
        self._fail_all_pending(AppServerTransportError("App-server client closed"))

        # Acquire _write_lock briefly so an active writer finishes exiting before closing FDs;
        # never deadlock even if something wedged.
        lock_acquired = self._write_lock.acquire(timeout=0.25)
        try:
            self._close_write_transport()
        finally:
            if lock_acquired:
                self._write_lock.release()

        if not already_closing and self._proc is not None:
            proc = self._proc
            grace = max(
                0.05,
                float(terminate_timeout if grace_timeout is None else grace_timeout),
            )
            in_reader = threading.current_thread() is self._reader_thread
            # Keep reader thread actively draining proc.stdout to EOF while waiting for
            # the child to flush trailing notifications and exit cleanly after stdin EOF.
            grace_deadline = time.monotonic() + grace
            if in_reader:
                if proc.poll() is None:
                    try:
                        proc.wait(timeout=grace)
                    except subprocess.TimeoutExpired:
                        pass
            else:
                while time.monotonic() < grace_deadline:
                    exited = proc.poll() is not None
                    eof_reached = self._eof_event.is_set()
                    if exited and eof_reached:
                        break
                    rem = grace_deadline - time.monotonic()
                    if rem <= 0:
                        break
                    if not eof_reached:
                        self._eof_event.wait(timeout=min(0.05, rem))
                    else:
                        try:
                            proc.wait(timeout=min(0.05, rem))
                        except subprocess.TimeoutExpired:
                            pass

            if proc.poll() is None:
                try:
                    workspace.signal_owned_child(proc, signal.SIGTERM, self._proc_start)
                except OSError:
                    pass
                term_deadline = time.monotonic() + max(0.1, float(terminate_timeout))
                while time.monotonic() < term_deadline:
                    if proc.poll() is not None:
                        break
                    rem = term_deadline - time.monotonic()
                    if rem <= 0:
                        break
                    try:
                        proc.wait(timeout=min(0.05, rem))
                    except subprocess.TimeoutExpired:
                        pass

            if proc.poll() is None or workspace.group_identity(proc.pid, self._proc_start) == "alive":
                try:
                    workspace.signal_owned_child(proc, signal.SIGKILL, self._proc_start)
                except OSError:
                    pass
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass

            self._exit_code = proc.returncode

            # Stop reader thread now that child has exited (or been killed) and stdout drained
            with self._close_lock:
                self._closed = True
                self._stop_event.set()
            self._signal_read_wakeup()

            if (
                self._reader_thread is not None
                and self._reader_thread.is_alive()
                and not in_reader
            ):
                self._reader_thread.join(timeout=2.0)

            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
        else:
            with self._close_lock:
                self._closed = True
                self._stop_event.set()
            self._signal_read_wakeup()
            if (
                self._reader_thread is not None
                and self._reader_thread.is_alive()
                and threading.current_thread() is not self._reader_thread
            ):
                self._reader_thread.join(timeout=2.0)

        if self._stderr_fh is not None:
            try:
                self._stderr_fh.close()
            except OSError:
                pass
            self._stderr_fh = None

        # Close wakeup pipes only after reader is done and no writer is using them
        if self._reader_thread is None or not self._reader_thread.is_alive():
            if self._write_lock.acquire(timeout=0.1):
                try:
                    self._close_wake_pipe()
                finally:
                    self._write_lock.release()

        return self._exit_code


_VALID_THREAD_STATUS_TYPES = frozenset({"idle", "notLoaded", "systemError", "active"})
VALID_THREAD_ACTIVE_FLAGS = frozenset({"waitingOnApproval", "waitingOnUserInput"})


def _extract_valid_turn_ids(thread_obj: Any) -> Optional[List[str]]:
    """Extract validated turn IDs from a thread object, or None if `turns` is missing/invalid."""
    if not isinstance(thread_obj, dict):
        return None
    raw_turns = thread_obj.get("turns")
    if not isinstance(raw_turns, list):
        return None
    ids: List[str] = []
    for item in raw_turns:
        if not isinstance(item, dict):
            return None
        tid_val = item.get("id")
        if not isinstance(tid_val, str) or not tid_val.strip():
            return None
        ids.append(tid_val.strip())
    return ids


def probe_unix_turn_status(
    listen_url: str,
    thread_id: str,
    turn_id: Optional[str] = None,
    timeout: float = 5.0,
    *,
    pre_submit_turn_ids: Optional[Sequence[str]] = None,
    submit_uncertain: bool = False,
) -> Dict[str, Any]:
    """Connect to a `unix://` app-server daemon and query `thread/read` to verify turn status.

    Always connects in `mode="read-only"` so any server approval/permission
    request received on the probe connection is unconditionally declined.

    Enforces exact v2 `ThreadStatus` object schema:
      - `thread.status` MUST be a dict with exact `type` in
        `{"idle", "notLoaded", "systemError", "active"}` (no stripping).
      - When `type == "active"`, `activeFlags` MUST be present and be a list
        of exact v2 enum values (`{"waitingOnApproval", "waitingOnUserInput"}`).
    When `submit_uncertain=True` and `turn_id` is None:
      - If `pre_submit_turn_ids` is None (unknown baseline), returns
        `terminal=False, reason="in_flight_submit_baseline_unknown"`.
      - Otherwise, an idle/non-active thread without any NEW turn ID beyond
        `pre_submit_turn_ids` cannot exclude a queued `turn/start` on the daemon,
        so returns `terminal=False, reason="in_flight_submit_unconfirmed"`.
    """
    norm_turn_id = (
        turn_id.strip()
        if isinstance(turn_id, str) and turn_id.strip()
        else None
    )
    base: Dict[str, Any] = {
        "ok": False,
        "reachable": False,
        "threadId": thread_id,
        "turnId": norm_turn_id,
        "turnFound": False,
        "turnStatus": None,
        "threadStatus": None,
        "active": None,
        "terminal": False,
        "protocolError": False,
        "reason": None,
        "error": None,
    }
    try:
        listen_url = validate_unix_app_server_url(listen_url)
    except ValueError as exc:
        base["error"] = str(exc)
        return base
    if not isinstance(thread_id, str) or not thread_id.strip():
        base["error"] = "thread_id is required"
        return base

    deadline = time.monotonic() + max(0.2, float(timeout))
    client: Optional[AppServerClient] = None
    try:
        client = AppServerClient(
            listen_url=listen_url,
            mode="read-only",
            connect_timeout=max(0.1, deadline - time.monotonic()),
        )
        client.initialize(timeout=max(0.1, deadline - time.monotonic()))
        resp = client.thread_read(
            thread_id,
            include_turns=True,
            timeout=max(0.1, deadline - time.monotonic()),
        )
    except AppServerRpcError as exc:
        base["reachable"] = True
        base["code"] = exc.code
        base["error"] = str(exc)
        return base
    except (AppServerError, OSError, ValueError) as exc:
        base["error"] = str(exc)
        return base
    finally:
        if client is not None:
            try:
                client.close(terminate_timeout=0.5)
            except Exception:
                pass

    thread = resp.get("thread")
    if not isinstance(thread, dict) or thread.get("id") != thread_id:
        base["reachable"] = True
        base["protocolError"] = True
        base["error"] = "invalid_thread_schema"
        return base

    status_obj = thread.get("status")
    status_valid = False
    thread_status: Optional[str] = None
    if isinstance(status_obj, dict):
        raw_type = status_obj.get("type")
        if isinstance(raw_type, str) and raw_type in _VALID_THREAD_STATUS_TYPES:
            if raw_type == "active":
                if "activeFlags" in status_obj:
                    raw_flags = status_obj.get("activeFlags")
                    if isinstance(raw_flags, list) and all(
                        isinstance(f, str) and f in VALID_THREAD_ACTIVE_FLAGS
                        for f in raw_flags
                    ):
                        thread_status = raw_type
                        status_valid = True
            else:
                if "activeFlags" not in status_obj:
                    thread_status = raw_type
                    status_valid = True

    if not status_valid or thread_status is None:
        base["reachable"] = True
        base["protocolError"] = True
        base["error"] = "invalid_thread_schema"
        return base

    raw_turns = thread.get("turns")
    if not isinstance(raw_turns, list):
        base["reachable"] = True
        base["threadStatus"] = thread_status
        base["protocolError"] = True
        base["error"] = "invalid_thread_schema"
        return base

    for t in raw_turns:
        if (
            not isinstance(t, dict)
            or not isinstance(t.get("id"), str)
            or not t.get("id", "").strip()
            or not isinstance(t.get("status"), str)
            or not t.get("status", "").strip()
            or not isinstance(t.get("items"), list)
        ):
            base["reachable"] = True
            base["threadStatus"] = thread_status
            base["protocolError"] = True
            base["error"] = "invalid_thread_schema"
            return base

    turns_list = raw_turns
    thread_active = thread_status == "active"
    thread_confirmed_non_active = thread_status in ("idle", "notLoaded", "systemError")
    any_non_terminal_turn = any(
        t.get("status") not in _VALID_TERMINAL_TURN_STATUSES
        for t in turns_list
    )

    turn_found = False
    turn_status: Optional[str] = None
    reason: Optional[str] = None
    error_out: Optional[str] = None
    if norm_turn_id is not None:
        for t in turns_list:
            if t.get("id") == norm_turn_id:
                turn_found = True
                turn_status = t.get("status")
                break
        if turn_found:
            matched_terminal = turn_status in _VALID_TERMINAL_TURN_STATUSES
            if (
                thread_active
                or any_non_terminal_turn
                or not matched_terminal
                or not thread_confirmed_non_active
            ):
                active: Optional[bool] = True if (
                    thread_active
                    or any_non_terminal_turn
                    or turn_status in ("inProgress", "running", "pending")
                ) else None
                terminal = False
            else:
                active = False
                terminal = True
        else:
            terminal = False
            active = True if (thread_active or any_non_terminal_turn) else None
    else:
        # When turn_id is unknown (None), inspect thread status AND every turn:
        # any active thread status or any non-terminal/inProgress turn MUST block unlock!
        first_non_terminal_status: Optional[str] = None
        for t in turns_list:
            st = t.get("status")
            if st not in _VALID_TERMINAL_TURN_STATUSES:
                first_non_terminal_status = st
                break
        if first_non_terminal_status is not None:
            turn_status = first_non_terminal_status
        elif turns_list:
            turn_status = turns_list[-1].get("status")

        if thread_active or any_non_terminal_turn:
            active = True
            terminal = False
        elif thread_confirmed_non_active:
            if submit_uncertain:
                if (
                    pre_submit_turn_ids is None
                    or not isinstance(pre_submit_turn_ids, (list, tuple, set, frozenset))
                ):
                    active = None
                    terminal = False
                    reason = "in_flight_submit_baseline_unknown"
                    error_out = "in_flight_submit_baseline_unknown"
                else:
                    known_pre_ids_list: List[str] = []
                    baseline_valid = True
                    for x in pre_submit_turn_ids:
                        if isinstance(x, str) and x.strip():
                            known_pre_ids_list.append(x.strip())
                        else:
                            baseline_valid = False
                            break
                    if not baseline_valid:
                        active = None
                        terminal = False
                        reason = "in_flight_submit_baseline_unknown"
                        error_out = "in_flight_submit_baseline_unknown"
                    else:
                        known_pre_ids: Set[str] = set(known_pre_ids_list)
                        has_new_turn = any(
                            isinstance(t.get("id"), str) and t["id"].strip() not in known_pre_ids
                            for t in turns_list
                        )
                        if has_new_turn:
                            active = False
                            terminal = True
                        else:
                            active = None
                            terminal = False
                            reason = "in_flight_submit_unconfirmed"
                            error_out = "in_flight_submit_unconfirmed"
            else:
                active = False
                terminal = True
        else:
            active = None
            terminal = False

    return {
        "ok": True,
        "reachable": True,
        "threadId": thread_id,
        "turnId": norm_turn_id,
        "turnFound": turn_found,
        "turnStatus": turn_status,
        "threadStatus": thread_status,
        "active": active,
        "terminal": terminal,
        "protocolError": False,
        "reason": reason,
        "error": error_out,
    }


# ---------------------------------------------------------------------------
# 3. Real-Time Notification Normalizer & Stream Writer
# ---------------------------------------------------------------------------


def _normalize_v2_item_to_exec(item: Dict[str, Any]) -> Dict[str, Any]:
    """Convert a v2 `ThreadItem` dict into an `exec --json`-compatible item dict."""
    raw_type = str(item.get("type") or "")
    exec_type = V2_ITEM_TYPE_TO_EXEC.get(raw_type) or _camel_to_snake(raw_type)
    out: Dict[str, Any] = {"type": exec_type}
    if "id" in item:
        out["id"] = item["id"]

    if raw_type == "agentMessage":
        out["text"] = item.get("text") or ""
        if item.get("phase") is not None:
            out["phase"] = item["phase"]
    elif raw_type == "commandExecution":
        out["command"] = item.get("command") or ""
        if item.get("cwd") is not None:
            out["cwd"] = item["cwd"]
        if item.get("status") is not None:
            out["status"] = item["status"]
        if item.get("exitCode") is not None:
            out["exit_code"] = item["exitCode"]
        if item.get("aggregatedOutput") is not None:
            out["aggregated_output"] = item["aggregatedOutput"]
    elif raw_type == "fileChange":
        raw_changes = item.get("changes")
        changes: List[Dict[str, Any]] = []
        if isinstance(raw_changes, list):
            for c in raw_changes:
                if isinstance(c, dict):
                    entry: Dict[str, Any] = {}
                    if "path" in c:
                        entry["path"] = c["path"]
                    if "kind" in c:
                        entry["kind"] = c["kind"]
                    changes.append(entry)
        out["changes"] = changes
        if item.get("status") is not None:
            out["status"] = item["status"]
    elif raw_type == "mcpToolCall":
        if item.get("server") is not None:
            out["server"] = item["server"]
        if item.get("tool") is not None:
            out["tool"] = item["tool"]
        if item.get("status") is not None:
            out["status"] = item["status"]
        if item.get("error") is not None:
            out["error"] = item["error"]
    elif raw_type == "webSearch":
        out["query"] = item.get("query") or ""
    elif raw_type == "reasoning":
        summary = item.get("summary")
        content = item.get("content")
        if isinstance(summary, list):
            joined = " ".join(str(s) for s in summary if s).strip()
            if joined:
                out["summary"] = joined
        elif isinstance(summary, str) and summary.strip():
            out["summary"] = summary.strip()
        if isinstance(content, list):
            joined_c = "\n".join(str(s) for s in content if s).strip()
            if joined_c:
                out["text"] = joined_c
        elif isinstance(content, str) and content.strip():
            out["text"] = content.strip()
    elif raw_type == "plan":
        if item.get("text") is not None:
            out["text"] = item["text"]
    elif raw_type == "collabAgentToolCall":
        out["tool"] = item.get("tool") or "subagent"
        if item.get("status") is not None:
            out["status"] = item["status"]
    else:
        for k, v in item.items():
            if k not in ("type", "id"):
                out[k] = v

    return out


def extract_tool_label_from_v2_item(item: Dict[str, Any]) -> Optional[str]:
    """Produce a concise lastTool label matching agy2codex's exec format."""
    itype = item.get("type")
    if itype == "commandExecution":
        cmd = item.get("command") or ""
        if isinstance(cmd, list):
            cmd = " ".join(str(x) for x in cmd)
        if isinstance(cmd, str) and cmd.strip():
            return f"cmd: {_truncate(_unwrap_shell_command(cmd), 56)}"
        return "cmd: shell"

    if itype == "fileChange":
        changes = item.get("changes")
        paths: List[str] = []
        if isinstance(changes, list):
            for c in changes:
                if isinstance(c, dict) and isinstance(c.get("path"), str):
                    paths.append(os.path.basename(c["path"]))
                elif isinstance(c, str):
                    paths.append(os.path.basename(c))
        if paths:
            head = paths[0]
            suffix = f" (+{len(paths) - 1})" if len(paths) > 1 else ""
            return _truncate(f"edit: {head}{suffix}", 60)
        return "edit: file"

    if itype == "mcpToolCall":
        server = item.get("server")
        tool = item.get("tool")
        if isinstance(server, str) and isinstance(tool, str):
            return _truncate(f"mcp: {server}.{tool}", 60)
        if isinstance(tool, str):
            return _truncate(f"mcp: {tool}", 60)
        return "mcp: tool"

    if itype == "webSearch":
        q = item.get("query") or ""
        if isinstance(q, str) and q.strip():
            return f"search: {_truncate(q, 52)}"
        return "search"

    if itype == "reasoning":
        summary = item.get("summary")
        text = ""
        if isinstance(summary, list):
            text = " ".join(str(s) for s in summary if s).strip()
        elif isinstance(summary, str):
            text = summary.strip()
        if not text:
            content = item.get("content")
            if isinstance(content, list):
                text = " ".join(str(s) for s in content if s).strip()
            elif isinstance(content, str):
                text = content.strip()
        if text:
            return f"thinking: {_truncate(text, 48)}"
        return "thinking"

    if itype == "plan":
        return "planning"

    if itype == "collabAgentToolCall":
        tool = item.get("tool") or "subagent"
        return _truncate(f"collab: {tool}", 56)

    if itype == "dynamicToolCall":
        tool = item.get("tool") or "tool"
        return _truncate(f"tool: {tool}", 56)

    return None


def _phase_for_v2_item(item: Dict[str, Any]) -> Optional[str]:
    itype = item.get("type")
    if itype == "commandExecution":
        return "executing_command"
    if itype == "fileChange":
        return "editing_files"
    if itype == "mcpToolCall":
        return "calling_mcp"
    if itype == "webSearch":
        return "searching_web"
    if itype == "reasoning":
        return "thinking"
    if itype == "plan":
        return "planning"
    if itype == "agentMessage":
        return "responding"
    return None


def _extract_turn_error_message(error_obj: Any) -> Optional[str]:
    if isinstance(error_obj, dict):
        msg = error_obj.get("message")
        details = error_obj.get("additionalDetails")
        if isinstance(msg, str) and msg.strip():
            full = msg.strip()
            if isinstance(details, str) and details.strip():
                full = f"{full}: {details.strip()}"
            return _truncate(full, 240)
    elif isinstance(error_obj, str) and error_obj.strip():
        return _truncate(error_obj.strip(), 240)
    return None


class _TurnState:
    __slots__ = (
        "steers", "observed_messages", "_server_echoed_client_id",
        "_saw_user_message_without_client_id",
        "delta_buffers",
        "delta_order",
        "item_phases",
        "unmarked_agent_message",
        "final_answer_message",
        "completed_turn",
    )

    def __init__(self) -> None:
        self.steers: Dict[str, Dict[str, Any]] = {}
        self.observed_messages: Dict[str, Tuple[Any, str]] = {}
        self._server_echoed_client_id = False
        self._saw_user_message_without_client_id = False
        self.delta_buffers: Dict[str, List[str]] = {}
        self.delta_order: List[str] = []
        self.item_phases: Dict[str, str] = {}
        self.unmarked_agent_message: Optional[str] = None
        self.final_answer_message: Optional[str] = None
        self.completed_turn: Optional[Dict[str, Any]] = None


_VALID_TERMINAL_TURN_STATUSES = frozenset({"completed", "interrupted", "failed"})
_EXCLUDED_FINAL_ANSWER_PHASES = frozenset({"commentary", "partial_answer"})
_MAX_EARLY_NOTIFICATIONS = 10000


def _is_confirmed_terminal_completion(
    comp_info: Optional[Dict[str, Any]],
    expected_thread_id: Optional[str] = None,
    expected_turn_id: Optional[str] = None,
) -> bool:
    """Return True ONLY when `comp_info` came from a valid, scope-matched terminal `turn/completed`."""
    if not isinstance(comp_info, dict):
        return False
    if comp_info.get("protocolError"):
        return False
    if comp_info.get("confirmedTerminal") is False:
        return False
    raw_status = comp_info.get("status")
    if not isinstance(raw_status, str) or raw_status not in _VALID_TERMINAL_TURN_STATUSES:
        return False
    tid = comp_info.get("threadId")
    turn_id = comp_info.get("turnId")
    if not isinstance(tid, str) or not tid.strip():
        return False
    if not isinstance(turn_id, str) or not turn_id.strip():
        return False
    if expected_thread_id is not None and tid != expected_thread_id:
        return False
    if expected_turn_id is not None and turn_id != expected_turn_id:
        return False
    return True


class NotificationNormalizer:
    """Normalizes app-server notifications into exec-compat JSONL + stream.jsonl.

    Strictly isolates all text/delta/item/completion buffers by `(thread_id, turn_id)`,
    buffers early notifications arriving while `turn/start` is in flight until
    `bind_turn(thread_id, turn_id)` is called, excludes `commentary` and
    `partial_answer` phases from final-answer extraction, and decouples in-memory
    state updates from best-effort JSONL log writes.
    """

    def __init__(
        self,
        *,
        round_num: int,
        round_events_file: Optional[Path] = None,
        master_events_file: Optional[Path] = None,
        stream_file: Optional[Path] = None,
        expected_thread_id: Optional[str] = None,
        defer_until_bound: bool = False,
    ) -> None:
        self.round_num = round_num
        self._dispatch_lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._state_lock = threading.Lock()

        self.io_errors: List[str] = []
        self._round_ev_fh = self._open_append(round_events_file)
        self._master_ev_fh = self._open_append(master_events_file)
        self._stream_fh = self._open_append(stream_file)

        self._thread_started_emitted = False
        self._turn_started_emitted: Set[Tuple[str, str]] = set()

        self._expected_thread_id: Optional[str] = expected_thread_id
        self._defer_until_bound: bool = bool(defer_until_bound)
        self._bound_turn_key: Optional[Tuple[str, str]] = None
        self._active_turn_key: Optional[Tuple[str, str]] = None
        self._early_notifications: List[Tuple[str, Dict[str, Any]]] = []

        self.thread_id: Optional[str] = expected_thread_id
        self.last_tool: Optional[str] = None
        self.phase: str = "starting"
        self.token_usage: Optional[Dict[str, Any]] = None
        self.latest_diff: Optional[str] = None
        self.latest_plan: Optional[List[Dict[str, Any]]] = None
        self.last_error: Optional[str] = None

        # Strictly scoped per-(thread_id, turn_id) state
        self._turn_states: Dict[Tuple[str, str], _TurnState] = {}
        self._compaction_keys: Set[Tuple[str, str, str]] = set()
        self.first_event_at: Optional[str] = None

    @property
    def compaction_count(self) -> int:
        with self._dispatch_lock:
            return len(self._compaction_keys)

    def _steer_scope(self) -> Optional[Tuple[str, str]]:
        with self._state_lock:
            return self._bound_turn_key or self._active_turn_key

    def _emit_delivery(self, receipt: Dict[str, Any]) -> None:
        self.write_stream_event({
            "type": "steer.delivery", **receipt, "itemId": receipt["observedItemId"],
        })

    def _resolve_delivery(self, ts: _TurnState, client_id: str) -> None:
        receipt = ts.steers.get(client_id)
        observed = ts.observed_messages.get(client_id)
        if receipt and observed and receipt["observationOutcome"] != "delivered":
            receipt.update(observationOutcome="delivered", observedItemId=observed[0],
                           observedAt=observed[1])
            self._emit_delivery(receipt)

    def _observe_item(self, key: Tuple[str, str], item: Dict[str, Any], *, completed: bool) -> None:
        """Called under _dispatch_lock, independently of progress callbacks."""
        if completed and item.get("type") == "contextCompaction":
            item_id = item.get("id")
            if isinstance(item_id, str) and item_id.strip():
                self._compaction_keys.add((*key, item_id.strip()))
        if item.get("type") != "userMessage":
            return
        with self._state_lock:
            ts = self._get_or_create_turn_state_locked(key)
        client_id = item.get("clientId")
        if not isinstance(client_id, str) or not client_id.strip():
            ts._saw_user_message_without_client_id = True
            return
        client_id = client_id.strip()
        ts._server_echoed_client_id = True
        ts.observed_messages.setdefault(client_id, (item.get("id"), now_iso()))
        self._resolve_delivery(ts, client_id)

    def register_steer_attempt(self, client_id: str) -> Dict[str, Any]:
        client_id = _required_text(client_id, "client_id")
        with self._dispatch_lock:
            key = self._steer_scope()
            if key is None:
                raise ValueError("No active turn")
            ts = self._turn_states[key]
            if client_id in ts.steers:
                raise ValueError("Duplicate steer clientId")
            receipt = {
                "clientId": client_id, "threadId": key[0], "turnId": key[1],
                "rpcOutcome": "pending", "observationOutcome": "pending",
                "observedItemId": None, "observedAt": None, "error": None, "code": None,
            }
            ts.steers[client_id] = receipt
            self._resolve_delivery(ts, client_id)
            return dict(receipt)

    def record_steer_rpc_outcome(
        self, client_id: str, rpc_outcome: str, *, error: Optional[str] = None,
        code: Optional[int] = None,
    ) -> Dict[str, Any]:
        if rpc_outcome not in ("acked", "rejected", "rpc_timeout", "disconnected"):
            raise ValueError("Invalid steer RPC outcome")
        with self._dispatch_lock:
            key = self._steer_scope()
            if key is None:
                raise ValueError("No active turn")
            ts = self._turn_states[key]
            receipt = ts.steers[client_id]
            receipt.update(rpcOutcome=rpc_outcome, error=error, code=code)
            if receipt["observationOutcome"] != "delivered":
                if rpc_outcome == "rejected":
                    receipt["observationOutcome"] = "not_observed"
                elif rpc_outcome in ("rpc_timeout", "disconnected"):
                    receipt["observationOutcome"] = "unverifiable"
            self._emit_delivery(receipt)
            return dict(receipt)

    def reconcile_steers_from_thread_items(self, items: Sequence[Dict[str, Any]]) -> None:
        with self._dispatch_lock:
            key = self._steer_scope()
            if key is not None:
                for item in items:
                    if isinstance(item, dict):
                        self._observe_item(key, item, completed=False)

    def get_steer_receipts(self) -> List[Dict[str, Any]]:
        with self._dispatch_lock:
            key = self._steer_scope()
            if key is None:
                return []
            return [dict(r) for r in self._turn_states[key].steers.values()]

    def finalize_steer_receipts(
        self, *, turn_completed_cleanly: bool, notifications_drained: bool = False,
        thread_items: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        with self._dispatch_lock:
            if thread_items is not None:
                self.reconcile_steers_from_thread_items(thread_items)
            key = self._steer_scope()
            if key is None:
                return []
            ts = self._turn_states[key]
            for receipt in ts.steers.values():
                if receipt["observationOutcome"] == "delivered":
                    continue
                rpc = receipt["rpcOutcome"]
                # Silence is inconclusive on servers that never echo client IDs.
                absent = rpc == "rejected" or (
                    rpc == "acked" and turn_completed_cleanly and ts._server_echoed_client_id
                    and (notifications_drained or thread_items is not None)
                )
                outcome = "not_observed" if absent else "unverifiable"
                if receipt["observationOutcome"] != outcome:
                    receipt["observationOutcome"] = outcome
                    self._emit_delivery(receipt)
            return self.get_steer_receipts()

    def _record_io_error(self, exc: OSError) -> None:
        if len(self.io_errors) < 32:
            self.io_errors.append(str(exc))

    def _open_append(self, path: Optional[Path]) -> Optional[Any]:
        if path is None:
            return None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            return path.open("a", encoding="utf-8")
        except OSError as exc:
            self._record_io_error(exc)
            return None

    def _get_or_create_turn_state_locked(self, key: Tuple[str, str]) -> _TurnState:
        ts = self._turn_states.get(key)
        if ts is None:
            ts = _TurnState()
            self._turn_states[key] = ts
        return ts

    def close(self) -> None:
        with self._io_lock:
            for attr in ("_round_ev_fh", "_master_ev_fh", "_stream_fh"):
                fh = getattr(self, attr, None)
                if fh is not None:
                    try:
                        fh.close()
                    except OSError:
                        pass
                    setattr(self, attr, None)

    def write_exec_event(self, event: Dict[str, Any]) -> None:
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._io_lock:
            if self._round_ev_fh is not None:
                try:
                    self._round_ev_fh.write(line)
                    self._round_ev_fh.flush()
                except OSError as exc:
                    self._record_io_error(exc)
            if self._master_ev_fh is not None:
                try:
                    self._master_ev_fh.write(line)
                    self._master_ev_fh.flush()
                except OSError as exc:
                    self._record_io_error(exc)

    def write_stream_event(self, event: Dict[str, Any]) -> None:
        payload = {"ts": now_iso(), "round": self.round_num}
        payload.update(event)
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._io_lock:
            if self._stream_fh is not None:
                try:
                    self._stream_fh.write(line)
                    self._stream_fh.flush()
                except OSError as exc:
                    self._record_io_error(exc)

    def set_phase(self, phase: str) -> None:
        with self._state_lock:
            self.phase = phase

    def set_expected_thread(self, thread_id: str) -> None:
        with self._state_lock:
            self._expected_thread_id = thread_id
            self.thread_id = thread_id

    def record_thread_ready(self, thread_id: str) -> None:
        should_emit = False
        with self._state_lock:
            self._expected_thread_id = thread_id
            self.thread_id = thread_id
            if not self._thread_started_emitted:
                self._thread_started_emitted = True
                should_emit = True
        if should_emit:
            self.write_exec_event({"type": "thread.started", "thread_id": thread_id})
            self.write_stream_event({"type": "thread.started", "threadId": thread_id})

    def record_turn_started(self, thread_id: str, turn_id: str) -> None:
        key = (thread_id, turn_id)
        should_emit = False
        with self._state_lock:
            self._get_or_create_turn_state_locked(key)
            if self._bound_turn_key is None:
                self._active_turn_key = key
            if key not in self._turn_started_emitted:
                self._turn_started_emitted.add(key)
                should_emit = True
            if self.phase in ("starting", "initializing", "thread_ready"):
                self.phase = "thinking"
            if self.last_tool is None:
                self.last_tool = "thinking"
        if should_emit:
            self.write_exec_event({"type": "turn.started", "turn_id": turn_id})
            self.write_stream_event(
                {"type": "turn.started", "threadId": thread_id, "turnId": turn_id}
            )

    def bind_turn(
        self,
        thread_id: str,
        turn_id: str,
    ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """Bind this normalizer strictly to `(thread_id, turn_id)` and replay matching early events."""
        with self._dispatch_lock:
            with self._state_lock:
                self._expected_thread_id = thread_id
                self.thread_id = thread_id
                self._bound_turn_key = (thread_id, turn_id)
                self._active_turn_key = (thread_id, turn_id)
                self._get_or_create_turn_state_locked((thread_id, turn_id))
                buffered = self._early_notifications
                self._early_notifications = []

            self.record_turn_started(thread_id, turn_id)

            any_progress = False
            completed_turn: Optional[Dict[str, Any]] = None
            for method, params in buffered:
                prog, comp = self._process_notification(method, params)
                if prog:
                    any_progress = True
                if comp is not None:
                    completed_turn = comp
            return any_progress, completed_turn

    def get_completed_turn(
        self,
        turn_id: str,
        thread_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        with self._state_lock:
            if thread_id is not None:
                ts = self._turn_states.get((thread_id, turn_id))
                return ts.completed_turn if ts is not None else None
            if self._bound_turn_key is not None and self._bound_turn_key[1] == turn_id:
                ts = self._turn_states.get(self._bound_turn_key)
                return ts.completed_turn if ts is not None else None
            if self.thread_id is not None:
                ts = self._turn_states.get((self.thread_id, turn_id))
                return ts.completed_turn if ts is not None else None
            return None

    def get_final_assistant_message(
        self,
        thread_id: Optional[str] = None,
        turn_id: Optional[str] = None,
    ) -> Optional[str]:
        with self._state_lock:
            key: Optional[Tuple[str, str]] = None
            if thread_id is not None and turn_id is not None:
                key = (thread_id, turn_id)
            elif self._bound_turn_key is not None:
                key = self._bound_turn_key
            elif self._active_turn_key is not None:
                key = self._active_turn_key
            if key is None:
                return None

            ts = self._turn_states.get(key)
            if ts is None:
                return None

            if ts.final_answer_message and ts.final_answer_message.strip():
                return ts.final_answer_message.strip()
            if ts.unmarked_agent_message and ts.unmarked_agent_message.strip():
                return ts.unmarked_agent_message.strip()
            for item_id in reversed(ts.delta_order):
                item_phase = ts.item_phases.get(item_id)
                if item_phase is not None and item_phase != "final_answer":
                    continue
                joined = "".join(ts.delta_buffers.get(item_id, ())).strip()
                if joined:
                    return joined
            return None

    def snapshot_status(self) -> Tuple[Optional[str], str, Optional[Dict[str, Any]]]:
        with self._state_lock:
            return self.last_tool, self.phase, self.token_usage

    @staticmethod
    def _extract_scope(method: str, p: Dict[str, Any]) -> Tuple[str, str]:
        raw_tid: Any
        if method == "thread/started":
            thread = p.get("thread")
            raw_tid = thread.get("id") if isinstance(thread, dict) else p.get("threadId")
        else:
            raw_tid = p.get("threadId")
        tid = raw_tid.strip() if isinstance(raw_tid, str) else ""

        raw_turn_id: Any
        if method in ("turn/started", "turn/completed"):
            turn = p.get("turn")
            raw_turn_id = turn.get("id") if isinstance(turn, dict) else p.get("turnId")
        else:
            raw_turn_id = p.get("turnId")
        turn_id = raw_turn_id.strip() if isinstance(raw_turn_id, str) else ""
        return tid, turn_id

    @staticmethod
    def _record_agent_message_item_locked(ts: _TurnState, item: Dict[str, Any], is_completed: bool) -> None:
        item_id = item.get("id")
        msg_phase = item.get("phase")
        if isinstance(item_id, str) and item_id and msg_phase is not None:
            ts.item_phases[item_id] = str(msg_phase)
        if not is_completed:
            return
        txt = item.get("text")
        if not isinstance(txt, str) or not txt.strip():
            return
        cleaned = txt.strip()
        if msg_phase == "final_answer":
            ts.final_answer_message = cleaned
        elif msg_phase is None:
            ts.unmarked_agent_message = cleaned
        # Explicitly exclude commentary, partial_answer, and any unknown non-None phase.

    def handle_notification(
        self,
        method: str,
        params: Any,
    ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """Process one app-server notification.

        Returns `(progress_changed, turn_completed_info_or_None)`.
        """
        p = params if isinstance(params, dict) else {}
        with self._dispatch_lock:
            if method == "thread/started":
                notif_tid, _ = self._extract_scope(method, p)
                with self._state_lock:
                    expected_tid = self._expected_thread_id
                if expected_tid and notif_tid and notif_tid != expected_tid:
                    return False, None
                if notif_tid:
                    self.record_thread_ready(notif_tid)
                return False, None

            with self._state_lock:
                defer = self._defer_until_bound and self._bound_turn_key is None
                expected_tid = self._expected_thread_id

            if defer:
                notif_tid, _ = self._extract_scope(method, p)
                if expected_tid and notif_tid and notif_tid != expected_tid:
                    return False, None
                with self._state_lock:
                    if len(self._early_notifications) >= _MAX_EARLY_NOTIFICATIONS:
                        self._early_notifications.pop(0)
                    self._early_notifications.append((method, p))
                return False, None

            return self._process_notification(method, p)

    def _process_notification(
        self,
        method: str,
        p: Dict[str, Any],
    ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        notif_tid, notif_turn_id = self._extract_scope(method, p)
        with self._state_lock:
            bound_key = self._bound_turn_key
            expected_tid = self._expected_thread_id

        # Strict thread/turn scope enforcement
        if method == "turn/completed":
            if bound_key is not None:
                exp_tid, exp_turn_id = bound_key
                if notif_tid and notif_tid != exp_tid:
                    return False, None
                if notif_turn_id and notif_turn_id != exp_turn_id:
                    return False, None
            elif expected_tid and notif_tid and notif_tid != expected_tid:
                return False, None

            turn_raw = p.get("turn")
            turn = turn_raw if isinstance(turn_raw, dict) else None
            raw_status = turn.get("status") if turn is not None else None
            raw_items = turn.get("items") if turn is not None else None
            valid_status = (
                isinstance(raw_status, str)
                and raw_status in _VALID_TERMINAL_TURN_STATUSES
            )
            valid_items = isinstance(raw_items, list)
            malformed = (
                not notif_tid
                or turn is None
                or not notif_turn_id
                or not valid_status
                or not valid_items
            )

            with self._state_lock:
                if self.first_event_at is None:
                    self.first_event_at = now_iso()

            if malformed:
                err_msg = (
                    "Malformed turn/completed notification: "
                    f"threadId={notif_tid!r}, turnId={notif_turn_id!r}, "
                    f"status={raw_status!r}, itemsType={type(raw_items).__name__}"
                )
                target_key = bound_key or (
                    notif_tid or (expected_tid or ""),
                    notif_turn_id,
                )
                completed_turn: Dict[str, Any] = {
                    "threadId": target_key[0],
                    "turnId": target_key[1],
                    "status": "failed",
                    "protocolError": True,
                    "confirmedTerminal": False,
                    "error": turn.get("error") if turn is not None else None,
                    "errorMessage": err_msg,
                    "durationMs": turn.get("durationMs") if turn is not None else None,
                }
                with self._state_lock:
                    ts = self._get_or_create_turn_state_locked(target_key)
                    ts.completed_turn = completed_turn
                    self.last_error = err_msg
                    self.phase = "failed"
                self.write_exec_event(
                    {
                        "type": "turn.failed",
                        "turn_id": target_key[1],
                        "error": {"message": err_msg},
                    }
                )
                self.write_stream_event(
                    {
                        "type": "turn.completed",
                        "method": method,
                        "threadId": notif_tid or target_key[0],
                        "turnId": notif_turn_id or target_key[1],
                        "status": "failed",
                        "protocolError": True,
                        "error": err_msg,
                    }
                )
                return True, completed_turn

            assert turn is not None
            assert isinstance(raw_status, str)
            status = raw_status
            turn_error = turn.get("error")
            err_msg = _extract_turn_error_message(turn_error)
            items = turn.get("items")
            scope_key = (notif_tid, notif_turn_id)
            for it in items:
                if isinstance(it, dict):
                    self._observe_item(scope_key, it, completed=True)

            with self._state_lock:
                ts = self._get_or_create_turn_state_locked(scope_key)
                if isinstance(items, list):
                    for it in items:
                        if isinstance(it, dict) and it.get("type") == "agentMessage":
                            self._record_agent_message_item_locked(ts, it, is_completed=True)
                if err_msg:
                    self.last_error = err_msg
                # Never mark phase "completed" before transport/child exit verification
                self.phase = "finalizing" if status == "completed" else status
                completed_turn = {
                    "threadId": notif_tid,
                    "turnId": notif_turn_id,
                    "status": status,
                    "protocolError": False,
                    "confirmedTerminal": True,
                    "error": turn_error,
                    "errorMessage": err_msg,
                    "durationMs": turn.get("durationMs"),
                }
                ts.completed_turn = completed_turn
                usage_snap = self.token_usage

            if status == "failed":
                self.write_exec_event(
                    {
                        "type": "turn.failed",
                        "turn_id": notif_turn_id,
                        "error": {"message": err_msg or "Turn failed"},
                    }
                )
            else:
                ev_done: Dict[str, Any] = {
                    "type": "turn.completed",
                    "turn_id": notif_turn_id,
                    "status": status,
                }
                if usage_snap is not None:
                    ev_done["usage"] = usage_snap
                self.write_exec_event(ev_done)

            self.write_stream_event(
                {
                    "type": "turn.completed",
                    "method": method,
                    "threadId": notif_tid,
                    "turnId": notif_turn_id,
                    "status": status,
                    "error": turn_error,
                    "durationMs": turn.get("durationMs"),
                }
            )
            return True, completed_turn

        # Turn-scoped notifications
        if method in (
            "turn/started",
            "item/agentMessage/delta",
            "item/commandExecution/outputDelta",
            "item/fileChange/outputDelta",
            "item/reasoning/summaryTextDelta",
            "item/reasoning/textDelta",
            "item/plan/delta",
            "item/mcpToolCall/progress",
            "item/started",
            "item/completed",
            "turn/plan/updated",
            "turn/diff/updated",
            "thread/tokenUsage/updated",
            "error",
        ):
            if bound_key is not None:
                if (notif_tid, notif_turn_id) != bound_key:
                    return False, None
                scope_key = bound_key
            else:
                if expected_tid and notif_tid and notif_tid != expected_tid:
                    return False, None
                eff_tid = notif_tid or expected_tid or ""
                if not eff_tid or not notif_turn_id:
                    return False, None
                scope_key = (eff_tid, notif_turn_id)
        else:
            # Other informative notifications: ignore if explicitly scoped to another thread/turn
            if bound_key is not None:
                if notif_tid and notif_tid != bound_key[0]:
                    return False, None
                if notif_turn_id and notif_turn_id != bound_key[1]:
                    return False, None
            elif expected_tid and notif_tid and notif_tid != expected_tid:
                return False, None
            self.write_stream_event(
                {"type": "notification", "method": method, "params": p}
            )
            return False, None

        progress_changed = False
        with self._state_lock:
            if self.first_event_at is None:
                self.first_event_at = now_iso()

        if method == "turn/started":
            self.record_turn_started(scope_key[0], scope_key[1])
            return True, None

        if method == "item/agentMessage/delta":
            item_id = str(p.get("itemId") or "")
            delta = str(p.get("delta") or "")
            with self._state_lock:
                ts = self._get_or_create_turn_state_locked(scope_key)
                if item_id:
                    if item_id not in ts.delta_buffers:
                        ts.delta_buffers[item_id] = []
                        ts.delta_order.append(item_id)
                    ts.delta_buffers[item_id].append(delta)
                if self.phase != "responding":
                    self.phase = "responding"
                    progress_changed = True
            self.write_stream_event(
                {
                    "type": "agent_message.delta",
                    "method": method,
                    "threadId": scope_key[0],
                    "turnId": scope_key[1],
                    "itemId": item_id,
                    "delta": delta,
                }
            )
            return progress_changed, None

        if method in (
            "item/commandExecution/outputDelta",
            "item/fileChange/outputDelta",
            "item/reasoning/summaryTextDelta",
            "item/reasoning/textDelta",
            "item/plan/delta",
            "item/mcpToolCall/progress",
        ):
            stream_type_map = {
                "item/commandExecution/outputDelta": "command.output_delta",
                "item/fileChange/outputDelta": "file_change.output_delta",
                "item/reasoning/summaryTextDelta": "reasoning.delta",
                "item/reasoning/textDelta": "reasoning.delta",
                "item/plan/delta": "plan.delta",
                "item/mcpToolCall/progress": "mcp.progress",
            }
            ev: Dict[str, Any] = {
                "type": stream_type_map[method],
                "method": method,
                "threadId": scope_key[0],
                "turnId": scope_key[1],
                "itemId": p.get("itemId"),
            }
            if "delta" in p:
                ev["delta"] = p.get("delta")
            if "message" in p:
                ev["message"] = p.get("message")
            self.write_stream_event(ev)
            return False, None

        if method in ("item/started", "item/completed"):
            item = p.get("item")
            if not isinstance(item, dict):
                return False, None
            self._observe_item(scope_key, item, completed=method == "item/completed")
            if method == "item/completed" and item.get("type") == "contextCompaction":
                progress_changed = True
            exec_ev_type = "item.started" if method == "item/started" else "item.completed"
            norm_item = _normalize_v2_item_to_exec(item)
            tool = extract_tool_label_from_v2_item(item)
            new_phase = _phase_for_v2_item(item)

            with self._state_lock:
                ts = self._get_or_create_turn_state_locked(scope_key)
                if tool is not None and tool != self.last_tool:
                    self.last_tool = tool
                    progress_changed = True
                if new_phase is not None and new_phase != self.phase:
                    self.phase = new_phase
                    progress_changed = True
                if item.get("type") == "agentMessage":
                    self._record_agent_message_item_locked(
                        ts, item, is_completed=(method == "item/completed")
                    )

            self.write_exec_event({"type": exec_ev_type, "item": norm_item})
            self.write_stream_event(
                {
                    "type": exec_ev_type,
                    "method": method,
                    "threadId": scope_key[0],
                    "turnId": scope_key[1],
                    "itemType": item.get("type"),
                    "item": item,
                    "tool": tool,
                }
            )
            return progress_changed, None

        if method == "turn/plan/updated":
            plan = p.get("plan")
            explanation = p.get("explanation")
            with self._state_lock:
                if isinstance(plan, list):
                    self.latest_plan = plan
                if self.last_tool != "planning":
                    self.last_tool = "planning"
                    progress_changed = True
                if self.phase != "planning":
                    self.phase = "planning"
                    progress_changed = True
            self.write_exec_event(
                {
                    "type": "item.updated",
                    "item": {
                        "type": "todo_list",
                        "explanation": explanation,
                        "plan": plan if isinstance(plan, list) else [],
                    },
                }
            )
            self.write_stream_event(
                {
                    "type": "turn.plan.updated",
                    "method": method,
                    "threadId": scope_key[0],
                    "turnId": scope_key[1],
                    "explanation": explanation,
                    "plan": plan if isinstance(plan, list) else [],
                }
            )
            return progress_changed, None

        if method == "turn/diff/updated":
            diff_text = p.get("diff")
            if isinstance(diff_text, str):
                with self._state_lock:
                    self.latest_diff = diff_text
            self.write_stream_event(
                {
                    "type": "turn.diff.updated",
                    "method": method,
                    "threadId": scope_key[0],
                    "turnId": scope_key[1],
                    "diff": diff_text if isinstance(diff_text, str) else "",
                }
            )
            return False, None

        if method == "thread/tokenUsage/updated":
            usage = p.get("tokenUsage")
            if isinstance(usage, dict):
                with self._state_lock:
                    self.token_usage = usage
                    progress_changed = True
            self.write_stream_event(
                {
                    "type": "token_usage.updated",
                    "method": method,
                    "threadId": scope_key[0],
                    "turnId": scope_key[1],
                    "tokenUsage": usage,
                }
            )
            return progress_changed, None

        if method == "error":
            err_obj = p.get("error")
            will_retry = bool(p.get("willRetry"))
            err_msg = _extract_turn_error_message(err_obj) or "Unknown app-server error"
            with self._state_lock:
                self.last_error = err_msg
                if not will_retry:
                    self.phase = "failed"
                    progress_changed = True
            self.write_exec_event(
                {
                    "type": "error",
                    "message": err_msg,
                    "will_retry": will_retry,
                }
            )
            self.write_stream_event(
                {
                    "type": "error",
                    "method": method,
                    "threadId": scope_key[0],
                    "turnId": scope_key[1],
                    "willRetry": will_retry,
                    "error": err_obj,
                    "message": err_msg,
                }
            )
            return progress_changed, None

        return False, None


# ---------------------------------------------------------------------------
# 4. Local Job Control Server & Client (AF_UNIX IPC)
# ---------------------------------------------------------------------------


def resolve_control_socket_path(
    job_dir: Union[str, Path],
    job_id: str,
    run_id: Optional[str] = None,
) -> Path:
    """Resolve a private Unix socket path respecting macOS's 104-byte AF_UNIX limit.

    When `run_id` is provided, uses `<job_dir>/control-<run_id>.sock` if its UTF-8
    byte length is <= 96 bytes, else
    `/tmp/agy2codex-ctl-<sha256(f"{realpath(job_dir)}:{job_id}:{run_id}")[:16]>.sock`.
    When `run_id` is None, uses `<job_dir>/control.sock` or
    `/tmp/agy2codex-ctl-<sha256(f"{realpath(job_dir)}:{job_id}")[:16]>.sock`.
    """
    real_job_dir = os.path.realpath(str(job_dir))
    if run_id is not None:
        safe_run = _validate_run_id(run_id)
        candidate = Path(job_dir) / f"control-{safe_run}.sock"
        if len(str(candidate).encode("utf-8")) <= MAX_UNIX_SOCK_PATH_BYTES:
            return candidate
        digest = hashlib.sha256(
            f"{real_job_dir}:{job_id}:{safe_run}".encode("utf-8")
        ).hexdigest()[:16]
        return Path("/tmp") / f"agy2codex-ctl-{digest}.sock"

    candidate = Path(job_dir) / "control.sock"
    if len(str(candidate).encode("utf-8")) <= MAX_UNIX_SOCK_PATH_BYTES:
        return candidate
    digest = hashlib.sha256(f"{real_job_dir}:{job_id}".encode("utf-8")).hexdigest()[:16]
    return Path("/tmp") / f"agy2codex-ctl-{digest}.sock"


_CONTROL_SOCK_RUN_RE = re.compile(
    r"^control-[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.sock$"
)
_CONTROL_SOCK_TMP_RE = re.compile(r"^agy2codex-ctl-[0-9a-f]{16}\.sock$")


def _is_expected_control_socket_location(
    sock_path: Path,
    *,
    job_dir: Optional[Union[str, Path]] = None,
    job_id: Optional[str] = None,
    run_id: Optional[str] = None,
) -> bool:
    if ".." in sock_path.parts:
        return False
    name = sock_path.name
    if ".." in name:
        return False
    is_job_local_name = name == "control.sock" or bool(_CONTROL_SOCK_RUN_RE.fullmatch(name))
    is_tmp_fallback_name = bool(_CONTROL_SOCK_TMP_RE.fullmatch(name))
    if not is_job_local_name and not is_tmp_fallback_name:
        return False

    try:
        parent_resolved = sock_path.parent.resolve()
        tmp_resolved = Path("/tmp").resolve()
    except OSError:
        return False

    if is_tmp_fallback_name and parent_resolved != tmp_resolved:
        return False

    if job_dir is not None and job_id is not None:
        try:
            expected = resolve_control_socket_path(job_dir, job_id, run_id=run_id)
            expected_parent_resolved = expected.parent.resolve()
        except (ValueError, OSError):
            return False
        if parent_resolved != expected_parent_resolved or name != expected.name:
            return False
    elif job_dir is not None:
        try:
            job_dir_resolved = Path(job_dir).resolve()
        except OSError:
            return False
        if is_job_local_name and parent_resolved != job_dir_resolved:
            return False

    return True


def unlink_owned_socket(
    sock_path: Union[str, Path],
    expected_dev: int,
    expected_ino: int,
    *,
    job_dir: Optional[Union[str, Path]] = None,
    job_id: Optional[str] = None,
    run_id: Optional[str] = None,
) -> bool:
    """Safely unlink an orphaned control socket only after verifying path, type, and `(dev, ino)`.

    Returns `True` if the verified socket was unlinked, `False` otherwise.
    Never unlinks symlinks, regular files, directories, unexpected paths, or
    sockets whose `(st_dev, st_ino)` do not match `(expected_dev, expected_ino)`.
    """
    if (
        isinstance(expected_dev, bool)
        or isinstance(expected_ino, bool)
        or not isinstance(expected_dev, int)
        or not isinstance(expected_ino, int)
        or expected_dev < 0
        or expected_ino < 0
    ):
        return False
    if not isinstance(sock_path, (str, Path)):
        return False
    raw_path = _strip_trailing_sep(sock_path)
    if not raw_path or os.path.islink(raw_path):
        return False
    p = Path(raw_path)
    if not _is_expected_control_socket_location(
        p, job_dir=job_dir, job_id=job_id, run_id=run_id
    ):
        return False
    try:
        st = os.lstat(raw_path)
    except OSError:
        return False
    if not stat.S_ISSOCK(st.st_mode):
        return False
    if (st.st_dev, st.st_ino) != (expected_dev, expected_ino):
        return False
    try:
        os.unlink(raw_path)
        return True
    except OSError:
        return False


class TurnLifecycleCoordinator:
    """Serialize admission decisions only. Never hold this lock across an RPC."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = "idle"

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def begin_accepting(self) -> None:
        with self._lock:
            if self._state == "idle":
                self._state = "accepting"

    def begin_interrupting(self) -> bool:
        with self._lock:
            if self._state == "accepting":
                self._state = "interrupting"
            return self._state == "interrupting"

    def begin_closing(self) -> None:
        with self._lock:
            if self._state != "closed":
                self._state = "closing"

    def mark_closed(self) -> None:
        with self._lock:
            self._state = "closed"


class JobControlServer:
    """Private 0600 Unix domain socket JSON-line IPC server for a running job."""

    def __init__(
        self,
        sock_path: Path,
        handler: Callable[[Dict[str, Any]], Dict[str, Any]],
        *,
        run_id: Optional[str] = None,
        max_concurrent_steers: int = 2,
        max_concurrent_control: int = 8,
    ) -> None:
        if max_concurrent_steers < 1 or max_concurrent_control < 1:
            raise ValueError("Control server concurrency limits must be positive")
        self._steers = threading.BoundedSemaphore(max_concurrent_steers)
        self._control = threading.BoundedSemaphore(max_concurrent_control)
        # Reserve enough workers for the entire control lane even with every steer blocked.
        self._workers = threading.BoundedSemaphore(max_concurrent_steers + max_concurrent_control)
        self._handlers_lock = threading.Lock()
        self._handlers: Set[threading.Thread] = set()
        self.sock_path = Path(sock_path)
        self.run_id: Optional[str] = _validate_run_id(run_id) if run_id is not None else None
        self._handler = handler
        self._stop_event = threading.Event()
        self._srv_sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._owned_dev: Optional[int] = None
        self._owned_ino: Optional[int] = None
        self._bound_stat: Optional[Tuple[int, int]] = None

    @property
    def owned_inode(self) -> Optional[Tuple[int, int]]:
        if self._owned_dev is None or self._owned_ino is None:
            return None
        return (self._owned_dev, self._owned_ino)

    @property
    def socket_owner_stat(self) -> Optional[Dict[str, int]]:
        if self._owned_dev is None or self._owned_ino is None:
            return None
        return {"dev": int(self._owned_dev), "ino": int(self._owned_ino)}

    def start(self) -> Path:
        self.sock_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path = os.fspath(self.sock_path)
        if os.path.islink(raw_path):
            raise AppServerTransportError(
                f"Refusing symlink at job control socket path: {self.sock_path}"
            )
        # Remove any stale socket file before binding (never unlink non-sockets)
        try:
            st = os.lstat(raw_path)
        except FileNotFoundError:
            st = None
        except OSError as exc:
            raise AppServerTransportError(
                f"Failed inspecting job control socket path {self.sock_path}: {exc}"
            ) from exc

        if st is not None:
            if not stat.S_ISSOCK(st.st_mode):
                raise AppServerTransportError(
                    f"Refusing to overwrite non-socket at {self.sock_path}"
                )
            try:
                self.sock_path.unlink()
            except OSError:
                pass

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        bound = False
        try:
            srv.bind(raw_path)
            bound = True
            # Record (st_dev, st_ino) IMMEDIATELY after bind() and BEFORE os.chmod()
            # so any subsequent setup failure unlinks our exact bound socket.
            bound_st = os.lstat(raw_path)
            self._owned_dev = bound_st.st_dev
            self._owned_ino = bound_st.st_ino
            self._bound_stat = (bound_st.st_dev, bound_st.st_ino)
            os.chmod(raw_path, 0o600)
            srv.listen(8)
            srv.settimeout(0.2)
        except OSError as exc:
            try:
                srv.close()
            except OSError:
                pass
            if self._owned_dev is not None and self._owned_ino is not None:
                self._unlink_if_owned()
            elif bound:
                try:
                    fallback_st = os.lstat(raw_path)
                    if stat.S_ISSOCK(fallback_st.st_mode):
                        os.unlink(raw_path)
                except OSError:
                    pass
            raise AppServerTransportError(
                f"Failed to bind job control socket {self.sock_path}: {exc}"
            ) from exc

        self._srv_sock = srv
        self._thread = threading.Thread(
            target=self._serve_loop,
            name="agy2codex-job-control",
            daemon=True,
        )
        self._thread.start()
        return self.sock_path

    def _unlink_if_owned(self) -> None:
        dev = self._owned_dev
        ino = self._owned_ino
        self._owned_dev = None
        self._owned_ino = None
        self._bound_stat = None
        if dev is None or ino is None:
            return
        raw_path = os.fspath(self.sock_path)
        try:
            st = os.lstat(raw_path)
            if (
                stat.S_ISSOCK(st.st_mode)
                and st.st_dev == dev
                and st.st_ino == ino
            ):
                os.unlink(raw_path)
        except OSError:
            pass

    def _serve_loop(self) -> None:
        srv = self._srv_sock
        if srv is None:
            return
        while not self._stop_event.is_set():
            if not self._workers.acquire(timeout=0.1):
                continue
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                self._workers.release()
                continue
            except OSError:
                self._workers.release()
                break
            worker = threading.Thread(target=self._serve_connection, args=(conn,),
                                      name="agy2codex-control-handler", daemon=True)
            with self._handlers_lock:
                # Reap on the next accept. Workers must remain joinable through
                # their last instruction, even if stop races their cleanup.
                self._handlers = {thread for thread in self._handlers if thread.is_alive()}
                self._handlers.add(worker)
            try:
                worker.start()
            except RuntimeError:
                with self._handlers_lock:
                    self._handlers.discard(worker)
                self._workers.release()
                conn.close()

    def _serve_connection(self, conn: socket.socket) -> None:
        try:
            with conn:
                self._handle_connection(conn)
        finally:
            self._workers.release()

    def _dispatch_control(self, req: Dict[str, Any]) -> Dict[str, Any]:
        run_err = self._validate_run_id_request(req)
        if run_err is not None:
            return run_err
        cmd = req.get("cmd")
        if cmd not in ("ping", "interrupt", "steer"):
            return {"ok": False, "error": f"Unknown control command: {cmd!r}"}
        if self._stop_event.is_set():
            return {"ok": False, "code": "no_active_turn", "error": "Control server stopping"}
        lane = self._steers if cmd == "steer" else self._control
        if not lane.acquire(blocking=False):
            if cmd == "steer":
                return {"ok": False, "code": "steer_busy",
                        "error": "Maximum concurrent steer requests reached"}
            return {"ok": False, "code": "control_busy", "error": "Control server busy"}
        try:
            return self._handler(req)
        except Exception as exc:
            return {"ok": False, "error": f"Control handler error: {exc}"}
        finally:
            lane.release()

    def _validate_run_id_request(self, req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        cmd = req.get("cmd")
        if cmd in ("steer", "interrupt"):
            req_run_id = req.get("runId")
            if self.run_id is not None:
                if not isinstance(req_run_id, str) or req_run_id != self.run_id:
                    return {
                        "ok": False,
                        "code": "stale_run_id",
                        "error": (
                            f"Stale or missing runId: expected {self.run_id!r}, "
                            f"got {req_run_id!r}"
                        ),
                    }
            elif req_run_id is not None:
                return {
                    "ok": False,
                    "code": "stale_run_id",
                    "error": f"Unexpected runId {req_run_id!r} for control server without runId",
                }
        elif cmd == "ping" and "runId" in req and req.get("runId") is not None:
            if self.run_id is None or req.get("runId") != self.run_id:
                return {
                    "ok": False,
                    "code": "stale_run_id",
                    "error": (
                        f"Stale runId: expected {self.run_id!r}, got {req.get('runId')!r}"
                    ),
                }
        return None

    def _handle_connection(self, conn: socket.socket) -> None:
        deadline = time.monotonic() + 1.0
        chunks = bytearray()
        try:
            while len(chunks) < 1024 * 1024:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                conn.settimeout(remaining)
                data = conn.recv(65536)
                if not data:
                    break
                chunks.extend(data)
                if b"\n" in data:
                    break
        except OSError:
            return

        raw_line = bytes(chunks).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
        if not raw_line:
            resp: Dict[str, Any] = {"ok": False, "error": "Empty control command"}
        else:
            try:
                req = json.loads(raw_line)
            except (ValueError, RecursionError) as exc:
                resp = {"ok": False, "error": f"Invalid JSON request: {exc}"}
            else:
                if not isinstance(req, dict):
                    resp = {"ok": False, "error": "Control request must be a JSON object"}
                else:
                    resp = self._dispatch_control(req)

        try:
            encoded = (
                json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            conn.sendall(encoded)
        except OSError:
            pass

    def stop(self, join_timeout: float = 5.0) -> None:
        self._stop_event.set()
        srv = self._srv_sock
        if srv is not None:
            with suppress(OSError):
                srv.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                srv.close()
            self._srv_sock = None
        if (
            self._thread is not None
            and self._thread.is_alive()
            and threading.current_thread() is not self._thread
        ):
            self._thread.join()
        with self._handlers_lock:
            workers = list(self._handlers)
        deadline = time.monotonic() + join_timeout
        for worker in workers:
            if worker is threading.current_thread():
                continue
            worker.join(timeout=max(0.0, deadline - time.monotonic()))
            # The grace period is not permission to close a client still in use.
            if worker.is_alive():
                worker.join()
        with self._handlers_lock:
            self._handlers.difference_update(workers)
        self._unlink_if_owned()

    def close(self) -> None:
        self.stop()


def send_control_command(
    sock_path: Union[str, Path],
    payload: Dict[str, Any],
    timeout: float = 5.0,
) -> Dict[str, Any]:
    """Send a single JSON-line command to a running JobControlServer and return its reply."""
    path_str = str(sock_path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(path_str)
        encoded = (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        sock.sendall(encoded)
        chunks = bytearray()
        while len(chunks) < 1024 * 1024:
            data = sock.recv(65536)
            if not data:
                break
            chunks.extend(data)
            if b"\n" in data:
                break
        if not chunks:
            raise AppServerTransportError(
                f"Control socket {path_str} closed without response"
            )
        raw = bytes(chunks).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise AppServerTransportError(
                f"Invalid non-object response from control socket: {parsed!r}"
            )
        return parsed
    except AppServerTransportError:
        raise
    except (OSError, ValueError) as exc:
        raise AppServerTransportError(
            f"Control command failed on {path_str}: {exc}"
        ) from exc
    finally:
        try:
            sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 5. Managed Git Worktree Helpers
# ---------------------------------------------------------------------------


def _strip_trailing_sep(path: Union[str, Path]) -> str:
    raw = os.fspath(path)
    stripped = raw.rstrip(os.sep)
    return stripped if stripped else raw


_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")


def _git_repo_prefix(
    repo_path: Path,
    *,
    is_git_dir: bool = False,
    no_optional_locks: bool = True,
) -> List[str]:
    cmd = ["git"]
    if no_optional_locks:
        cmd.append("--no-optional-locks")
    if is_git_dir:
        cmd.extend(["--git-dir", str(repo_path)])
    else:
        cmd.extend(["-C", str(repo_path)])
    return cmd


def _list_git_worktrees(
    repo_path: Path,
    timeout: float,
    *,
    is_git_dir: bool = False,
) -> Tuple[Optional[Dict[Path, Dict[str, Any]]], Optional[str]]:
    """Parse `git --no-optional-locks (-C|--git-dir) <repo_path> worktree list --porcelain`.

    Returns `(worktrees_by_resolved_path, error)` where each entry contains:
      - `path`: resolved `Path`
      - `head`: commit SHA string from `HEAD <sha>` (or None)
      - `branch`: ref string from `branch <ref>` (or None)
      - `detached`: bool
      - `locked`: bool
      - `prunable`: bool
    """
    try:
        proc = subprocess.run(
            [
                *_git_repo_prefix(
                    repo_path, is_git_dir=is_git_dir, no_optional_locks=True
                ),
                "worktree",
                "list",
                "--porcelain",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, "git_worktree_list_timeout"
    except (OSError, subprocess.SubprocessError):
        return None, "git_worktree_list_failed"

    if proc.returncode != 0:
        return None, "git_worktree_list_failed"

    worktrees: Dict[Path, Dict[str, Any]] = {}
    current: Optional[Dict[str, Any]] = None

    def _flush(entry: Optional[Dict[str, Any]]) -> None:
        if entry is None:
            return
        wt_path = entry.get("path")
        if isinstance(wt_path, Path):
            worktrees[wt_path] = entry

    for raw_line in proc.stdout.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line.strip():
            _flush(current)
            current = None
            continue
        if line.startswith("worktree "):
            _flush(current)
            wt_str = line[len("worktree ") :].strip()
            if wt_str:
                current = {
                    "path": Path(wt_str).resolve(),
                    "head": None,
                    "branch": None,
                    "detached": False,
                    "locked": False,
                    "prunable": False,
                }
            else:
                current = None
        elif current is not None:
            if line.startswith("HEAD "):
                val = line[len("HEAD ") :].strip()
                current["head"] = val or None
            elif line.startswith("branch "):
                val = line[len("branch ") :].strip()
                current["branch"] = val or None
            elif line == "detached":
                current["detached"] = True
            elif line == "locked" or line.startswith("locked "):
                current["locked"] = True
            elif line == "prunable" or line.startswith("prunable "):
                current["prunable"] = True

    _flush(current)
    return worktrees, None


def _list_registered_worktrees(
    repo_path: Path,
    timeout: float,
    *,
    is_git_dir: bool = False,
) -> Tuple[Optional[Set[Path]], Optional[str]]:
    """Return the set of resolved worktree paths registered in `repo_path`."""
    if is_git_dir:
        worktrees, err = _list_git_worktrees(repo_path, timeout=timeout, is_git_dir=True)
    else:
        worktrees, err = _list_git_worktrees(repo_path, timeout=timeout)
    if worktrees is None:
        return None, err
    return set(worktrees.keys()), None


def create_managed_worktree(
    repo_root: Union[str, Path],
    delegations_dir: Union[str, Path],
    job_id: str,
    *,
    ref: str = "HEAD",
    timeout: float = 30.0,
) -> Path:
    """Create a detached Git worktree under `<delegations_dir>/worktrees/<job_id>`."""
    safe_id = _validate_job_id(job_id)
    repo_path = Path(repo_root).resolve()
    delegations_raw = Path(delegations_dir)
    raw_wt_root = delegations_raw / "worktrees"
    if os.path.islink(_strip_trailing_sep(raw_wt_root)):
        raise WorktreeError(f"Refusing symlink at worktrees root: {raw_wt_root}")

    delegations_resolved = delegations_raw.resolve()
    worktrees_root = delegations_resolved / "worktrees"
    if os.path.islink(_strip_trailing_sep(worktrees_root)):
        raise WorktreeError(f"Refusing symlink at worktrees root: {worktrees_root}")
    if worktrees_root.exists() and not worktrees_root.is_dir():
        raise WorktreeError(f"Worktrees root is not a directory: {worktrees_root}")

    worktrees_root.mkdir(parents=True, exist_ok=True)
    if os.path.islink(_strip_trailing_sep(worktrees_root)) or (
        worktrees_root.resolve() != worktrees_root
    ):
        raise WorktreeError(f"Worktrees root path mismatch or symlink: {worktrees_root}")

    target_dir = worktrees_root / safe_id
    if os.path.islink(_strip_trailing_sep(target_dir)):
        raise WorktreeError(f"Refusing symlink at worktree target: {target_dir}")
    if target_dir.exists():
        raise WorktreeError(f"Worktree target directory already exists: {target_dir}")

    expected_resolved = delegations_resolved / "worktrees" / safe_id
    if target_dir.parent.resolve() != worktrees_root or target_dir.resolve() != expected_resolved:
        raise WorktreeError(
            f"Worktree target path mismatch: {target_dir} != {expected_resolved}"
        )

    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo_path),
                "worktree",
                "add",
                "--detach",
                str(target_dir),
                ref,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorktreeError(f"Failed executing git worktree add: {exc}") from exc

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise WorktreeError(
            f"git worktree add failed (rc={proc.returncode}): {err}"
        )

    if os.path.islink(_strip_trailing_sep(target_dir)) or target_dir.resolve() != expected_resolved:
        raise WorktreeError(
            f"Created worktree failed symlink/path verification: {target_dir}"
        )

    return expected_resolved


def _resolve_git_common_dir(
    path: Path,
    timeout: float,
    *,
    is_git_dir: bool = False,
) -> Tuple[Optional[Path], Optional[str]]:
    """Resolve `git --no-optional-locks (-C|--git-dir) <path> rev-parse --git-common-dir`."""
    try:
        proc = subprocess.run(
            [
                *_git_repo_prefix(path, is_git_dir=is_git_dir, no_optional_locks=True),
                "rev-parse",
                "--git-common-dir",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, "git_common_dir_timeout"
    except (OSError, subprocess.SubprocessError):
        return None, "git_common_dir_failed"

    if proc.returncode != 0:
        return None, "git_common_dir_failed"
    raw = proc.stdout.strip()
    if not raw:
        return None, "git_common_dir_failed"
    common = Path(raw)
    if not common.is_absolute():
        common = path / common
    try:
        return common.resolve(), None
    except OSError:
        return None, "git_common_dir_failed"


def _validate_worktree_path_shape(
    delegations_dir: Union[str, Path],
    job_id: str,
    worktree_path: Union[str, Path],
) -> Tuple[Optional[Path], Optional[str]]:
    """Validate job_id, symlink-free path components, and exact managed worktree location."""
    try:
        safe_id = _validate_job_id(job_id)
    except ValueError:
        return None, "invalid_job_id"

    if not isinstance(worktree_path, (str, Path)):
        return None, "path_mismatch"
    raw_wt_str = _strip_trailing_sep(worktree_path)
    if not raw_wt_str:
        return None, "path_mismatch"
    if os.path.islink(raw_wt_str):
        return None, "symlink_rejected"

    raw_wt = Path(raw_wt_str)
    if ".." in raw_wt.parts:
        return None, "path_mismatch"

    delegations_raw = Path(delegations_dir)
    if os.path.islink(_strip_trailing_sep(delegations_raw / "worktrees")):
        return None, "symlink_rejected"

    try:
        delegations_resolved = delegations_raw.resolve()
    except OSError:
        return None, "path_mismatch"

    worktrees_root = delegations_resolved / "worktrees"
    if os.path.islink(_strip_trailing_sep(worktrees_root)):
        return None, "symlink_rejected"

    expected_wt = worktrees_root / safe_id
    if os.path.islink(_strip_trailing_sep(expected_wt)):
        return None, "symlink_rejected"

    if raw_wt.name != safe_id:
        return None, "path_mismatch"
    if os.path.islink(_strip_trailing_sep(raw_wt.parent)):
        return None, "symlink_rejected"
    if raw_wt.parent.name != "worktrees":
        return None, "path_mismatch"

    # Also check intermediate path segments between delegations_dir and raw_wt for symlinks
    cur = raw_wt
    while cur != cur.parent:
        if os.path.islink(_strip_trailing_sep(cur)):
            return None, "symlink_rejected"
        if cur == delegations_raw or cur == delegations_resolved:
            break
        if cur.parent == delegations_raw or cur.parent == delegations_resolved:
            if os.path.islink(_strip_trailing_sep(cur)):
                return None, "symlink_rejected"
            break
        cur = cur.parent

    try:
        if raw_wt.parent.resolve() != worktrees_root or raw_wt.resolve() != expected_wt:
            return None, "path_mismatch"
    except OSError:
        return None, "path_mismatch"

    return expected_wt, None


def validate_managed_worktree_path(
    repo_root: Union[str, Path],
    delegations_dir: Union[str, Path],
    job_id: str,
    worktree_path: Union[str, Path],
    *,
    repo_common_dir: Optional[Union[str, Path]] = None,
    timeout: float = 10.0,
) -> Tuple[bool, str]:
    """Verify a managed worktree path is symlink-free, registered, and belongs to `repo_root`.

    Checks:
      1. Neither `worktrees_root`, `worktree_path`, nor any intermediate segment is a symlink
         (`os.path.islink` checked BEFORE resolving).
      2. Exact resolved path equals `<delegations_dir.resolve()>/worktrees/<job_id>`.
      3. Directory exists on disk and is registered in `git -C <repo_root> worktree list --porcelain`.
      4. `git -C <worktree_path> rev-parse --git-common-dir` matches `repo_root`'s common git dir.
    """
    expected_wt, shape_err = _validate_worktree_path_shape(
        delegations_dir, job_id, worktree_path
    )
    if expected_wt is None:
        return False, shape_err or "path_mismatch"

    if not expected_wt.exists():
        return False, "worktree_missing"
    if os.path.islink(_strip_trailing_sep(expected_wt)):
        return False, "symlink_rejected"
    if not expected_wt.is_dir():
        return False, "worktree_not_directory"

    target = resolve_worktree_prune_target(repo_root, None, repo_common_dir=repo_common_dir,
                                           timeout=timeout)
    if not target:
        return False, "git_worktree_list_failed"
    repo_common, is_git_dir = target
    registered, list_err = _list_registered_worktrees(repo_common, timeout=timeout, is_git_dir=is_git_dir)
    if registered is None:
        return False, list_err or "git_worktree_list_failed"
    if expected_wt not in registered:
        return False, "unregistered_worktree"
    wt_common, wt_common_err = _resolve_git_common_dir(expected_wt, timeout=timeout)
    if wt_common is None:
        return False, wt_common_err or "git_common_dir_failed"
    if wt_common != repo_common:
        return False, "git_common_dir_mismatch"

    if os.path.islink(_strip_trailing_sep(expected_wt)):
        return False, "symlink_rejected"

    return True, "ok"


def _check_commit_referenced(
    repo_path: Path,
    commit_sha: Optional[str],
    timeout: float,
    *,
    is_git_dir: bool = False,
) -> Tuple[bool, str]:
    """Verify `commit_sha` is a valid commit reachable from at least one branch or tag in `repo_path`."""
    if not isinstance(commit_sha, str):
        return False, "unreferenced_detached_commits"
    sha = commit_sha.strip()
    if not sha or not _GIT_SHA_RE.fullmatch(sha) or set(sha) == {"0"}:
        return False, "unreferenced_detached_commits"

    try:
        refs_proc = subprocess.run(
            [
                *_git_repo_prefix(
                    repo_path, is_git_dir=is_git_dir, no_optional_locks=True
                ),
                "for-each-ref",
                "--contains",
                sha,
                "--format=%(refname)",
                "refs/heads",
                "refs/tags",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "git_for_each_ref_timeout"
    except (OSError, subprocess.SubprocessError):
        return False, "git_for_each_ref_failed"

    if refs_proc.returncode != 0:
        err_l = (refs_proc.stderr or "").lower()
        if (
            "no such commit" in err_l
            or "malformed object" in err_l
            or "not a commit" in err_l
            or "not a valid object" in err_l
            or "unknown revision" in err_l
        ):
            return False, "unreferenced_detached_commits"
        return False, "git_for_each_ref_failed"
    if not refs_proc.stdout.strip():
        return False, "unreferenced_detached_commits"
    return True, "ok"


def _check_worktree_head_referenced(
    repo_path: Path,
    worktree_path: Path,
    timeout: float,
    *,
    is_git_dir: bool = False,
) -> Tuple[bool, str]:
    """Verify worktree's HEAD commit is reachable from at least one branch or tag in `repo_path`."""
    try:
        head_proc = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-C",
                str(worktree_path),
                "rev-parse",
                "--verify",
                "HEAD",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "git_rev_parse_timeout"
    except (OSError, subprocess.SubprocessError):
        return False, "git_rev_parse_failed"

    if head_proc.returncode != 0:
        return False, "git_rev_parse_failed"
    wt_head = head_proc.stdout.strip()
    if not wt_head:
        return False, "git_rev_parse_failed"

    return _check_commit_referenced(
        repo_path, wt_head, timeout=timeout, is_git_dir=is_git_dir
    )


def _discover_worktree_dotgit_info(
    expected_wt: Path,
) -> Tuple[str, Optional[Path], Optional[Path]]:
    """Inspect `<expected_wt>/.git` without mutating Git state or following symlinks.

    Returns `(kind, gitdir_path, common_dir_path)` where `kind` is one of:
      - `"linked_worktree"`: `.git` is a regular file whose `gitdir:` exists and resolves
        to an external parent `common_dir_path`.
      - `"dangling_gitdir"`: `.git` is a regular file whose `gitdir:` (or its `commondir`)
        no longer exists on disk.
      - `"standalone_repo"`: `.git` is a directory (full standalone repo, not a linked worktree).
      - `"symlink"`: `.git` or its `gitdir:` target is a symlink.
      - `"invalid"`: `.git` file exists but does not contain a valid `gitdir:` line.
      - `"none"`: no `.git` entry exists inside `expected_wt`.
    """
    dotgit = expected_wt / ".git"
    dotgit_raw = _strip_trailing_sep(dotgit)
    if os.path.islink(dotgit_raw):
        return "symlink", None, None
    if dotgit.is_dir():
        return "standalone_repo", None, None
    if not dotgit.is_file():
        return "none", None, None

    try:
        with dotgit.open("r", encoding="utf-8", errors="replace") as fh:
            raw_text = fh.read(8192)
    except OSError:
        return "invalid", None, None

    raw_gitdir = ""
    for line in raw_text.splitlines():
        s = line.strip()
        if s.lower().startswith("gitdir:"):
            raw_gitdir = s[len("gitdir:") :].strip()
            break
    if not raw_gitdir:
        return "invalid", None, None

    gitdir_cand = Path(raw_gitdir)
    if not gitdir_cand.is_absolute():
        gitdir_cand = expected_wt / gitdir_cand
    if os.path.islink(_strip_trailing_sep(gitdir_cand)):
        return "symlink", None, None
    if not gitdir_cand.is_dir():
        return "dangling_gitdir", gitdir_cand, None

    try:
        gitdir_resolved = gitdir_cand.resolve()
    except OSError:
        return "dangling_gitdir", gitdir_cand, None

    common_dir: Optional[Path] = None
    commondir_file = gitdir_resolved / "commondir"
    if commondir_file.is_file() and not os.path.islink(_strip_trailing_sep(commondir_file)):
        try:
            raw_cd = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            raw_cd = ""
        if raw_cd:
            cd_cand = Path(raw_cd)
            if not cd_cand.is_absolute():
                cd_cand = gitdir_resolved / cd_cand
            try:
                cd_res = cd_cand.resolve()
            except OSError:
                cd_res = None
            if cd_res is not None and cd_res.is_dir():
                common_dir = cd_res
    elif (
        gitdir_resolved.parent.name == "worktrees"
        and gitdir_resolved.parent.parent.is_dir()
    ):
        common_dir = gitdir_resolved.parent.parent.resolve()

    if common_dir is None:
        return "dangling_gitdir", gitdir_resolved, None
    if common_dir == expected_wt or expected_wt in common_dir.parents:
        return "invalid", gitdir_resolved, None
    return "linked_worktree", gitdir_resolved, common_dir


def _rmtree_make_writable_no_symlink(path_str: str, root_str: str) -> None:
    try:
        target_str = _strip_trailing_sep(path_str)
        if not (
            target_str == root_str or target_str.startswith(root_str + os.sep)
        ):
            return
        parent = _strip_trailing_sep(os.path.dirname(target_str))
        if (
            parent
            and (parent == root_str or parent.startswith(root_str + os.sep))
            and not os.path.islink(parent)
        ):
            pst = os.lstat(parent)
            if stat.S_ISDIR(pst.st_mode):
                os.chmod(parent, pst.st_mode | stat.S_IRWXU)
        if not os.path.islink(target_str):
            st = os.lstat(target_str)
            if stat.S_ISDIR(st.st_mode):
                os.chmod(target_str, st.st_mode | stat.S_IRWXU)
            elif stat.S_ISREG(st.st_mode):
                os.chmod(target_str, st.st_mode | stat.S_IWUSR | stat.S_IRUSR)
    except OSError:
        pass


def _safe_rmtree_managed_dir(
    delegations_dir: Union[str, Path],
    job_id: str,
    target_dir: Path,
) -> Tuple[bool, str]:
    """Strictly bounded `shutil.rmtree` ONLY for a verified non-symlink directory at
    `<delegations_dir.resolve()>/worktrees/<job_id>`.
    """
    expected_wt, shape_err = _validate_worktree_path_shape(
        delegations_dir, job_id, target_dir
    )
    if expected_wt is None:
        return False, shape_err or "path_mismatch"
    if os.path.islink(_strip_trailing_sep(expected_wt)):
        return False, "symlink_rejected"
    if not expected_wt.exists():
        return True, "removed"
    if not expected_wt.is_dir():
        return False, "worktree_not_directory"

    worktrees_root = Path(delegations_dir).resolve() / "worktrees"
    if os.path.islink(_strip_trailing_sep(worktrees_root)):
        return False, "symlink_rejected"
    if expected_wt.parent.resolve() != worktrees_root or expected_wt.resolve() != expected_wt:
        return False, "path_mismatch"

    root_str = _strip_trailing_sep(expected_wt)
    retryable_funcs = (os.unlink, os.rmdir)

    def _run_rmtree_pass() -> None:
        if sys.version_info >= (3, 12):
            def _onexc(func: Any, path_str: str, _exc: BaseException) -> None:
                _rmtree_make_writable_no_symlink(path_str, root_str)
                if func in retryable_funcs:
                    try:
                        func(path_str)
                    except OSError:
                        pass

            shutil.rmtree(root_str, onexc=_onexc)
        else:
            def _onerror(func: Any, path_str: str, _exc_info: Any) -> None:
                _rmtree_make_writable_no_symlink(path_str, root_str)
                if func in retryable_funcs:
                    try:
                        func(path_str)
                    except OSError:
                        pass

            shutil.rmtree(root_str, onerror=_onerror)

    _run_rmtree_pass()
    if expected_wt.exists():
        _run_rmtree_pass()

    if expected_wt.exists():
        return False, "worktree_still_exists"
    return True, "removed"


def prune_repo_worktrees(
    repo_target: Union[str, Path],
    *,
    is_git_dir: bool = False,
    timeout: float = 15.0,
) -> bool:
    """Best-effort `git worktree prune` on a repository checkout or `--git-dir`."""
    target = Path(repo_target)
    if not target.is_dir():
        return False
    cmd = [
        *_git_repo_prefix(target, is_git_dir=is_git_dir, no_optional_locks=False),
        "worktree",
        "prune",
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def resolve_worktree_prune_target(
    repo_root: Optional[Union[str, Path]],
    worktree_path: Optional[Union[str, Path]],
    *,
    repo_common_dir: Optional[Union[str, Path]] = None,
    timeout: float = 10.0,
) -> Optional[Tuple[Path, bool]]:
    """Resolve `(git_target_path, is_git_dir)` for running `git worktree prune`.

    Handles deleted `repoRoot` (e.g. cleaned-up Swarm worktree) by falling back to
    `repoCommonDir` and then `<workDir>/.git` (`gitdir:` + `commondir`).
    """
    if repo_root:
        rp = Path(repo_root)
        if rp.is_dir():
            common, _ = _resolve_git_common_dir(rp.resolve(), timeout=timeout)
            if common is not None:
                return common, True
    if repo_common_dir:
        rcd = Path(repo_common_dir)
        if rcd.is_dir():
            common, _ = _resolve_git_common_dir(
                rcd.resolve(), timeout=timeout, is_git_dir=True
            )
            if common is not None:
                return common, True
    if worktree_path:
        wt_str = _strip_trailing_sep(worktree_path)
        if wt_str and not os.path.islink(wt_str):
            wt_p = Path(wt_str)
            if wt_p.is_dir():
                kind, _gd, common = _discover_worktree_dotgit_info(wt_p.resolve())
                if kind == "linked_worktree" and common is not None:
                    verified, _ = _resolve_git_common_dir(
                        common, timeout=timeout, is_git_dir=True
                    )
                    if verified is not None:
                        return verified, True
    return None


@dataclass
class _WorktreeInspection:
    ok: bool
    reason: str
    git_target: Optional[Path]
    is_git_dir: bool
    expected_wt: Optional[Path]
    exists_on_disk: bool
    parent_repo_missing: bool = False


def _inspect_managed_worktree_internal(
    repo_root: Union[str, Path],
    delegations_dir: Union[str, Path],
    job_id: str,
    worktree_path: Union[str, Path],
    *,
    force: bool = False,
    repo_common_dir: Optional[Union[str, Path]] = None,
    timeout: float = 10.0,
) -> _WorktreeInspection:
    """Read-only inspection shared by `inspect_managed_worktree_for_cleanup` and `remove_managed_worktree`.

    Uses `git --no-optional-locks` for all git inspections so the index is never modified.
    When `repo_root` no longer exists (e.g. a deleted Swarm workspace), falls back to
    `repo_common_dir` and then `<workDir>/.git` (`gitdir:` + `commondir`). Under `force=True`,
    if the parent `.git` repo itself was deleted (`dangling_gitdir` / missing repo), marks
    `parent_repo_missing=True` so forced cleanup can safely remove `<delegations_dir>/worktrees/<job_id>`.
    """
    expected_wt, shape_err = _validate_worktree_path_shape(
        delegations_dir, job_id, worktree_path
    )
    if expected_wt is None:
        return _WorktreeInspection(
            False, shape_err or "path_mismatch", None, False, None, False
        )

    if os.path.islink(_strip_trailing_sep(expected_wt)):
        return _WorktreeInspection(
            False, "symlink_rejected", None, False, expected_wt, False
        )

    exists_on_disk = expected_wt.exists()
    if exists_on_disk and not expected_wt.is_dir():
        return _WorktreeInspection(
            False, "worktree_not_directory", None, False, expected_wt, True
        )

    repo_path: Optional[Path] = None
    if isinstance(repo_root, (str, Path)) and str(repo_root).strip():
        repo_path = Path(repo_root).resolve()

    git_target: Optional[Path] = None
    is_git_dir = False
    worktrees: Optional[Dict[Path, Dict[str, Any]]] = None
    list_err: Optional[str] = None
    had_live_parent_repo = False

    # 1. Primary: manifest.repoRoot (when it still exists on disk)
    if repo_path is not None and repo_path.is_dir():
        worktrees, list_err = _list_git_worktrees(repo_path, timeout=timeout)
        if worktrees is not None:
            had_live_parent_repo = True
            if expected_wt in worktrees:
                git_target = repo_path
                is_git_dir = False
            else:
                # Repo exists and is a valid Git repo, but does not register expected_wt.
                # Only allow dangling-gitdir fallback under force=True (e.g., nested .git
                # was deleted inside an outer Git repo). Plain unregistered dirs and live
                # foreign-repo worktrees remain strictly rejected as unregistered_worktree!
                if force and exists_on_disk:
                    dot_kind, _gd, _cd = _discover_worktree_dotgit_info(expected_wt)
                    if dot_kind == "dangling_gitdir":
                        return _WorktreeInspection(
                            True,
                            "ok",
                            None,
                            False,
                            expected_wt,
                            True,
                            parent_repo_missing=True,
                        )
                    if dot_kind == "symlink":
                        return _WorktreeInspection(
                            False, "symlink_rejected", repo_path, False, expected_wt, True
                        )
                return _WorktreeInspection(
                    False,
                    "unregistered_worktree",
                    repo_path,
                    False,
                    expected_wt,
                    exists_on_disk,
                )

    # 2. Fallback A: manifest.repoCommonDir (when repoRoot was deleted or is no longer a Git repo)
    if git_target is None and not had_live_parent_repo and repo_common_dir:
        rcd_str = str(repo_common_dir).strip()
        if rcd_str:
            rcd_path = Path(rcd_str).resolve()
            if rcd_path.is_dir():
                wt_map, wt_err = _list_git_worktrees(
                    rcd_path, timeout=timeout, is_git_dir=True
                )
                if wt_map is not None:
                    had_live_parent_repo = True
                    if expected_wt in wt_map:
                        git_target = rcd_path
                        is_git_dir = True
                        worktrees = wt_map
                    else:
                        if force and exists_on_disk:
                            dot_kind, _gd, _cd = _discover_worktree_dotgit_info(
                                expected_wt
                            )
                            if dot_kind == "dangling_gitdir":
                                return _WorktreeInspection(
                                    True,
                                    "ok",
                                    None,
                                    False,
                                    expected_wt,
                                    True,
                                    parent_repo_missing=True,
                                )
                            if dot_kind == "symlink":
                                return _WorktreeInspection(
                                    False,
                                    "symlink_rejected",
                                    rcd_path,
                                    True,
                                    expected_wt,
                                    True,
                                )
                        return _WorktreeInspection(
                            False,
                            "unregistered_worktree",
                            rcd_path,
                            True,
                            expected_wt,
                            exists_on_disk,
                        )
                elif list_err is None:
                    list_err = wt_err

    # 3. Fallback B: parse `<workDir>/.git` (`gitdir:` + `commondir`) for legacy manifests
    #    missing repoCommonDir when repoRoot was deleted, or detect deleted parent `.git`.
    if git_target is None and not had_live_parent_repo:
        if exists_on_disk:
            dot_kind, _gd, disc_common = _discover_worktree_dotgit_info(expected_wt)
            if dot_kind == "symlink":
                return _WorktreeInspection(
                    False, "symlink_rejected", None, False, expected_wt, True
                )
            if dot_kind == "standalone_repo":
                return _WorktreeInspection(
                    False, "git_common_dir_mismatch", None, False, expected_wt, True
                )
            if dot_kind == "linked_worktree" and disc_common is not None:
                wt_map, wt_err = _list_git_worktrees(
                    disc_common, timeout=timeout, is_git_dir=True
                )
                if wt_map is not None:
                    if expected_wt in wt_map:
                        git_target = disc_common
                        is_git_dir = True
                        worktrees = wt_map
                    else:
                        return _WorktreeInspection(
                            False,
                            "unregistered_worktree",
                            disc_common,
                            True,
                            expected_wt,
                            True,
                        )
                elif force:
                    return _WorktreeInspection(
                        True,
                        "ok",
                        None,
                        False,
                        expected_wt,
                        True,
                        parent_repo_missing=True,
                    )
                else:
                    return _WorktreeInspection(
                        False,
                        wt_err or list_err or "git_worktree_list_failed",
                        disc_common,
                        True,
                        expected_wt,
                        True,
                    )
            elif force and (
                dot_kind == "dangling_gitdir"
                or (
                    dot_kind == "none"
                    and (repo_path is None or not repo_path.is_dir())
                )
            ):
                return _WorktreeInspection(
                    True,
                    "ok",
                    None,
                    False,
                    expected_wt,
                    True,
                    parent_repo_missing=True,
                )
            else:
                return _WorktreeInspection(
                    False,
                    list_err or "parent_repo_missing",
                    repo_path,
                    False,
                    expected_wt,
                    True,
                )
        else:
            return _WorktreeInspection(
                False,
                list_err or "unregistered_worktree",
                repo_path,
                False,
                expected_wt,
                False,
            )

    assert git_target is not None and worktrees is not None
    entry = worktrees.get(expected_wt)
    if entry is None:
        return _WorktreeInspection(
            False, "unregistered_worktree", git_target, is_git_dir, expected_wt, exists_on_disk
        )

    # Re-check symlink right before filesystem / git operations
    if os.path.islink(_strip_trailing_sep(expected_wt)):
        return _WorktreeInspection(
            False, "symlink_rejected", git_target, is_git_dir, expected_wt, False
        )

    if not force and entry.get("locked"):
        return _WorktreeInspection(
            False, "worktree_locked", git_target, is_git_dir, expected_wt, exists_on_disk
        )

    if not exists_on_disk:
        if not force:
            head_ok, head_reason = _check_commit_referenced(
                git_target, entry.get("head"), timeout=timeout, is_git_dir=is_git_dir
            )
            if not head_ok:
                return _WorktreeInspection(
                    False, head_reason, git_target, is_git_dir, expected_wt, False
                )
        return _WorktreeInspection(
            True, "ok", git_target, is_git_dir, expected_wt, False
        )

    repo_common, repo_common_err = _resolve_git_common_dir(
        git_target, timeout=timeout, is_git_dir=is_git_dir
    )
    if repo_common is None:
        return _WorktreeInspection(
            False,
            repo_common_err or "git_common_dir_failed",
            git_target,
            is_git_dir,
            expected_wt,
            True,
        )
    wt_common, wt_common_err = _resolve_git_common_dir(expected_wt, timeout=timeout)
    if wt_common is None:
        if not (force and not (expected_wt / ".git").exists()):
            return _WorktreeInspection(
                False,
                wt_common_err or "git_common_dir_failed",
                git_target,
                is_git_dir,
                expected_wt,
                True,
            )
    elif wt_common != repo_common:
        return _WorktreeInspection(
            False, "git_common_dir_mismatch", git_target, is_git_dir, expected_wt, True
        )

    if not force:
        try:
            st_proc = subprocess.run(
                [
                    "git",
                    "--no-optional-locks",
                    "-C",
                    str(expected_wt),
                    "status",
                    "--porcelain",
                    "--untracked-files=all",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return _WorktreeInspection(
                False, "git_status_timeout", git_target, is_git_dir, expected_wt, True
            )
        except (OSError, subprocess.SubprocessError):
            return _WorktreeInspection(
                False, "git_status_failed", git_target, is_git_dir, expected_wt, True
            )
        if st_proc.returncode != 0:
            return _WorktreeInspection(
                False, "git_status_failed", git_target, is_git_dir, expected_wt, True
            )
        if st_proc.stdout.strip():
            return _WorktreeInspection(
                False, "dirty_worktree", git_target, is_git_dir, expected_wt, True
            )

        head_ok, head_reason = _check_worktree_head_referenced(
            git_target, expected_wt, timeout=timeout, is_git_dir=is_git_dir
        )
        if not head_ok:
            return _WorktreeInspection(
                False, head_reason, git_target, is_git_dir, expected_wt, True
            )

    return _WorktreeInspection(
        True, "ok", git_target, is_git_dir, expected_wt, True
    )


def inspect_managed_worktree_for_cleanup(
    repo_root: Union[str, Path],
    delegations_dir: Union[str, Path],
    job_id: str,
    worktree_path: Union[str, Path],
    *,
    force: bool = False,
    repo_common_dir: Optional[Union[str, Path]] = None,
    timeout: float = 10.0,
) -> Tuple[bool, str]:
    """Strictly read-only check mirroring `remove_managed_worktree(..., force=force)`.

    Runs the exact same symlink, path, registration, `locked`, dirty (`git --no-optional-locks status`),
    and `HEAD` reachability (including missing-dir porcelain `HEAD`) checks without mutating
    the filesystem or refreshing Git's index.
    """
    insp = _inspect_managed_worktree_internal(
        repo_root,
        delegations_dir,
        job_id,
        worktree_path,
        force=force,
        repo_common_dir=repo_common_dir,
        timeout=timeout,
    )
    return insp.ok, insp.reason


def remove_managed_worktree(
    repo_root: Union[str, Path],
    delegations_dir: Union[str, Path],
    job_id: str,
    worktree_path: Union[str, Path],
    force: bool = False,
    *,
    prune_repo: bool = False,
    repo_common_dir: Optional[Union[str, Path]] = None,
    timeout: float = 30.0,
) -> Tuple[bool, str]:
    """Safely remove a managed Git worktree.

    Returns `(removed: bool, reason: str)`.
    - Rejects symlinks BEFORE resolving (`symlink_rejected`).
    - Verifies exact `<delegations_dir>/worktrees/<job_id>` path (`path_mismatch`).
    - Resolves parent Git repo from `repo_root`, falling back to `repo_common_dir` and
      `<workDir>/.git` (`gitdir:` + `commondir`) when `repo_root` no longer exists.
    - When `force=False` (default):
      - Refuses locked worktrees (`worktree_locked`), even when the directory is missing on disk.
      - Checks `git --no-optional-locks status --porcelain` and refuses if dirty (`dirty_worktree`).
      - Verifies `HEAD` commit is reachable from at least one persistent branch or tag
        (`refs/heads` or `refs/tags`), including porcelain `HEAD` when the directory is missing
        on disk; refuses otherwise (`unreferenced_detached_commits`).
      - Never calls repo-wide `git worktree prune` or `shutil.rmtree`.
    - When `force=True`:
      - Allows dirty, locked, and detached-unreferenced managed worktrees.
      - Attempts `git worktree remove --force --force` first; if that fails (e.g., nested
        submodules/build caches or read-only files), falls back to strictly bounded
        `shutil.rmtree` + best-effort unlock + prune (targeted remove if prune_repo=False).
      - If the parent `.git` repo itself was deleted (`dangling_gitdir`), safely removes the
        validated `<delegations_dir>/worktrees/<job_id>` directory via bounded `shutil.rmtree`.
    - Re-lists `git worktree list --porcelain` after removal (when a parent repo exists) to
      verify the exact target registration actually disappeared before returning `(True, "removed")`.
    """
    insp = _inspect_managed_worktree_internal(
        repo_root,
        delegations_dir,
        job_id,
        worktree_path,
        force=force,
        repo_common_dir=repo_common_dir,
        timeout=timeout,
    )
    if not insp.ok or insp.expected_wt is None:
        return False, insp.reason

    expected_wt = insp.expected_wt
    git_target = insp.git_target
    is_git_dir = insp.is_git_dir

    # Parent .git repo itself no longer exists: only allowed when force=True and strictly bounded
    if insp.parent_repo_missing or git_target is None:
        if not force:
            return False, insp.reason or "parent_repo_missing"
        return _safe_rmtree_managed_dir(delegations_dir, job_id, expected_wt)

    git_prefix = _git_repo_prefix(
        git_target, is_git_dir=is_git_dir, no_optional_locks=False
    )

    def _list_after() -> Tuple[Optional[Set[Path]], Optional[str]]:
        if is_git_dir:
            return _list_registered_worktrees(git_target, timeout=timeout, is_git_dir=True)
        return _list_registered_worktrees(git_target, timeout=timeout)

    def _unlock_and_prune() -> None:
        try:
            subprocess.run(
                [*git_prefix, "worktree", "unlock", str(expected_wt)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        if prune_repo:
            prune_repo_worktrees(git_target, is_git_dir=is_git_dir, timeout=timeout)
        else:
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    [*git_prefix, "worktree", "remove", "--force", "--force", str(expected_wt)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    timeout=timeout, check=False,
                )

    # If registered in git but missing on disk, perform TARGETED removal ONLY
    # (for force=False, never repo-wide `git worktree prune`), then re-list to verify.
    if not insp.exists_on_disk:
        rm_cmd = [*git_prefix, "worktree", "remove"]
        if force:
            rm_cmd.extend(["--force", "--force"])
        rm_cmd.append(str(expected_wt))
        try:
            rm_missing = subprocess.run(
                rm_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return False, "git_worktree_remove_timeout"
        except (OSError, subprocess.SubprocessError):
            return False, "git_worktree_remove_error"

        registered_after, list_err_after = _list_after()
        if registered_after is None:
            return False, list_err_after or "git_worktree_list_failed"
        if expected_wt not in registered_after and (rm_missing.returncode == 0 or force):
            return True, "removed"
        if force:
            _unlock_and_prune()
            registered_after, list_err_after = _list_after()
            if registered_after is None:
                return False, list_err_after or "git_worktree_list_failed"
            if expected_wt not in registered_after:
                return True, "removed"
        return False, "missing_worktree_still_registered" if prune_repo else "worktree_still_registered"

    cmd = [*git_prefix, "worktree", "remove"]
    if force:
        cmd.extend(["--force", "--force"])
    cmd.append(str(expected_wt))

    remove_rc: Optional[int] = None
    remove_err = ""
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
        remove_rc = proc.returncode
        remove_err = (proc.stderr or proc.stdout or "").strip()
    except subprocess.TimeoutExpired:
        if not force:
            return False, "git_worktree_remove_timeout"
        remove_err = "git_worktree_remove_timeout"
    except (OSError, subprocess.SubprocessError):
        if not force:
            return False, "git_worktree_remove_error"
        remove_err = "git_worktree_remove_error"

    if remove_rc != 0 or expected_wt.exists():
        if not force:
            if remove_rc != 0:
                if "modified or untracked" in remove_err.lower() or "dirty" in remove_err.lower():
                    return False, "dirty_worktree"
                if "locked" in remove_err.lower():
                    return False, "worktree_locked"
                return (
                    False,
                    f"git_worktree_remove_failed: {remove_err}"
                    if remove_err
                    else "git_worktree_remove_failed",
                )
            return False, "worktree_still_exists"

        # Safe force fallback: strictly bounded rmtree + unlock + git worktree prune
        if expected_wt.exists():
            rm_ok, rm_reason = _safe_rmtree_managed_dir(
                delegations_dir, job_id, expected_wt
            )
            if not rm_ok:
                return False, rm_reason
        _unlock_and_prune()

    registered_after, list_err_after = _list_after()
    if registered_after is None:
        return False, list_err_after or "git_worktree_list_failed"
    if expected_wt in registered_after:
        if force:
            _unlock_and_prune()
            registered_after, list_err_after = _list_after()
            if registered_after is None:
                return False, list_err_after or "git_worktree_list_failed"
            if expected_wt not in registered_after:
                return True, "removed"
        return False, "worktree_still_registered"

    return True, "removed"


def remove_orphan_worktree_dir(
    delegations_dir: Union[str, Path],
    dir_name: str,
    *,
    prune_repo: bool = False,
    timeout: float = 30.0,
) -> Tuple[bool, str, Optional[Path]]:
    """Safely remove an orphan directory inside `<delegations_dir>/worktrees/<dir_name>`.

    Returns `(removed, reason, discovered_git_common_dir)`.
    Rejects symlinks, invalid job IDs, and standalone `.git/` repositories.
    """
    try:
        safe_id = _validate_job_id(dir_name)
    except ValueError:
        return False, "invalid_job_id", None

    delegations_resolved = Path(delegations_dir).resolve()
    target = delegations_resolved / "worktrees" / safe_id
    expected_wt, shape_err = _validate_worktree_path_shape(
        delegations_dir, safe_id, target
    )
    if expected_wt is None:
        return False, shape_err or "path_mismatch", None
    if os.path.islink(_strip_trailing_sep(expected_wt)):
        return False, "symlink_rejected", None
    if not expected_wt.exists():
        return True, "removed", None
    if not expected_wt.is_dir():
        return False, "worktree_not_directory", None

    dot_kind, _gd, common_dir = _discover_worktree_dotgit_info(expected_wt)
    if dot_kind == "symlink":
        return False, "symlink_rejected", None
    if dot_kind == "standalone_repo":
        return False, "standalone_repo_rejected", None

    verified_common: Optional[Path] = None
    if dot_kind == "linked_worktree" and common_dir is not None:
        verified_common, _ = _resolve_git_common_dir(
            common_dir, timeout=timeout, is_git_dir=True
        )
        if verified_common is not None:
            try:
                subprocess.run(
                    [
                        "git",
                        "--git-dir",
                        str(verified_common),
                        "worktree",
                        "remove",
                        "--force",
                        "--force",
                        str(expected_wt),
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass

    if expected_wt.exists():
        rm_ok, rm_reason = _safe_rmtree_managed_dir(
            delegations_dir, safe_id, expected_wt
        )
        if not rm_ok:
            return False, rm_reason, verified_common

    if verified_common is not None:
        try:
            subprocess.run(
                [
                    "git",
                    "--git-dir",
                    str(verified_common),
                    "worktree",
                    "unlock",
                    str(expected_wt),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        if prune_repo:
            prune_repo_worktrees(verified_common, is_git_dir=True, timeout=timeout)

    return True, "removed", verified_common


# ---------------------------------------------------------------------------
# 6. High-Level Round Runner
# ---------------------------------------------------------------------------


@dataclass
class AppServerRoundConfig:
    codex_bin: Optional[str]
    job_id: str
    job_dir: Path
    round_num: int
    cwd: str
    prompt_text: str
    mode: str = "yolo"
    run_id: Optional[str] = None
    thread_id: Optional[str] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    service_tier: Optional[str] = None
    images: Tuple[str, ...] = ()
    output_schema: Optional[Dict[str, Any]] = None
    output_schema_path: Optional[Path] = None
    disabled_plugin_ids: Optional[List[str]] = None
    developer_instructions: Optional[str] = None
    config_overrides: Optional[Dict[str, Any]] = None
    ephemeral: bool = False
    listen_url: str = "stdio://"
    extra_args: Tuple[str, ...] = ()
    result_file: Optional[Path] = None
    round_events_file: Optional[Path] = None
    master_events_file: Optional[Path] = None
    stream_file: Optional[Path] = None
    stderr_file: Optional[Path] = None
    env: Optional[Dict[str, str]] = None
    rpc_timeout: float = 30.0
    turn_timeout: Optional[float] = None
    poll_interval: float = 0.1
    close_grace_timeout: float = 5.0
    resume_conflict_retry_delays: Tuple[float, ...] = DEFAULT_RESUME_CONFLICT_RETRY_DELAYS
    client_name: str = DEFAULT_CLIENT_NAME
    client_version: str = DEFAULT_CLIENT_VERSION
    baseline_token_usage: Optional[Dict[str, Any]] = None
    session_op: str = "start"
    handoff_inject_items: Optional[List[Dict[str, Any]]] = None
    handoff_inline_fallback_text: Optional[str] = None
    fork_source_thread_id: Optional[str] = None
    fork_last_turn_id: Optional[str] = None
    steer_write_timeout: float = 3.0


@dataclass
class AppServerRoundResult:
    thread_id: Optional[str]
    turn_id: Optional[str]
    turn_status: str  # "completed" | "interrupted" | "failed" | "stopped"
    final_message: Optional[str]
    result_written: bool
    result_file: Optional[Path]
    error_message: Optional[str]
    exit_code: Optional[int]
    last_tool: Optional[str]
    phase: str
    token_usage: Optional[Dict[str, Any]]
    latest_diff: Optional[str]
    latest_plan: Optional[List[Dict[str, Any]]]
    control_socket_path: Optional[Path]
    timings: Dict[str, Optional[str]] = field(default_factory=dict)
    steer_count: int = 0
    turn_confirmed_terminal: bool = True
    turn_submit_uncertain: bool = False
    pre_submit_turn_ids: Optional[List[str]] = None
    protocol_error: bool = False
    control_socket_stat: Optional[Dict[str, int]] = None
    io_errors: List[str] = field(default_factory=list)
    steer_receipts: List[Dict[str, Any]] = field(default_factory=list)
    compaction_count: int = 0
    context_window_fill_pct: Optional[float] = None
    last_input_fill_pct: Optional[float] = None
    round_token_usage: Optional[Dict[str, Any]] = None
    inject_fallback_used: bool = False
    inject_uncertain: bool = False
    handoff_delivery_state: Optional[str] = None
    forked_from_thread_id: Optional[str] = None
    forked_last_turn_id: Optional[str] = None

    @property
    def ok(self) -> bool:
        return (
            self.turn_status == "completed"
            and not self.error_message
            and (self.exit_code is None or self.exit_code == 0)
        )


def _load_output_schema(config: AppServerRoundConfig) -> Optional[Dict[str, Any]]:
    if config.output_schema is not None:
        return config.output_schema
    if config.output_schema_path is not None and config.output_schema_path.is_file():
        data = json.loads(config.output_schema_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    return None


def _resolve_fork_turn(thread: Any, source: str, requested: Optional[str]) -> str:
    ids = _extract_valid_turn_ids(thread)
    if ids is None or thread.get("id") != source or len(ids) != len(set(ids)):
        raise AppServerError("Invalid fork source thread or turn IDs")
    completed = []
    for turn_id, turn in zip(ids, thread["turns"]):
        status = turn.get("status")
        if not isinstance(status, str) or not status.strip():
            raise AppServerError("Invalid fork source turn status")
        if status == "completed":
            completed.append(turn_id)
    if requested is not None:
        if requested not in completed:
            raise AppServerError(f"Fork turn {requested!r} missing or not completed")
        return requested
    if not completed:
        raise AppServerError("Fork source has no completed turns")
    return completed[-1]


def _check_fork_ids(ids: Optional[List[str]], source_prefix: List[str]) -> Optional[List[str]]:
    if ids == source_prefix:
        return ids
    # A truncated tail cannot certify the baseline. A conflicting history
    # must never reach turn/start, even if the other RPC omits its turns.
    if ids and source_prefix[-len(ids):] != ids:
        raise AppServerError("Fork history differs from the requested source prefix")
    return None


def _pre_submit_ids(
    client: AppServerClient, tid: str, thread: Any, op: str, is_unix: bool, timeout: float,
    source_prefix: Optional[List[str]] = None,
) -> Optional[List[str]]:
    ids = _extract_valid_turn_ids(thread)
    if op not in ("resume", "fork"):
        return ids or []
    if source_prefix is not None:
        _check_fork_ids(ids, source_prefix)
    if op == "fork" or (is_unix and ids is None):
        ids = None
        try:
            read = client.thread_read(tid, include_turns=True, timeout=min(5.0, float(timeout)))
            obj = read.get("thread") if isinstance(read, dict) else None
            if isinstance(obj, dict) and obj.get("id") == tid:
                ids = _extract_valid_turn_ids(obj)
        except (AppServerError, OSError, ValueError):
            pass
    if source_prefix is not None:
        return _check_fork_ids(ids, source_prefix)
    # An empty history cannot be trusted after forking a known completed turn.
    return None if op == "fork" and not ids else ids


class _RegistrationError(AppServerError):
    """Registration failed after a turn was submitted and interruption attempted."""


def run_app_server_round(
    config: AppServerRoundConfig,
    *,
    spawn_under_lock: Optional[Callable[[Callable[[], Any]], Any]] = None,
    on_thread_started: Optional[
        Callable[[str, Optional[int], Optional[Path]], None]
    ] = None,
    on_turn_submitting: Optional[Callable[[str], None]] = None,
    send_turn_start_under_lock: Optional[
        Callable[[str, Optional[Sequence[str]], Callable[[], None]], None]
    ] = None,
    on_turn_submit_rejected: Optional[Callable[[Exception], None]] = None,
    on_turn_started: Optional[Callable[[str], None]] = None,
    on_turn_ready: Optional[Callable[[str], None]] = None,
    on_history_delivered: Optional[Callable[[], None]] = None,
    on_progress: Optional[
        Callable[[Optional[str], str, Optional[Dict[str, Any]]], None]
    ] = None,
    on_control_socket_started: Optional[
        Callable[[Path, Optional[Dict[str, int]]], None]
    ] = None,
    is_externally_stopped: Optional[Callable[[], bool]] = None,
    on_control_socket_ready: Optional[
        Callable[[Path, Optional[Dict[str, int]]], None]
    ] = None,
    on_compaction: Optional[Callable[[int], None]] = None,
) -> AppServerRoundResult:
    """Run one complete round against `codex app-server` with live JobControlServer."""
    # Validate inputs upfront before spawning any subprocess or binding sockets
    is_stdio = config.listen_url == "stdio://"
    listen_url = "stdio://" if is_stdio else validate_unix_app_server_url(config.listen_url)
    is_unix = not is_stdio
    op = config.session_op
    if op == "start" and config.thread_id is not None:
        op = "resume"
    resume_id = None
    source_id = None
    requested_turn = None
    if op == "resume":
        resume_id = _required_text(config.thread_id, "thread_id")
    elif op == "fork":
        source_id = _required_text(config.fork_source_thread_id, "fork_source_thread_id")
        if config.fork_last_turn_id is not None:
            requested_turn = _required_text(config.fork_last_turn_id, "fork_last_turn_id")
    elif op == "handoff_inject":
        _validate_inject_items(config.handoff_inject_items)
    elif op != "start":
        raise ValueError(f"Unknown session_op: {op!r}")
    validated_plugins = validate_disabled_plugin_ids(config.disabled_plugin_ids)
    validated_run_id = _validate_run_id(config.run_id) if config.run_id is not None else None
    policies = map_mode_to_policies(config.mode, cwd=config.cwd)
    approval_policy = policies["approvalPolicy"]
    sandbox = policies["sandbox"]
    sandbox_policy = policies["sandboxPolicy"]
    output_schema = _load_output_schema(config)

    job_dir = Path(config.job_dir)
    job_dir.mkdir(parents=True, exist_ok=True)

    result_file = config.result_file or (job_dir / f"round-{config.round_num}-result.json")
    round_events_file = config.round_events_file or (
        job_dir / f"round-{config.round_num}-events.jsonl"
    )
    master_events_file = config.master_events_file or (job_dir / "events.jsonl")
    stream_file = config.stream_file or (job_dir / "stream.jsonl")
    stderr_file = config.stderr_file or (job_dir / f"round-{config.round_num}-stderr.log")
    control_sock_path = resolve_control_socket_path(
        job_dir, config.job_id, run_id=validated_run_id
    )

    timings: Dict[str, Optional[str]] = {
        "spawnedAt": None,
        "initializedAt": None,
        "threadReadyAt": None,
        "turnStartedAt": None,
        "firstEventAt": None,
        "turnCompletedAt": None,
        "processExitedAt": None,
    }

    if is_externally_stopped is not None and is_externally_stopped():
        return AppServerRoundResult(
            thread_id=resume_id,
            turn_id=None,
            turn_status="stopped",
            final_message=None,
            result_written=False,
            result_file=result_file,
            error_message=None,
            exit_code=None,
            last_tool=None,
            phase="stopped",
            token_usage=None,
            latest_diff=None,
            latest_plan=None,
            control_socket_path=None,
            timings=timings,
            steer_count=0,
            turn_confirmed_terminal=True,
        )

    normalizer = NotificationNormalizer(
        round_num=config.round_num,
        round_events_file=round_events_file,
        master_events_file=master_events_file,
        stream_file=stream_file,
        expected_thread_id=resume_id,
        defer_until_bound=True,
    )

    state_lock = threading.Lock()
    lifecycle = TurnLifecycleCoordinator()
    active_thread_id: Optional[str] = resume_id
    active_turn_id: Optional[str] = None
    turn_completed_info: Optional[Dict[str, Any]] = None
    steer_count = 0
    interrupt_sent = False
    eof_error: Optional[Exception] = None
    fatal_error: Optional[Exception] = None

    turn_done_event = threading.Event()
    eof_event = threading.Event()

    client: Optional[AppServerClient] = None
    control_server: Optional[JobControlServer] = None

    def _emit_progress() -> None:
        if on_progress is None:
            return
        lt, ph, tu = normalizer.snapshot_status()
        try:
            if on_compaction is not None:
                on_compaction(normalizer.compaction_count)
            on_progress(lt, ph, tu)
        except Exception:
            pass

    def _record_fatal_error(exc: Exception) -> None:
        nonlocal fatal_error
        with state_lock:
            if fatal_error is None:
                fatal_error = exc
        turn_done_event.set()

    def _on_notification(method: str, params: Any) -> None:
        nonlocal turn_completed_info
        try:
            progress_changed, completed = normalizer.handle_notification(method, params)
            if timings["firstEventAt"] is None and normalizer.first_event_at is not None:
                timings["firstEventAt"] = normalizer.first_event_at
            if completed is not None:
                with state_lock:
                    lifecycle.begin_closing()
                    if client is not None:
                        client.set_approval_scope(None, None)
                    if turn_completed_info is None:
                        turn_completed_info = completed
                        timings["turnCompletedAt"] = now_iso()
            if progress_changed:
                _emit_progress()
            if completed is not None:
                turn_done_event.set()
        except Exception as exc:
            _record_fatal_error(exc)
            raise

    def _on_server_request(req_id: Union[int, str], method: str, params: Any) -> None:
        assert client is not None
        exp_tid, exp_turn = client.get_approval_scope()
        result, err = handle_server_request(
            method,
            params,
            mode=config.mode,
            approval_policy=approval_policy,
            expected_thread_id=exp_tid,
            expected_turn_id=exp_turn,
        )
        # Respond to server FIRST so best-effort log I/O can never block or drop replies
        if err is not None:
            client.respond_error(req_id, err[0], err[1])
            normalizer.write_stream_event(
                {
                    "type": "server_request.handled",
                    "method": method,
                    "errorCode": err[0],
                    "errorMessage": err[1],
                }
            )
        else:
            client.respond(req_id, result)
            normalizer.write_stream_event(
                {
                    "type": "server_request.handled",
                    "method": method,
                    "response": result,
                }
            )

    def _on_eof(exc: Optional[Exception]) -> None:
        nonlocal eof_error
        eof_error = exc
        eof_event.set()

    def _handle_control_cmd(req: Dict[str, Any]) -> Dict[str, Any]:
        nonlocal steer_count, interrupt_sent
        cmd = req.get("cmd")
        if cmd == "ping":
            with state_lock:
                tid = active_thread_id
                cur_turn = active_turn_id if not turn_done_event.is_set() else None
            lt, ph, tu = normalizer.snapshot_status()
            return {
                "ok": True,
                "jobId": config.job_id,
                "runId": validated_run_id,
                "threadId": tid,
                "activeTurnId": cur_turn,
                "phase": ph,
                "lastTool": lt,
                "tokenUsage": tu,
            }

        if cmd == "steer":
            with state_lock:
                tid = active_thread_id
                cur_turn = active_turn_id if not turn_done_event.is_set() else None
            admission = lifecycle.state
            if not tid or not cur_turn or client is None or admission != "accepting":
                err_msg = "No active turn to steer"
                code = "turn_interrupting" if admission == "interrupting" else "no_active_turn"
                normalizer.write_stream_event(
                    {
                        "type": "steer",
                        "ok": False,
                        "threadId": tid,
                        "turnId": cur_turn,
                        "error": err_msg,
                    }
                )
                return {"ok": False, "error": err_msg, "code": code}

            raw_message = req.get("message")
            message = raw_message if isinstance(raw_message, str) else ""
            raw_images = req.get("images")
            images = (
                [str(x) for x in raw_images if isinstance(x, str) and x]
                if isinstance(raw_images, list)
                else []
            )
            if not message.strip() and not images:
                return {"ok": False, "error": "Steer requires non-empty message or images"}

            # Validate expectedTurnId locally against active_turn_id BEFORE sending RPC
            explicit_expected = req.get("expectedTurnId")
            if explicit_expected is not None:
                if not isinstance(explicit_expected, str) or not explicit_expected.strip():
                    err_msg = "Invalid expectedTurnId"
                    normalizer.write_stream_event(
                        {
                            "type": "steer",
                            "ok": False,
                            "threadId": tid,
                            "turnId": cur_turn,
                            "message": message,
                            "error": err_msg,
                            "code": "stale_turn_id",
                        }
                    )
                    return {"ok": False, "code": "stale_turn_id", "error": err_msg}
                expected_turn_id = explicit_expected.strip()
                if expected_turn_id != cur_turn:
                    err_msg = (
                        f"Stale expectedTurnId: got {expected_turn_id!r}, active={cur_turn!r}"
                    )
                    normalizer.write_stream_event(
                        {
                            "type": "steer",
                            "ok": False,
                            "threadId": tid,
                            "turnId": expected_turn_id,
                            "activeTurnId": cur_turn,
                            "message": message,
                            "error": err_msg,
                            "code": "stale_turn_id",
                        }
                    )
                    return {"ok": False, "code": "stale_turn_id", "error": err_msg}
            else:
                expected_turn_id = cur_turn

            steer_input = build_user_input(message, images)
            client_id = next(
                (v.strip() for v in (req.get("clientUserMessageId"), req.get("clientId"))
                 if isinstance(v, str) and v.strip()),
                f"steer-{uuid.uuid4().hex[:16]}",
            )
            try:
                normalizer.register_steer_attempt(client_id)
            except ValueError as exc:
                return {"ok": False, "code": "duplicate_client_id", "clientId": client_id,
                        "error": str(exc)}
            rpc_error = None
            rpc_code = None
            try:
                client.turn_steer(
                    tid, expected_turn_id, steer_input, timeout=config.rpc_timeout,
                    client_user_message_id=client_id, _write_timeout=config.steer_write_timeout,
                )
            except AppServerRpcError as exc:
                outcome, rpc_error, rpc_code = "rejected", exc.message, exc.code
            except AppServerTimeoutError as exc:
                outcome, rpc_error = "rpc_timeout", str(exc)
            except AppServerError as exc:
                # A disconnected or malformed reply cannot establish rejection.
                outcome, rpc_error = "disconnected", str(exc)
            else:
                outcome = "acked"
                with state_lock:
                    steer_count += 1
            receipt = normalizer.record_steer_rpc_outcome(
                client_id, outcome, error=rpc_error, code=rpc_code,
            )
            reply = {
                "ok": outcome == "acked", "threadId": tid, "turnId": expected_turn_id,
                "clientId": client_id, "rpcOutcome": outcome,
                "observationOutcome": receipt["observationOutcome"],
            }
            if rpc_error is not None:
                reply["error"] = rpc_error
            if rpc_code is not None:
                reply["code"] = rpc_code
            normalizer.write_stream_event(
                {"type": "steer", **reply, "message": message, "images": images}
            )
            return reply

        if cmd == "interrupt":
            with state_lock:
                tid = active_thread_id
                cur_turn = active_turn_id if not turn_done_event.is_set() else None
                already_terminal = (
                    turn_done_event.is_set()
                    and _is_confirmed_terminal_completion(
                        turn_completed_info, active_thread_id, active_turn_id
                    )
                )
                existing_status = (
                    turn_completed_info.get("status")
                    if already_terminal and turn_completed_info is not None
                    else None
                )
            if not tid or not cur_turn or client is None:
                return {
                    "ok": False,
                    "interrupted": False,
                    "terminal": already_terminal,
                    "turnStatus": existing_status,
                    "threadId": tid,
                    "turnId": cur_turn,
                    "error": "No active turn to interrupt",
                }

            explicit_expected = req.get("expectedTurnId")
            if explicit_expected is not None:
                if not isinstance(explicit_expected, str) or not explicit_expected.strip():
                    return {
                        "ok": False,
                        "interrupted": False,
                        "terminal": False,
                        "code": "stale_turn_id",
                        "error": "Invalid expectedTurnId",
                    }
                if explicit_expected.strip() != cur_turn:
                    err_msg = (
                        f"Stale expectedTurnId: got {explicit_expected.strip()!r}, "
                        f"active={cur_turn!r}"
                    )
                    normalizer.write_stream_event(
                        {
                            "type": "interrupt",
                            "ok": False,
                            "threadId": tid,
                            "turnId": cur_turn,
                            "expectedTurnId": explicit_expected.strip(),
                            "code": "stale_turn_id",
                            "error": err_msg,
                        }
                    )
                    return {
                        "ok": False,
                        "interrupted": False,
                        "terminal": False,
                        "code": "stale_turn_id",
                        "threadId": tid,
                        "turnId": cur_turn,
                        "error": err_msg,
                    }

            if not lifecycle.begin_interrupting():
                return {"ok": False, "code": "no_active_turn", "interrupted": False,
                        "terminal": False, "error": "No active turn to interrupt"}
            client.set_approval_scope(None, None)
            rpc_timeout = min(10.0, config.rpc_timeout)
            try:
                client.turn_interrupt(tid, cur_turn, timeout=rpc_timeout)
            except AppServerError as exc:
                normalizer.write_stream_event(
                    {
                        "type": "interrupt",
                        "ok": False,
                        "threadId": tid,
                        "turnId": cur_turn,
                        "error": str(exc),
                    }
                )
                return {
                    "ok": False,
                    "interrupted": False,
                    "terminal": False,
                    "threadId": tid,
                    "turnId": cur_turn,
                    "error": str(exc),
                }

            with state_lock:
                interrupt_sent = True

            raw_wait = req.get("waitTimeout", 2.0)
            try:
                wait_s = max(0.0, min(10.0, float(raw_wait)))
            except (TypeError, ValueError):
                wait_s = 2.0

            if wait_s > 0.0 and not turn_done_event.is_set():
                wait_deadline = time.monotonic() + wait_s
                while not turn_done_event.is_set() and not eof_event.is_set():
                    rem = wait_deadline - time.monotonic()
                    if rem <= 0:
                        break
                    turn_done_event.wait(timeout=min(0.05, rem))

            with state_lock:
                terminal = (
                    turn_done_event.is_set()
                    and _is_confirmed_terminal_completion(
                        turn_completed_info, tid, cur_turn
                    )
                )
                terminal_status = (
                    turn_completed_info.get("status")
                    if terminal and turn_completed_info is not None
                    else None
                )

            require_terminal = bool(req.get("requireTerminal"))
            if require_terminal and not terminal:
                err_msg = "Turn did not reach terminal state within timeout after interrupt"
                normalizer.write_stream_event(
                    {
                        "type": "interrupt",
                        "ok": False,
                        "interrupted": True,
                        "terminal": False,
                        "threadId": tid,
                        "turnId": cur_turn,
                        "error": err_msg,
                    }
                )
                return {
                    "ok": False,
                    "interrupted": True,
                    "terminal": False,
                    "turnStatus": terminal_status,
                    "threadId": tid,
                    "turnId": cur_turn,
                    "error": err_msg,
                }

            normalizer.write_stream_event(
                {
                    "type": "interrupt",
                    "ok": True,
                    "interrupted": True,
                    "terminal": terminal,
                    "turnStatus": terminal_status,
                    "threadId": tid,
                    "turnId": cur_turn,
                }
            )
            return {
                "ok": True,
                "interrupted": True,
                "terminal": terminal,
                "turnStatus": terminal_status,
                "threadId": tid,
                "turnId": cur_turn,
            }

        return {"ok": False, "error": f"Unknown control command: {cmd!r}"}

    turn_status = "failed"
    error_message: Optional[str] = None
    final_message: Optional[str] = None
    result_written = False
    exit_code: Optional[int] = None
    turn_confirmed_terminal = True
    turn_submitted = False
    turn_submit_uncertain = False
    pre_submit_turn_ids: Optional[List[str]] = None
    protocol_error = False
    control_sock_stat: Optional[Dict[str, int]] = None
    pending_completion_write = False
    inject_fallback_used = False
    inject_uncertain = False
    forked_from = None
    forked_turn = None
    source_prefix = None
    delivery_state = "pending" if op == "handoff_inject" else None
    prompt_text = config.prompt_text

    try:
        try:
            client = AppServerClient(
                codex_bin=config.codex_bin,
                listen_url=listen_url,
                cwd=config.cwd,
                env=config.env,
                stderr_file=stderr_file,
                extra_args=config.extra_args,
                mode=config.mode,
                approval_policy=approval_policy,
                on_notification=_on_notification,
                on_server_request=_on_server_request,
                on_eof=_on_eof,
                on_callback_error=_record_fatal_error,
                spawn_under_lock=spawn_under_lock if is_stdio else None,
            )
        except AppServerSpawnAbortedError:
            turn_status = "stopped"
            turn_confirmed_terminal = True
            error_message = None
            client = None

        if client is not None:
            timings["spawnedAt"] = now_iso()

            control_server = JobControlServer(
                control_sock_path,
                _handle_control_cmd,
                run_id=validated_run_id,
            )
            control_server.start()
            control_sock_stat = control_server.socket_owner_stat
            for register in (on_control_socket_started, on_control_socket_ready):
                if register is not None:
                    try:
                        register(control_sock_path, control_sock_stat)
                    except Exception as exc:
                        raise AppServerError(f"Control socket registration failed: {exc}") from exc

            # 1. Initialize handshake
            client.initialize(
                client_name=config.client_name,
                client_version=config.client_version,
                experimental_api=True,
                timeout=config.rpc_timeout,
            )
            timings["initializedAt"] = now_iso()

            # 2. Establish a thread and snapshot history before submitting the turn.
            resume_aborted = False
            tid = ""
            thread_resp: Dict[str, Any] = {}
            if source_id is not None:
                read = client.thread_read(source_id, include_turns=True, timeout=config.rpc_timeout)
                resolved = _resolve_fork_turn(read.get("thread"), source_id, requested_turn)
                history_ids = _extract_valid_turn_ids(read["thread"])
                source_prefix = history_ids[:history_ids.index(resolved) + 1]
                tid, thread_resp = client.thread_fork(
                    source_id, last_turn_id=resolved, cwd=config.cwd,
                    developer_instructions=config.developer_instructions,
                    model=config.model, sandbox=sandbox, approval_policy=approval_policy,
                    service_tier=config.service_tier, config=config.config_overrides,
                    ephemeral=False, timeout=config.rpc_timeout,
                )
                if not tid or tid == source_id:
                    raise AppServerError("Fork did not return a distinct thread ID")
                forked_from, forked_turn = source_id, resolved
            elif resume_id is not None:
                retry_delays = tuple(
                    max(0.0, float(d))
                    for d in (config.resume_conflict_retry_delays or ())
                )
                max_attempts = 1 + len(retry_delays)
                for attempt in range(max_attempts):
                    if is_externally_stopped is not None and is_externally_stopped():
                        resume_aborted = True
                        break
                    try:
                        tid, thread_resp = client.thread_resume(
                            resume_id,
                            cwd=config.cwd,
                            model=config.model,
                            approval_policy=approval_policy,
                            sandbox=sandbox,
                            service_tier=config.service_tier,
                            config=config.config_overrides,
                            developer_instructions=config.developer_instructions,
                            timeout=config.rpc_timeout,
                        )
                        break
                    except AppServerRpcError as exc:
                        if not _is_thread_writer_conflict_error(exc):
                            raise
                        if attempt < len(retry_delays):
                            delay_s = retry_delays[attempt]
                            normalizer.write_stream_event(
                                {
                                    "type": "thread.resume_retry",
                                    "threadId": resume_id,
                                    "attempt": attempt + 1,
                                    "maxAttempts": max_attempts,
                                    "delaySec": delay_s,
                                    "error": exc.message,
                                }
                            )
                            sleep_deadline = time.monotonic() + delay_s
                            while time.monotonic() < sleep_deadline:
                                if (
                                    is_externally_stopped is not None
                                    and is_externally_stopped()
                                ):
                                    resume_aborted = True
                                    break
                                rem = sleep_deadline - time.monotonic()
                                if rem > 0.0:
                                    time.sleep(min(0.05, rem))
                            if resume_aborted:
                                break
                            continue
                        raise AppServerRpcError(
                            exc.code,
                            (
                                f"{exc.message} (still locked after {max_attempts} attempts; "
                                "another Codex process—such as Codex Desktop App or another CLI session—"
                                "currently holds the thread writer lock; close that thread view or start a new job)"
                            ),
                            data=exc.data,
                        ) from exc
            else:
                tid, thread_resp = client.thread_start(
                    cwd=config.cwd,
                    model=config.model,
                    approval_policy=approval_policy,
                    sandbox=sandbox,
                    service_tier=config.service_tier,
                    config=config.config_overrides,
                    developer_instructions=config.developer_instructions,
                    ephemeral=config.ephemeral,
                    timeout=config.rpc_timeout,
                )

            if resume_aborted:
                turn_status = "stopped"
                turn_confirmed_terminal = True
            else:
                thread_obj = thread_resp.get("thread") if isinstance(thread_resp, dict) else None
                pre_submit_turn_ids = _pre_submit_ids(
                    client, tid, thread_obj, op, is_unix, config.rpc_timeout, source_prefix,
                )

                with state_lock:
                    active_thread_id = tid
                timings["threadReadyAt"] = now_iso()
                normalizer.record_thread_ready(tid)

                if on_thread_started is not None:
                    try:
                        on_thread_started(tid, client.pid, control_sock_path)
                    except Exception as exc:
                        raise AppServerError(f"Thread registration failed: {exc}") from exc

            if resume_aborted or (
                is_externally_stopped is not None and is_externally_stopped()
            ):
                turn_status = "stopped"
                turn_confirmed_terminal = True
            else:
                # 3. Start turn
                if op == "handoff_inject":
                    assert config.handoff_inject_items is not None
                    try:
                        client.thread_inject_items(tid, config.handoff_inject_items,
                                                   timeout=config.rpc_timeout)
                    except (AppServerTimeoutError, AppServerTransportError):
                        delivery_state = "uncertain"
                        inject_uncertain = True
                        raise
                    except AppServerRpcError as exc:
                        fallback = config.handoff_inline_fallback_text
                        if (not is_confirmed_unknown_method_error(exc)
                                or not isinstance(fallback, str) or not fallback.strip()):
                            raise
                        inject_fallback_used = True
                        prompt_text = f"{fallback}\n\n{prompt_text}"
                        normalizer.write_stream_event({
                            "type": "handoff.inject_fallback", "threadId": tid,
                            "code": exc.code, "error": exc.message,
                        })
                    else:
                        delivery_state = "delivered"
                        if on_history_delivered:
                            on_history_delivered()
                input_items = build_user_input(prompt_text, config.images)
                turn_start_aborted = False
                turn_id: Optional[str] = None

                if send_turn_start_under_lock is not None:
                    def _wrapped_turn_start_send(raw_send: Callable[[], None]) -> None:
                        nonlocal turn_submitted, turn_confirmed_terminal, turn_submit_uncertain

                        def _tracked_send() -> None:
                            nonlocal turn_submitted, turn_confirmed_terminal, turn_submit_uncertain
                            turn_submitted = True
                            if is_unix:
                                turn_confirmed_terminal = False
                                turn_submit_uncertain = True
                            raw_send()

                        assert send_turn_start_under_lock is not None
                        send_turn_start_under_lock(
                            tid,
                            (
                                tuple(pre_submit_turn_ids)
                                if pre_submit_turn_ids is not None
                                else None
                            ),
                            _tracked_send,
                        )

                    try:
                        turn_id, _ = client.turn_start(
                            thread_id=tid,
                            input_items=input_items,
                            cwd=config.cwd,
                            model=config.model,
                            effort=config.effort,
                            service_tier=config.service_tier,
                            approval_policy=approval_policy,
                            sandbox_policy=sandbox_policy,
                            output_schema=output_schema,
                            disabled_plugin_ids=validated_plugins,
                            timeout=config.rpc_timeout,
                            _send_wrapper=_wrapped_turn_start_send,
                            _write_timeout=min(2.0, config.rpc_timeout),
                        )
                    except AppServerTurnStartAbortedError:
                        turn_start_aborted = True
                        turn_status = "stopped"
                        turn_submitted = False
                        turn_submit_uncertain = False
                        turn_confirmed_terminal = True
                    except AppServerRpcError as exc:
                        # Explicit JSON-RPC rejection from server confirms no turn started.
                        turn_submitted = False
                        turn_submit_uncertain = False
                        turn_confirmed_terminal = True
                        if on_turn_submit_rejected is not None:
                            try:
                                on_turn_submit_rejected(exc)
                            except Exception:
                                pass
                        raise
                else:
                    if on_turn_submitting is not None:
                        # Let exceptions propagate to abort BEFORE sending turn/start
                        # (turn_submitted remains False -> turn_confirmed_terminal stays True).
                        on_turn_submitting(tid)

                    if is_externally_stopped is not None and is_externally_stopped():
                        turn_start_aborted = True
                        turn_status = "stopped"
                        turn_confirmed_terminal = True
                    else:
                        turn_submitted = True
                        if is_unix:
                            turn_confirmed_terminal = False
                            turn_submit_uncertain = True
                        try:
                            turn_id, _ = client.turn_start(
                                thread_id=tid,
                                input_items=input_items,
                                cwd=config.cwd,
                                model=config.model,
                                effort=config.effort,
                                service_tier=config.service_tier,
                                approval_policy=approval_policy,
                                sandbox_policy=sandbox_policy,
                                output_schema=output_schema,
                                disabled_plugin_ids=validated_plugins,
                                timeout=config.rpc_timeout,
                            )
                        except AppServerRpcError as exc:
                            # Explicit JSON-RPC rejection from server confirms no turn started.
                            turn_submitted = False
                            turn_submit_uncertain = False
                            turn_confirmed_terminal = True
                            if on_turn_submit_rejected is not None:
                                try:
                                    on_turn_submit_rejected(exc)
                                except Exception:
                                    pass
                            raise

                if not turn_start_aborted and turn_id is not None:
                    turn_submit_uncertain = False
                    timings["turnStartedAt"] = now_iso()
                    turn_confirmed_terminal = False
                    stopped_during_start = bool(
                        is_externally_stopped is not None and is_externally_stopped()
                    )
                    if inject_fallback_used:
                        delivery_state = "delivered"

                    # Strictly bind normalizer to (tid, turn_id) and replay matching buffered events
                    _, early_done = normalizer.bind_turn(tid, turn_id)
                    if timings["firstEventAt"] is None and normalizer.first_event_at is not None:
                        timings["firstEventAt"] = normalizer.first_event_at

                    with state_lock:
                        active_turn_id = turn_id
                        if early_done is not None and turn_completed_info is None:
                            turn_completed_info = early_done
                            timings["turnCompletedAt"] = now_iso()
                            client.set_approval_scope(None, None)
                            turn_done_event.set()

                    if on_turn_started is not None:
                        try:
                            on_turn_started(turn_id)
                        except Exception as exc:
                            client.set_approval_scope(None, None)
                            lifecycle.begin_interrupting()
                            try:
                                client.turn_interrupt(tid, turn_id, timeout=min(5.0, config.rpc_timeout))
                                interrupt_result = "acknowledged"
                            except Exception as interrupt_exc:
                                interrupt_result = f"failed: {interrupt_exc}"
                            turn_done_event.wait(timeout=min(2.0, config.rpc_timeout))
                            with state_lock:
                                turn_confirmed_terminal = _is_confirmed_terminal_completion(
                                    turn_completed_info, tid, turn_id
                                )
                            raise _RegistrationError(
                                f"on_turn_started registration failed: {exc}. "
                                f"Interrupt {interrupt_result}, terminal confirmed={turn_confirmed_terminal}"
                            ) from exc
                    with state_lock:
                        if turn_done_event.is_set() or turn_completed_info is not None or stopped_during_start:
                            lifecycle.begin_closing()
                        else:
                            lifecycle.begin_accepting()
                            if lifecycle.state == "accepting":
                                client.set_approval_scope(tid, turn_id)
                    if on_turn_ready is not None:
                        on_turn_ready(turn_id)
                    _emit_progress()

                    # 4. Wait for turn completion, callback error, EOF, timeout, or external stop
                    turn_deadline = (
                        time.monotonic() + config.turn_timeout
                        if config.turn_timeout is not None
                        else None
                    )
                    external_interrupt_sent = False
                    external_interrupt_ok = False
                    external_interrupt_err: Optional[str] = None
                    external_interrupt_deadline: Optional[float] = None
                    poll_s = max(0.02, float(config.poll_interval))

                    if (
                        stopped_during_start
                        or (is_externally_stopped is not None and is_externally_stopped())
                    ) and not turn_done_event.is_set():
                        lifecycle.begin_interrupting()
                        client.set_approval_scope(None, None)
                        external_interrupt_sent = True
                        external_interrupt_deadline = time.monotonic() + 1.5
                        with state_lock:
                            already_sent = interrupt_sent
                        if not already_sent:
                            try:
                                client.turn_interrupt(tid, turn_id, timeout=1.5)
                                external_interrupt_ok = True
                                with state_lock:
                                    interrupt_sent = True
                            except AppServerError as exc:
                                external_interrupt_err = str(exc)
                        else:
                            external_interrupt_ok = True

                    while not turn_done_event.is_set():
                        if eof_event.is_set():
                            if turn_done_event.is_set():
                                break
                            turn_status = "failed"
                            turn_confirmed_terminal = not is_unix
                            error_message = (
                                normalizer.last_error
                                or (
                                    f"App-server transport error: {eof_error}"
                                    if eof_error is not None
                                    else "App-server process exited unexpectedly before turn completed"
                                )
                            )
                            break

                        if external_interrupt_sent or (
                            is_externally_stopped is not None and is_externally_stopped()
                        ):
                            if not external_interrupt_sent:
                                lifecycle.begin_interrupting()
                                client.set_approval_scope(None, None)
                                external_interrupt_sent = True
                                external_interrupt_deadline = time.monotonic() + 1.5
                                with state_lock:
                                    already_sent = interrupt_sent
                                if not already_sent:
                                    try:
                                        client.turn_interrupt(tid, turn_id, timeout=1.5)
                                        external_interrupt_ok = True
                                        with state_lock:
                                            interrupt_sent = True
                                    except AppServerError as exc:
                                        external_interrupt_err = str(exc)
                                else:
                                    external_interrupt_ok = True
                            elif (
                                external_interrupt_deadline is not None
                                and time.monotonic() >= external_interrupt_deadline
                            ):
                                if is_unix:
                                    turn_confirmed_terminal = False
                                    turn_status = "failed"
                                    error_message = (
                                        external_interrupt_err
                                        or "Remote unix:// turn did not reach terminal state after interrupt"
                                    )
                                else:
                                    turn_status = "stopped"
                                    turn_confirmed_terminal = False
                                break

                        if turn_deadline is not None and time.monotonic() >= turn_deadline:
                            lifecycle.begin_interrupting()
                            client.set_approval_scope(None, None)
                            try:
                                client.turn_interrupt(tid, turn_id, timeout=1.5)
                            except AppServerError:
                                pass
                            turn_status = "failed"
                            turn_confirmed_terminal = False
                            error_message = (
                                f"App-server turn timed out after {config.turn_timeout}s"
                            )
                            break

                        turn_done_event.wait(timeout=poll_s)

                    with state_lock:
                        cb_err = fatal_error
                        comp_info = turn_completed_info

                    if cb_err is not None:
                        # Best-effort stop active turn if callback exploded mid-turn
                        if _is_confirmed_terminal_completion(comp_info, active_thread_id, active_turn_id):
                            turn_confirmed_terminal = True
                        else:
                            lifecycle.begin_interrupting()
                            client.set_approval_scope(None, None)
                            try:
                                client.turn_interrupt(tid, turn_id, timeout=1.5)
                            except AppServerError:
                                pass
                            turn_confirmed_terminal = False
                            if isinstance(comp_info, dict) and comp_info.get("protocolError"):
                                protocol_error = True
                        turn_status = "failed"
                        error_message = f"Notification handler error: {cb_err}"
                        normalizer.set_phase("failed")
                        _emit_progress()
                    elif comp_info is not None:
                        if not _is_confirmed_terminal_completion(comp_info, active_thread_id, active_turn_id):
                            protocol_error = True
                            turn_confirmed_terminal = False
                            turn_status = "failed"
                            raw_status = comp_info.get("status")
                            error_message = (
                                comp_info.get("errorMessage")
                                or f"Protocol error: invalid turn/completed ({raw_status!r})"
                            )
                            normalizer.set_phase("failed")
                            _emit_progress()
                        else:
                            turn_confirmed_terminal = True
                            raw_status = comp_info.get("status")
                            if raw_status == "failed":
                                turn_status = "failed"
                                error_message = (
                                    comp_info.get("errorMessage")
                                    or normalizer.last_error
                                    or "App-server turn failed"
                                )
                                normalizer.set_phase("failed")
                                _emit_progress()
                            elif raw_status == "interrupted":
                                turn_status = "interrupted"
                                error_message = comp_info.get("errorMessage")
                                normalizer.set_phase("interrupted")
                                _emit_progress()
                            elif raw_status == "completed":
                                # Stay in phase="finalizing" until client.close() verifies clean exit!
                                if normalizer.snapshot_status()[1] != "finalizing":
                                    normalizer.set_phase("finalizing")
                                    _emit_progress()
                                turn_status = "completed"
                                pending_completion_write = True

    except _RegistrationError as exc:
        turn_status = "failed"
        error_message = str(exc)
        normalizer.set_phase("failed")
    except Exception as exc:
        turn_status = "failed"
        error_message = normalizer.last_error or (
            str(exc) if isinstance(exc, AppServerError) else f"Unexpected app-server error: {exc}"
        )
        if ((active_turn_id is not None or turn_submitted) and is_unix) or protocol_error:
            turn_confirmed_terminal = False
        normalizer.set_phase("failed")
    finally:
        # Stop admission and drain all RPC users before closing their transport.
        lifecycle.begin_closing()
        try:
            if client is not None:
                client.set_approval_scope(None, None)
            if control_server is not None:
                control_server.stop()
            items = None
            drained = False
            if client is not None:
                drained = client.drain_notifications()
                pending = any(r["rpcOutcome"] in ("acked", "rpc_timeout", "disconnected")
                              and r["observationOutcome"] != "delivered"
                              for r in normalizer.get_steer_receipts())
                if pending and active_thread_id and active_turn_id:
                    partial_turn = False
                    try:
                        read = client.thread_read(active_thread_id, include_turns=True,
                                                  timeout=min(2.0, config.rpc_timeout))
                        thread = read.get("thread")
                        if isinstance(thread, dict) and thread.get("id") == active_thread_id:
                            for turn in thread.get("turns") or []:
                                if (isinstance(turn, dict) and turn.get("id") == active_turn_id
                                        and isinstance(turn.get("items"), list)):
                                    if turn.get("status") in ("completed", "failed", "interrupted", "cancelled"):
                                        items = turn["items"]
                                    else:
                                        partial_turn = True
                                        normalizer.reconcile_steers_from_thread_items(turn["items"])
                                    break
                    except (AppServerError, OSError, ValueError, TypeError):
                        pass
                    drained = client.drain_notifications() and not partial_turn
            receipts = normalizer.finalize_steer_receipts(
                turn_completed_cleanly=turn_status == "completed" and turn_confirmed_terminal,
                thread_items=items, notifications_drained=drained,
            )
        except Exception as exc:
            receipts = normalizer.get_steer_receipts()
            pending_completion_write = False
            turn_status = "failed"
            error_message = str(exc)
        finally:
            normalizer.close()
        try:
            if client is not None:
                grace_s = config.close_grace_timeout if pending_completion_write else 2.0
                exit_code = client.close(grace_timeout=grace_s)
                timings["processExitedAt"] = now_iso()

            if pending_completion_write:
                if is_stdio and exit_code != 0:
                    raise AppServerError(
                        f"App-server process exited with non-zero code {exit_code} after turn completed"
                    )
                final_message = normalizer.get_final_assistant_message(
                    active_thread_id, active_turn_id
                )
                if final_message:
                    atomic_write_text(result_file, final_message + "\n")
                    result_written = True
                normalizer.set_phase("completed")
                _emit_progress()
        except Exception as exc:
            turn_status = "failed"
            error_message = f"{error_message}. {exc}" if error_message else str(exc)
            normalizer.set_phase("failed")
            _emit_progress()
        finally:
            try:
                last_tool, phase, token_usage = normalizer.snapshot_status()
                telemetry = compute_context_telemetry(
                    token_usage, baseline_token_usage=config.baseline_token_usage,
                    is_fresh_thread=op in ("start", "handoff_inject"), is_fork=op == "fork",
                )
                compaction_count = normalizer.compaction_count
            finally:
                lifecycle.mark_closed()

    return AppServerRoundResult(
        thread_id=active_thread_id,
        turn_id=active_turn_id,
        turn_status=turn_status,
        final_message=final_message,
        result_written=result_written,
        result_file=result_file,
        error_message=error_message,
        exit_code=exit_code,
        last_tool=last_tool,
        phase=phase,
        token_usage=token_usage,
        latest_diff=normalizer.latest_diff,
        latest_plan=normalizer.latest_plan,
        control_socket_path=control_sock_path,
        timings=timings,
        steer_count=steer_count,
        turn_confirmed_terminal=turn_confirmed_terminal,
        turn_submit_uncertain=turn_submit_uncertain,
        pre_submit_turn_ids=(
            list(pre_submit_turn_ids) if pre_submit_turn_ids is not None else None
        ),
        protocol_error=protocol_error,
        control_socket_stat=control_sock_stat,
        io_errors=list(normalizer.io_errors),
        steer_receipts=receipts,
        compaction_count=compaction_count,
        context_window_fill_pct=telemetry["contextWindowFillPct"],
        last_input_fill_pct=telemetry["lastInputFillPct"],
        round_token_usage=telemetry["roundTokenUsage"],
        inject_fallback_used=inject_fallback_used,
        inject_uncertain=inject_uncertain,
        handoff_delivery_state=(("uncertain" if turn_submitted else "failed")
                                if delivery_state == "pending" else delivery_state),
        forked_from_thread_id=forked_from,
        forked_last_turn_id=forked_turn,
    )
