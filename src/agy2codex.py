#!/usr/bin/env python3
"""agy2codex: AGY <-> Codex cross-agent delegation harness.

Zero-external-dependency Python 3.9+ CLI and detached supervisor for running
OpenAI Codex CLI non-interactively with persisted sessions, atomic Delegation
Manifest v1 files (compatible with AGYMonitor), repo-scoped single-writer locks,
dynamic model/effort/service-tier resolution, Chain-of-Command structured
handoffs, and safe human takeover.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple

SCHEMA_VERSION = 1
HARNESS_NAME = "agy2codex"
DEFAULT_CODEX_FALLBACK = (
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/"
    "CodexCLI.app/Contents/MacOS/codex"
)
DEFAULT_APP_DATA_DIR = "~/.gemini/antigravity-cli"
DEFAULT_CODEX_HOME = "~/.codex"
DEFAULT_DELEGATE_MODEL = "gpt-6.3-astra"
CONFIG_MODEL_SENTINELS = frozenset({"config", "inherit"})
CONFIG_EFFORT_SENTINELS = frozenset({"config", "inherit"})
DEFAULT_DELEGATE_SERVICE_TIER = "default"
CONFIG_SERVICE_TIER_SENTINELS = frozenset({"config", "inherit"})
SERVICE_TIER_ALIASES = {
    "fast": "priority",
    "priority": "priority",
    "flex": "flex",
    "standard": "default",
    "default": "default",
    "off": "default",
    "none": "default",
}
SUPPORT_DIR = Path(__file__).resolve().parent
if str(SUPPORT_DIR) not in sys.path:
    sys.path.insert(0, str(SUPPORT_DIR))
import app_server_backend  # noqa: E402
import agy2codex_context as context
import agy2codex_workspace as workspace
from agy2codex_common import (
    SCRUBBED_CHILD_ENV_VARS, ResultVerification, ReaderHolder, WriterHolder, TakeoverHolder, RoundCommitRecord,
    RESULT_SCHEMA_V2, StopEvidence, _unwrap_shell_command, atomic_write_json,
    atomic_write_text, build_child_codex_env, build_protocol_contract,
    build_wire_output_schema, compute_bytes_sha256, now_iso, now_utc, parse_iso,
    parse_checkout_state_record, read_json_typed, round_record_path,
    validate_result_payload, verify_committed_result_bytes, legacy_results, round_binding,
    verify_current_result, verify_legacy_result, job_identity_matches,
    has_pending_stop as _has_pending_stop, manifest_protected as _protected,
)
from agy2codex_receipts import ReceiptError, ReceiptStore, compute_request_payload_hash

RESULT_SCHEMA_SOURCE = SUPPORT_DIR / "result.schema.json"
SUPPORTED_BACKENDS = ("exec", "app-server")
SUPPORTED_MODES = ("yolo", "workspace", "readonly")
DEFAULT_BACKEND = "app-server"
LEGACY_MANIFEST_BACKEND = "exec"

TERMINAL_STATES = frozenset(
    {"done", "need_parent_input", "blocked", "failed", "human_takeover", "cancelled"}
)
ACTIVE_STATES = frozenset({"starting", "running"})
PROTECTED_EXTERNAL_STATES = frozenset({"human_takeover", "cancelled"})
VALID_RESULT_STATUSES = frozenset({"done", "need_parent_input", "blocked", "failed"})
KNOWN_ALIAS_FAMILIES = ("sol", "astra", "terra", "luna")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
GIT_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
WORKDIR_DISCOVERY_MIN_INTERVAL = 0.5
WORKDIR_DISCOVERY_MAX_ATTEMPTS = 12
DEFAULT_REPEATED_FILE_EDITS_THRESHOLD = 3
DEFAULT_REPEATED_FILE_EDITS_WINDOW = 6
MAX_RECORDED_CHANGED_FILES = 200
MAX_REPEATED_FILE_EDITS_ITEMS = 20
MAX_MANIFEST_DIFF_STAT_BYTES = 16 * 1024
MANIFEST_DIFF_STAT_TRUNCATED_SUFFIX = "\n... [truncated]"

EXIT_CODE_BY_STATE = {
    "done": 0,
    "need_parent_input": 0,
    "human_takeover": 0,
    "failed": 1,
    "blocked": 2,
    "cancelled": 3,
}

PROTOCOL_FOOTER_START = build_protocol_contract("exec_footer", "start")
PROTOCOL_FOOTER_RESUME = build_protocol_contract("exec_footer", "resume")
PROTOCOL_DEVELOPER_INSTRUCTIONS = build_protocol_contract("app_server_developer", "start")


def _prompt_with_contract(text: str, backend: str, kind: str) -> str:
    surface = "exec_footer" if backend == "exec" else "app_server_footer"
    return f"{text}\n\n{build_protocol_contract(surface, kind)}\n"


def read_json_file(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def read_text_file_safe(
    path: Path,
    *,
    label: str = "File",
    not_found_code: str = "file_not_found",
    frozen: Optional[bytes] = None,
) -> Tuple[Optional[str], Optional[Tuple[str, str]]]:
    """Read a UTF-8 text file safely, returning (text, None) or (None, (code, message))."""
    try:
        if frozen is not None:
            return frozen.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n"), None
        if not path.is_file():
            return None, (not_found_code, f"{label} does not exist: {path}")
        return path.read_text(encoding="utf-8"), None
    except UnicodeError as exc:
        return None, (
            "invalid_utf8",
            f"{label} is not valid UTF-8 ({path}): {exc}",
        )
    except OSError as exc:
        return None, (
            "file_read_error",
            f"Could not read {label.lower()} ({path}): {exc}",
        )


def _validate_finite_float(
    flag_name: str,
    raw_value: Any,
    *,
    min_value: float = 0.0,
    allow_zero: bool = True,
) -> float:
    try:
        val = float(raw_value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{flag_name} must be a finite number.") from exc
    if not math.isfinite(val):
        raise ValueError(f"{flag_name} must be a finite number (got {raw_value!r}).")
    if allow_zero:
        if val < min_value:
            raise ValueError(f"{flag_name} must be >= {min_value:g}.")
    else:
        if val <= min_value:
            raise ValueError(f"{flag_name} must be > {min_value:g}.")
    return val


def is_pid_alive(pid: Optional[int]) -> bool:
    if pid is None or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists, owned by another user
        return True
    except OSError as exc:
        return exc.errno == errno.EPERM


PID_START_TIME_PREFIX = "utc-v1:"


_get_pid_start_time = workspace.pid_start_time


PID_IDENTITY_SAME = "same"
PID_IDENTITY_GONE_OR_REUSED = "gone_or_reused"
PID_IDENTITY_UNKNOWN = "unknown"


def _inspect_process_identity(
    pid: Optional[int], expected_start_time: Optional[str] = None
) -> str:
    """Three-state process identity check: 'same' | 'gone_or_reused' | 'unknown'.

    - 'gone_or_reused': PID is not alive, or versioned UTC start time differs from expected_start_time.
    - 'same': PID is alive AND current versioned UTC start time matches expected_start_time.
    - 'unknown': PID is alive, but expected_start_time is missing/empty/legacy-unversioned OR ps failed/timed out.
      Callers MUST NOT signal an 'unknown' PID and MUST NOT treat it as stopped.
    """
    if pid is None or not isinstance(pid, int) or pid <= 0 or not is_pid_alive(pid):
        return PID_IDENTITY_GONE_OR_REUSED
    if not isinstance(expected_start_time, str):
        return PID_IDENTITY_UNKNOWN
    exp = expected_start_time.strip()
    if not exp or not exp.startswith(PID_START_TIME_PREFIX) or len(exp) <= len(PID_START_TIME_PREFIX):
        return PID_IDENTITY_UNKNOWN
    current = _get_pid_start_time(pid)
    if current is None:
        # Re-check liveness in case the process exited between os.kill(0) and ps.
        if not is_pid_alive(pid):
            return PID_IDENTITY_GONE_OR_REUSED
        return PID_IDENTITY_UNKNOWN
    cur = current.strip()
    if not cur.startswith(PID_START_TIME_PREFIX) or len(cur) <= len(PID_START_TIME_PREFIX):
        return PID_IDENTITY_UNKNOWN
    if cur == exp:
        return PID_IDENTITY_SAME
    return PID_IDENTITY_GONE_OR_REUSED


def _is_pid_alive_or_unknown(
    pid: Optional[int], expected_start_time: Optional[str] = None
) -> bool:
    """Return True unless the process is confirmed gone or its PID was reused."""
    return _inspect_process_identity(pid, expected_start_time) != PID_IDENTITY_GONE_OR_REUSED


def _is_unix_app_server(
    backend: Optional[str], app_server_url: Optional[str]
) -> bool:
    return (
        str(backend or LEGACY_MANIFEST_BACKEND) == "app-server"
        and isinstance(app_server_url, str)
        and app_server_url.strip().startswith("unix://")
    )


def terminate_pid_gracefully(
    pid: Optional[int],
    first_sig: int = signal.SIGINT,
    wait_seconds: float = 2.0,
    fallback_sig: Optional[int] = signal.SIGTERM,
    fallback_wait: float = 1.0,
    force_sig: Optional[int] = signal.SIGKILL,
    force_wait: float = 0.5,
    expected_start_time: Optional[str] = None,
    delivered_signals: Optional[Set[int]] = None,
    started_at: Optional[str] = None,
    private_group: bool = True,
) -> bool:
    """Escalate only against a verified PID or its private process group."""
    if pid is None or pid == os.getpid():
        return pid is None

    def target() -> Optional[int]:
        # Negative targets are private groups, zero means gone, None unknown.
        if private_group:
            group = workspace.group_identity(pid, expected_start_time, started_at)
            if group == "alive":
                return -pid
            if group == "unknown":
                return None
        identity = _inspect_process_identity(pid, expected_start_time)
        if identity == PID_IDENTITY_GONE_OR_REUSED:
            return 0
        return pid if identity == PID_IDENTITY_SAME else None

    for sig, wait_s in ((first_sig, wait_seconds), (fallback_sig, fallback_wait), (force_sig, force_wait)):
        if sig is None:
            continue
        current = target()
        if not current:
            return current == 0
        try:
            if current < 0:
                os.killpg(-current, sig)
            else:
                os.kill(current, sig)
            if delivered_signals is not None:
                delivered_signals.add(sig)
        except OSError:
            return target() == 0

        deadline = time.monotonic() + max(0.0, wait_s)
        while time.monotonic() < deadline:
            if target() == 0:
                return True
            time.sleep(0.05)
    return target() == 0


def _reap_unregistered_child_proc(
    proc: Any,
    *,
    expected_start_time: Optional[str] = None,
) -> bool:
    """Terminate and wait/reap a freshly spawned child Popen before releasing its manifest lock.

    Returns True only when the child process is confirmed exited/reaped.
    """
    if proc is None:
        return True
    poll_fn = getattr(proc, "poll", None)
    wait_fn = getattr(proc, "wait", None)
    c_pid = getattr(proc, "pid", None)
    stopped = False
    if isinstance(c_pid, int) and c_pid > 0:
        try:
            stopped = terminate_pid_gracefully(
                c_pid,
                first_sig=signal.SIGTERM,
                wait_seconds=1.0,
                fallback_sig=signal.SIGKILL,
                fallback_wait=0.5,
                expected_start_time=expected_start_time,
            )
        except Exception:
            stopped = False

    if callable(wait_fn):
        try:
            wait_fn(timeout=0.5)
        except Exception:
            pass

    if callable(poll_fn):
        try:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                if poll_fn() is not None:
                    break
                try:
                    workspace.signal_owned_child(proc, sig, expected_start_time)
                    if callable(wait_fn):
                        wait_fn(timeout=1.0)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            dead = poll_fn() is not None
        except Exception:
            dead = False
    else:
        dead = bool(stopped)

    for stream_attr in ("stdin", "stdout", "stderr"):
        stream_obj = getattr(proc, stream_attr, None)
        if stream_obj is not None:
            try:
                stream_obj.close()
            except Exception:
                pass
    return dead and workspace.group_identity(c_pid, expected_start_time) == "dead"


@contextmanager
def file_flock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


# ---------------------------------------------------------------------------
# Path & binary resolution
# ---------------------------------------------------------------------------


def get_codex_home(override: Optional[str] = None) -> Path:
    raw = override or os.environ.get("CODEX_HOME") or DEFAULT_CODEX_HOME
    return Path(os.path.expanduser(raw)).resolve()


def get_app_data_dir(override: Optional[str] = None) -> Path:
    raw = override or os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or DEFAULT_APP_DATA_DIR
    return Path(os.path.expanduser(raw)).resolve()


def _get_env_with_fallback(primary: str, fallback: str) -> Optional[str]:
    """Return the first non-empty stripped value from primary or legacy fallback env var."""
    for name in (primary, fallback):
        val = os.environ.get(name)
        if val is not None and val.strip():
            return val.strip()
    return None


def resolve_backend(requested_backend: Optional[str] = None, *, strict: bool = True) -> str:
    """Resolve and validate execution backend ('exec' | 'app-server')."""
    if requested_backend is not None and requested_backend.strip():
        raw = requested_backend.strip().lower()
    else:
        env_val = _get_env_with_fallback("AGY2CODEX_BACKEND", "DELEGATE_CODEX_BACKEND")
        raw = env_val.lower() if env_val is not None else DEFAULT_BACKEND
    if raw in SUPPORTED_BACKENDS:
        return raw
    if strict:
        raise ValueError(
            f"Unsupported backend '{raw}'. Valid values: {', '.join(SUPPORTED_BACKENDS)}."
        )
    return DEFAULT_BACKEND


def validate_app_server_url(raw_url: Optional[str]) -> Optional[str]:
    """Validate optional --app-server-url ('stdio://' or 'unix:///path/to/socket')."""
    if raw_url is not None and not isinstance(raw_url, str):
        raise ValueError("Invalid appServerUrl")
    if raw_url is None or not raw_url.strip():
        return None
    cleaned = raw_url.strip()
    if cleaned == "stdio://":
        return "stdio://"
    if cleaned.startswith("unix://"):
        return app_server_backend.validate_unix_app_server_url(cleaned)
    raise ValueError(
        f"Unsupported --app-server-url '{cleaned}'. Expected 'stdio://' or 'unix:///path/to/socket'."
    )


def normalize_disabled_plugins(
    raw_plugins: Optional[Sequence[str]], *, strict: bool = False
) -> List[str]:
    """Return deduplicated, stripped plugin IDs in order.

    When `strict=True`, rejects blank/whitespace or non-string entries with ValueError.
    """
    if strict and raw_plugins is not None:
        validated = app_server_backend.validate_disabled_plugin_ids(raw_plugins)
        out: List[str] = []
        seen = set()
        for item in validated or ():
            if item not in seen:
                seen.add(item)
                out.append(item)
        return out
    out = []
    seen = set()
    for item in raw_plugins or ():
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def get_delegations_dir(app_data_dir: Optional[str] = None) -> Path:
    explicit = _get_env_with_fallback("AGY2CODEX_DIR", "DELEGATE_CODEX_DIR")
    if explicit and not app_data_dir:
        return Path(os.path.expanduser(explicit)).resolve()
    app_dir = get_app_data_dir(app_data_dir)
    gemini_dir = (Path(os.path.expanduser("~")) / ".gemini").resolve()
    # Canonicalize all standard ~/.gemini/antigravity* surfaces (Desktop, CLI, IDE)
    # into one shared delegations + locks store so takeover, status/list, locks,
    # and AGYMonitor work uniformly across Terminal, Desktop, and IDE.
    if app_dir.parent == gemini_dir and app_dir.name.startswith("antigravity"):
        return gemini_dir / "antigravity-cli" / "delegations"
    return app_dir / "delegations"


def validate_job_id(job_id: str) -> str:
    if (
        not isinstance(job_id, str)
        or not JOB_ID_RE.fullmatch(job_id)
        or ".." in job_id
        or "/" in job_id
        or "\\" in job_id
    ):
        raise ValueError(f"Invalid job ID: {job_id!r}")
    return job_id


def is_valid_git_commit(commit: Optional[str]) -> bool:
    return isinstance(commit, str) and bool(GIT_COMMIT_RE.fullmatch(commit))


def manifest_path_for(delegations_dir: Path, job_id: str) -> Path:
    safe_id = validate_job_id(job_id)
    return delegations_dir / f"{safe_id}.json"


def job_dir_for(delegations_dir: Path, job_id: str) -> Path:
    safe_id = validate_job_id(job_id)
    return delegations_dir / "jobs" / safe_id


def manifest_lock_path_for(delegations_dir: Path, job_id: str) -> Path:
    safe_id = validate_job_id(job_id)
    return delegations_dir / "locks" / f"job-{safe_id}.flock"


def repo_lock_paths(delegations_dir: Path, repo_root: str) -> Tuple[Path, Path]:
    managed = workspace.managed_worktree_root_for_path(delegations_dir, repo_root)
    return workspace.checkout_lock_paths(delegations_dir, managed[1] if managed else repo_root)


def resolve_codex_bin() -> Optional[str]:
    env_bin = os.environ.get("CODEX_BIN", "").strip()
    if env_bin:
        expanded = os.path.expanduser(env_bin)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
        found = shutil.which(expanded)
        if found:
            return found

    which_bin = shutil.which("codex")
    if which_bin:
        return which_bin

    if os.path.isfile(DEFAULT_CODEX_FALLBACK) and os.access(
        DEFAULT_CODEX_FALLBACK, os.X_OK
    ):
        return DEFAULT_CODEX_FALLBACK

    return None


def resolve_parent_lineage(
    cli_parent: Optional[str], cli_root_parent: Optional[str]
) -> Tuple[Optional[str], Optional[str]]:
    env_parent = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip() or None
    env_root = os.environ.get("ANTIGRAVITY_ROOT_CONVERSATION_ID", "").strip() or None

    parent_id = (cli_parent.strip() if cli_parent else None) or env_parent
    if cli_root_parent and cli_root_parent.strip():
        root_id = cli_root_parent.strip()
    elif cli_parent and cli_parent.strip():
        root_id = cli_parent.strip()
    else:
        root_id = env_root or parent_id

    return parent_id, root_id


# ---------------------------------------------------------------------------
# Lightweight stdlib-only TOML parser & dynamic model/effort resolver
# ---------------------------------------------------------------------------


def _strip_toml_comment(line: str) -> str:
    in_double = False
    in_single = False
    escaped = False
    out: List[str] = []
    for ch in line:
        if escaped:
            out.append(ch)
            escaped = False
            continue
        if in_double:
            out.append(ch)
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            out.append(ch)
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
            out.append(ch)
        elif ch == "'":
            in_single = True
            out.append(ch)
        elif ch == "#":
            break
        else:
            out.append(ch)
    return "".join(out)


def _parse_toml_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        inner = val[1:-1]
        # Handle standard TOML basic escapes safely
        try:
            return json.loads(val)
        except ValueError:
            return inner.replace('\\"', '"').replace("\\\\", "\\")
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1]
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"[+-]?\d+", val):
        try:
            return int(val)
        except ValueError:
            pass
    if re.fullmatch(r"[+-]?\d+\.\d+", val):
        try:
            return float(val)
        except ValueError:
            pass
    return val


def parse_toml_top_level(path: Path) -> Dict[str, Any]:
    """Parse top-level scalar key = value entries from a TOML file (Python 3.9 safe)."""
    result: Dict[str, Any] = {}
    if not path.is_file():
        return result
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return result

    in_multiline_bracket = 0
    for raw_line in text.splitlines():
        cleaned = _strip_toml_comment(raw_line).strip()
        if not cleaned:
            continue
        if in_multiline_bracket > 0:
            in_multiline_bracket += cleaned.count("[") - cleaned.count("]")
            if in_multiline_bracket < 0:
                in_multiline_bracket = 0
            continue
        if cleaned.startswith("["):
            # Entered a [table] or [[array_table]] section; stop reading top-level keys
            break
        if "=" not in cleaned:
            continue
        key_part, val_part = cleaned.split("=", 1)
        key = key_part.strip().strip('"').strip("'")
        val_str = val_part.strip()
        if val_str.startswith("["):
            balance = val_str.count("[") - val_str.count("]")
            if balance > 0:
                in_multiline_bracket = balance
            continue
        if key:
            result[key] = _parse_toml_scalar(val_str)
    return result


def _slug_version_tuple(slug: str) -> Tuple[int, ...]:
    match = re.search(r"(\d+(?:\.\d+)*)", slug)
    if not match:
        return (0,)
    parts = [int(p) for p in match.group(1).split(".")]
    # Pad to 3 components so (6, 2, 0) > (6, 1, 0) > (6, 0, 0) > (5, 6, 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def _extract_supported_efforts(model_entry: Dict[str, Any]) -> List[str]:
    levels = model_entry.get("supported_reasoning_levels")
    if not isinstance(levels, list):
        return []
    efforts: List[str] = []
    for item in levels:
        if isinstance(item, dict) and isinstance(item.get("effort"), str):
            efforts.append(item["effort"])
        elif isinstance(item, str):
            efforts.append(item)
    return efforts


def _extract_supported_service_tiers(model_entry: Dict[str, Any]) -> List[str]:
    tiers = model_entry.get("service_tiers")
    if not isinstance(tiers, list):
        return []
    out: List[str] = []
    for item in tiers:
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip():
            out.append(item["id"].strip())
        elif isinstance(item, str) and item.strip():
            out.append(item.strip())
    return out


def _get_delegate_default_model_setting() -> Tuple[Optional[str], bool]:
    """Return (raw_model_spec_or_None_for_config_inherit, from_env)."""
    cleaned = _get_env_with_fallback(
        "AGY2CODEX_DEFAULT_MODEL", "DELEGATE_CODEX_DEFAULT_MODEL"
    )
    if cleaned is not None:
        if cleaned.lower() in CONFIG_MODEL_SENTINELS:
            return None, True
        return cleaned, True
    return DEFAULT_DELEGATE_MODEL, False


def _get_delegate_default_effort_setting() -> Tuple[Optional[str], bool]:
    """Return (raw_effort_spec_or_None_for_config_inherit, from_env)."""
    cleaned = _get_env_with_fallback(
        "AGY2CODEX_DEFAULT_EFFORT", "DELEGATE_CODEX_DEFAULT_EFFORT"
    )
    if cleaned is not None:
        low = cleaned.lower()
        if low in CONFIG_EFFORT_SENTINELS:
            return None, True
        return low, True
    return None, False


def _clamp_effort_for_model(
    raw_effort: str,
    supported_efforts: Sequence[str],
    model_meta: Optional[Dict[str, Any]],
) -> str:
    if raw_effort in ("persistent", "ultra", "max", "xhigh"):
        return supported_efforts[-1]
    default_lvl = model_meta.get("defaultReasoningLevel") if model_meta else None
    if isinstance(default_lvl, str) and default_lvl in supported_efforts:
        return default_lvl
    return supported_efforts[0]


def _get_delegate_default_service_tier_setting() -> Tuple[Optional[str], bool]:
    """Return (raw_service_tier_spec_or_None_for_config_inherit, from_env)."""
    cleaned = _get_env_with_fallback(
        "AGY2CODEX_DEFAULT_SERVICE_TIER", "DELEGATE_CODEX_DEFAULT_SERVICE_TIER"
    )
    if cleaned is not None:
        if cleaned.lower() in CONFIG_SERVICE_TIER_SENTINELS:
            return None, True
        return cleaned, True
    return DEFAULT_DELEGATE_SERVICE_TIER, False


def _resolve_service_tier_token(
    raw_tier: str,
    extra_known_tiers: Sequence[str] = (),
    *,
    strict: bool,
) -> str:
    cleaned = raw_tier.strip()
    low = cleaned.lower()
    if low in SERVICE_TIER_ALIASES:
        return SERVICE_TIER_ALIASES[low]
    extra_by_low = {t.lower(): t for t in extra_known_tiers if isinstance(t, str) and t.strip()}
    if low in extra_by_low:
        return extra_by_low[low]
    if strict:
        valid = [
            "fast",
            "priority",
            "flex",
            "default",
            "standard",
            "off",
            "none",
            "config",
            "inherit",
        ]
        for t in sorted(extra_by_low.values()):
            if t.lower() not in SERVICE_TIER_ALIASES and t.lower() not in CONFIG_SERVICE_TIER_SENTINELS:
                valid.append(t)
        raise ValueError(
            f"Unknown Codex service tier '{raw_tier}'. "
            f"Valid values: {', '.join(valid)}."
        )
    return low or cleaned


def _resolve_model_token(
    raw_model: str,
    aliases: Dict[str, str],
    all_models: Dict[str, Dict[str, Any]],
    visible_models: List[Dict[str, Any]],
    cache_present: bool,
    *,
    strict: bool,
) -> str:
    low = raw_model.lower()
    if low in aliases:
        return aliases[low]
    if raw_model in all_models:
        return raw_model
    ci_match = next((s for s in all_models if s.lower() == low), None)
    if ci_match:
        return ci_match
    allow_unknown = (
        _get_env_with_fallback(
            "AGY2CODEX_ALLOW_UNKNOWN_MODEL", "DELEGATE_CODEX_ALLOW_UNKNOWN_MODEL"
        )
        == "1"
    )
    if strict and cache_present and not allow_unknown:
        valid_aliases = ", ".join(f"{k}->{v}" for k, v in aliases.items())
        valid_slugs = ", ".join(m["slug"] for m in visible_models)
        raise ValueError(
            f"Unknown Codex model '{raw_model}'. "
            f"Valid aliases: [{valid_aliases}]. Visible slugs: [{valid_slugs}]."
        )
    return raw_model


def load_models_info(codex_home: Optional[Path] = None) -> Dict[str, Any]:
    home = codex_home or get_codex_home()
    config = parse_toml_top_level(home / "config.toml")
    codex_config_model = config.get("model") if isinstance(config.get("model"), str) else None
    codex_config_effort = (
        config.get("model_reasoning_effort")
        if isinstance(config.get("model_reasoning_effort"), str)
        else None
    )
    codex_config_service_tier = (
        config.get("service_tier") if isinstance(config.get("service_tier"), str) else None
    )

    cache_path = home / "models_cache.json"
    cache_data = read_json_file(cache_path)
    raw_models = (
        cache_data.get("models", [])
        if isinstance(cache_data, dict) and isinstance(cache_data.get("models"), list)
        else []
    )

    all_models: Dict[str, Dict[str, Any]] = {}
    visible_models: List[Dict[str, Any]] = []
    cache_service_tiers_set = set()

    for m in raw_models:
        if not isinstance(m, dict) or not isinstance(m.get("slug"), str):
            continue
        slug = m["slug"]
        priority = m.get("priority")
        priority_int = priority if isinstance(priority, int) else 9999
        supported_tiers = _extract_supported_service_tiers(m)
        cache_service_tiers_set.update(supported_tiers)
        entry = {
            "slug": slug,
            "displayName": m.get("display_name") or slug,
            "visibility": m.get("visibility") or "list",
            "priority": priority_int,
            "defaultReasoningLevel": m.get("default_reasoning_level"),
            "supportedReasoningLevels": _extract_supported_efforts(m),
            "contextWindow": m.get("context_window") or m.get("contextWindow"),
        }
        all_models[slug] = entry
        if entry["visibility"] == "list":
            visible_models.append(entry)

    visible_models.sort(
        key=lambda item: (item["priority"], tuple(-x for x in _slug_version_tuple(item["slug"])), item["slug"])
    )

    # Build dynamic short aliases: newest matching visible slug for each family
    family_candidates: Dict[str, List[Dict[str, Any]]] = {}
    for m in visible_models:
        slug_low = m["slug"].lower()
        tokens = slug_low.split("-")
        if len(tokens) >= 2:
            tail = tokens[-1]
            if tail.isalpha():
                family_candidates.setdefault(tail, []).append(m)

    aliases: Dict[str, str] = {}
    ordered_families = list(KNOWN_ALIAS_FAMILIES) + sorted(
        k for k in family_candidates.keys() if k not in KNOWN_ALIAS_FAMILIES
    )
    for fam in ordered_families:
        cands = family_candidates.get(fam, [])
        if not cands:
            continue
        best = sorted(
            cands,
            key=lambda item: (_slug_version_tuple(item["slug"]), -item["priority"]),
            reverse=True,
        )[0]
        aliases[fam] = best["slug"]

    default_spec, default_from_env = _get_delegate_default_model_setting()
    if default_spec is None:
        default_model = codex_config_model
    else:
        default_model = _resolve_model_token(
            default_spec,
            aliases=aliases,
            all_models=all_models,
            visible_models=visible_models,
            cache_present=cache_data is not None,
            strict=False,
        )

    default_effort_spec, default_effort_from_env = _get_delegate_default_effort_setting()
    if default_effort_spec is not None:
        default_effort: Optional[str] = default_effort_spec
        default_effort_source = "env"
        default_effort_override: Optional[str] = default_effort_spec
    else:
        default_effort = codex_config_effort
        default_effort_source = "config" if codex_config_effort is not None else "unset"
        default_effort_override = None

    default_tier_spec, default_tier_from_env = _get_delegate_default_service_tier_setting()
    known_service_tiers = sorted(cache_service_tiers_set)
    if default_tier_spec is None:
        default_service_tier = codex_config_service_tier
    else:
        default_service_tier = _resolve_service_tier_token(
            default_tier_spec,
            extra_known_tiers=known_service_tiers,
            strict=False,
        )

    return {
        "codexHome": str(home),
        "codexBin": resolve_codex_bin(),
        "defaultBackend": resolve_backend(None, strict=False),
        "supportedBackends": list(SUPPORTED_BACKENDS),
        "defaultModel": default_model,
        "codexConfigModel": codex_config_model,
        "defaultEffort": default_effort,
        "codexConfigEffort": codex_config_effort,
        "defaultEffortSpec": default_effort_spec,
        "defaultEffortFromEnv": default_effort_from_env,
        "defaultEffortSource": default_effort_source,
        "defaultEffortOverride": default_effort_override,
        "defaultServiceTier": default_service_tier,
        "codexConfigServiceTier": codex_config_service_tier,
        "defaultModelSpec": default_spec,
        "defaultModelFromEnv": default_from_env,
        "defaultServiceTierSpec": default_tier_spec,
        "defaultServiceTierFromEnv": default_tier_from_env,
        "knownServiceTiers": known_service_tiers,
        "aliases": aliases,
        "visibleModels": visible_models,
        "allModels": all_models,
        "cachePresent": cache_data is not None,
    }


def resolve_model_and_effort(
    requested_model: Optional[str],
    requested_effort: Optional[str],
    codex_home: Optional[Path] = None,
    clamp_effort_if_unsupported: bool = False,
    strict_model: bool = True,
) -> Dict[str, Any]:
    """Resolve model & effort using agy2codex defaults, env overrides, and config.toml inheritance.

    Default model is DEFAULT_DELEGATE_MODEL ("gpt-6.3-astra"), overridable via
    AGY2CODEX_DEFAULT_MODEL (fallback: DELEGATE_CODEX_DEFAULT_MODEL; set to
    "config" or "inherit" to inherit ~/.codex/config.toml).
    Passing requested_model="config" or "inherit" also inherits ~/.codex/config.toml's model.

    Reasoning effort resolution order:
      explicit --effort > AGY2CODEX_DEFAULT_EFFORT (fallback: DELEGATE_CODEX_DEFAULT_EFFORT,
      unless set to "config"/"inherit") > ~/.codex/config.toml model_reasoning_effort.
    Explicit invalid effort raises ValueError; inherited (env or config.toml) or carried-over
    unsupported effort clamps gracefully to a supported level.

    Returns dict with:
      - effectiveModel: str | None (for Manifest)
      - effectiveEffort: str | None (for Manifest)
      - cliModel: str | None (pass -m only when non-None)
      - cliEffort: str | None (pass -c model_reasoning_effort=... only when non-None)
      - inheritedModel: bool
      - inheritedEffort: bool
      - adjustedEffortReason: str | None
    """
    info = load_models_info(codex_home=codex_home)
    codex_config_model: Optional[str] = info["codexConfigModel"]
    default_spec: Optional[str] = info["defaultModelSpec"]
    default_from_env: bool = bool(info["defaultModelFromEnv"])
    codex_config_effort: Optional[str] = info["codexConfigEffort"]
    default_effort_spec: Optional[str] = info["defaultEffortSpec"]
    aliases: Dict[str, str] = info["aliases"]
    all_models: Dict[str, Dict[str, Any]] = info["allModels"]
    visible_models: List[Dict[str, Any]] = info["visibleModels"]
    cache_present: bool = info["cachePresent"]

    req_model = requested_model.strip() if requested_model and requested_model.strip() else None
    req_effort = requested_effort.strip().lower() if requested_effort and requested_effort.strip() else None

    cli_model: Optional[str] = None
    cli_effort: Optional[str] = None
    adjusted_reason: Optional[str] = None

    if req_model is not None:
        if req_model.lower() in CONFIG_MODEL_SENTINELS:
            effective_model = codex_config_model
            cli_model = None
            inherited_model = True
        else:
            effective_model = _resolve_model_token(
                req_model,
                aliases=aliases,
                all_models=all_models,
                visible_models=visible_models,
                cache_present=cache_present,
                strict=strict_model,
            )
            cli_model = effective_model
            inherited_model = False
    elif default_spec is None:
        effective_model = codex_config_model
        cli_model = None
        inherited_model = True
    else:
        effective_model = _resolve_model_token(
            default_spec,
            aliases=aliases,
            all_models=all_models,
            visible_models=visible_models,
            cache_present=cache_present,
            strict=(strict_model and default_from_env),
        )
        cli_model = effective_model
        inherited_model = False

    model_meta = all_models.get(effective_model) if effective_model else None
    supported_efforts: List[str] = (
        model_meta["supportedReasoningLevels"] if model_meta else []
    )

    if req_effort is not None:
        if req_effort in CONFIG_EFFORT_SENTINELS:
            effective_effort = codex_config_effort
            cli_effort = None
            inherited_effort = True
            if (
                (not inherited_model or clamp_effort_if_unsupported)
                and effective_effort
                and supported_efforts
                and effective_effort not in supported_efforts
            ):
                fallback_effort = _clamp_effort_for_model(
                    effective_effort, supported_efforts, model_meta
                )
                adjusted_reason = (
                    f"config default effort '{effective_effort}' unsupported by "
                    f"'{effective_model}'; adjusted to '{fallback_effort}'"
                )
                effective_effort = fallback_effort
                cli_effort = fallback_effort
                inherited_effort = False
        elif supported_efforts and req_effort not in supported_efforts:
            if clamp_effort_if_unsupported:
                fallback_effort = _clamp_effort_for_model(
                    req_effort, supported_efforts, model_meta
                )
                adjusted_reason = (
                    f"carried-over effort '{req_effort}' unsupported by "
                    f"'{effective_model}'; clamped to '{fallback_effort}'"
                )
                effective_effort = fallback_effort
                cli_effort = fallback_effort
                inherited_effort = False
            else:
                raise ValueError(
                    f"Unsupported reasoning effort '{req_effort}' for model '{effective_model}'. "
                    f"Supported levels: {', '.join(supported_efforts)}."
                )
        else:
            effective_effort = req_effort
            cli_effort = req_effort
            inherited_effort = False
    elif default_effort_spec is not None:
        if supported_efforts and default_effort_spec not in supported_efforts:
            fallback_effort = _clamp_effort_for_model(
                default_effort_spec, supported_efforts, model_meta
            )
            adjusted_reason = (
                f"env default effort '{default_effort_spec}' unsupported by "
                f"'{effective_model}'; clamped to '{fallback_effort}'"
            )
            effective_effort = fallback_effort
            cli_effort = fallback_effort
            inherited_effort = False
        else:
            effective_effort = default_effort_spec
            cli_effort = default_effort_spec
            inherited_effort = False
    else:
        effective_effort = codex_config_effort
        inherited_effort = True
        # If the resolved non-inherited model (default or explicit) doesn't support config.toml's
        # default effort (e.g. config has 'ultra' while gpt-6-luna only supports up to 'max'), clamp cleanly.
        if (
            (not inherited_model or clamp_effort_if_unsupported)
            and effective_effort
            and supported_efforts
            and effective_effort not in supported_efforts
        ):
            fallback_effort = _clamp_effort_for_model(
                effective_effort, supported_efforts, model_meta
            )
            adjusted_reason = (
                f"config default effort '{effective_effort}' unsupported by "
                f"'{effective_model}'; adjusted to '{fallback_effort}'"
            )
            effective_effort = fallback_effort
            cli_effort = fallback_effort
            inherited_effort = False

    return {
        "effectiveModel": effective_model,
        "effectiveEffort": effective_effort,
        "cliModel": cli_model,
        "cliEffort": cli_effort,
        "inheritedModel": inherited_model,
        "inheritedEffort": inherited_effort,
        "adjustedEffortReason": adjusted_reason,
    }


def resolve_service_tier(
    requested_service_tier: Optional[str] = None,
    *,
    fast: bool = False,
    no_fast: bool = False,
    codex_home: Optional[Path] = None,
    strict: bool = True,
) -> Dict[str, Any]:
    """Resolve Codex service_tier using agy2codex's Fast-off default.

    Default service tier is DEFAULT_DELEGATE_SERVICE_TIER ("default", i.e. Fast mode OFF),
    explicitly passed via `-c service_tier="default"` so `~/.codex/config.toml`'s
    `service_tier = "priority"` cannot accidentally turn Fast mode on.

    Pass `fast=True` (`--fast`) or `requested_service_tier="fast"|"priority"` to opt in
    to Fast mode (`-c service_tier="priority"`). Pass `no_fast=True` (`--no-fast`) or
    `standard|default|off|none` to force standard tier (`-c service_tier="default"`).
    Pass `config` or `inherit` (or set AGY2CODEX_DEFAULT_SERVICE_TIER=config|inherit;
    fallback: DELEGATE_CODEX_DEFAULT_SERVICE_TIER) to inherit `~/.codex/config.toml`
    without passing `-c service_tier=...`.
    """
    if fast and no_fast:
        raise ValueError("Cannot combine --fast and --no-fast.")

    req_tier = (
        requested_service_tier.strip()
        if requested_service_tier and requested_service_tier.strip()
        else None
    )
    if req_tier is not None and (fast or no_fast):
        raise ValueError("Cannot combine --service-tier with --fast or --no-fast.")

    if fast:
        req_tier = "priority"
    elif no_fast:
        req_tier = "default"

    info = load_models_info(codex_home=codex_home)
    codex_config_tier: Optional[str] = info["codexConfigServiceTier"]
    default_spec: Optional[str] = info["defaultServiceTierSpec"]
    default_from_env: bool = bool(info["defaultServiceTierFromEnv"])
    known_tiers: List[str] = info["knownServiceTiers"]

    if req_tier is not None:
        if req_tier.lower() in CONFIG_SERVICE_TIER_SENTINELS:
            effective_tier = codex_config_tier
            cli_tier: Optional[str] = None
            inherited_tier = True
        else:
            effective_tier = _resolve_service_tier_token(
                req_tier,
                extra_known_tiers=known_tiers,
                strict=strict,
            )
            cli_tier = effective_tier
            inherited_tier = False
    elif default_spec is None:
        effective_tier = codex_config_tier
        cli_tier = None
        inherited_tier = True
    else:
        effective_tier = _resolve_service_tier_token(
            default_spec,
            extra_known_tiers=known_tiers,
            strict=(strict and default_from_env),
        )
        cli_tier = effective_tier
        inherited_tier = False

    return {
        "effectiveServiceTier": effective_tier,
        "cliServiceTier": cli_tier,
        "inheritedServiceTier": inherited_tier,
    }


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------


def run_git(repo_dir: str, args: Sequence[str], timeout: float = 10.0) -> Tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", repo_dir, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def detect_git_info(work_dir: str) -> Tuple[bool, str, Optional[str]]:
    is_git, root_out = workspace.resolve_checkout_root(work_dir)
    if not is_git:
        return False, root_out, None
    rc_head, head_out = run_git(work_dir, ["rev-parse", "HEAD"])
    base_commit = head_out if rc_head == 0 and head_out else None
    return True, root_out, base_commit


def _checkout_branch(work_dir: str) -> Optional[str]:
    rc, branch = run_git(work_dir, ["symbolic-ref", "--quiet", "--short", "HEAD"])
    return branch if rc == 0 and branch else None


def detect_git_common_dir(work_dir: str, repo_root: Optional[str] = None) -> str:
    """Return canonical shared Git common dir across worktrees, or realpath(repo_root) for non-Git dirs."""
    if work_dir and os.path.isdir(work_dir):
        rc_common, common_out = run_git(work_dir, ["rev-parse", "--git-common-dir"])
        if rc_common == 0 and common_out:
            p = Path(common_out)
            if not p.is_absolute():
                p = Path(work_dir) / p
            return os.path.realpath(str(p))
    fallback = repo_root or work_dir
    return os.path.realpath(fallback) if fallback else ""


def resolve_repeated_file_edits_threshold() -> int:
    """Resolve repeated-file-edit telemetry threshold (<=0 disables; default: 3)."""
    raw = _get_env_with_fallback(
        "AGY2CODEX_REPEATED_FILE_EDITS_THRESHOLD",
        "DELEGATE_CODEX_REPEATED_FILE_EDITS_THRESHOLD",
    )
    if raw is None:
        return DEFAULT_REPEATED_FILE_EDITS_THRESHOLD
    try:
        val = int(raw.strip())
    except ValueError:
        return DEFAULT_REPEATED_FILE_EDITS_THRESHOLD
    if val <= 0:
        return 0
    return max(2, val)


def _normalize_changed_file_path(
    raw: Any,
    *,
    work_dir: Optional[str] = None,
    repo_root: Optional[str] = None,
) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    s = cleaned.replace("\\", "/")
    if os.path.isabs(cleaned):
        cand_real = os.path.realpath(cleaned).replace("\\", "/")
        roots: List[str] = []
        for base in (work_dir, repo_root):
            if isinstance(base, str) and base.strip():
                b_norm = base.strip().replace("\\", "/").rstrip("/")
                if b_norm and b_norm not in roots:
                    roots.append(b_norm)
                b_real = os.path.realpath(base).replace("\\", "/").rstrip("/")
                if b_real and b_real not in roots:
                    roots.append(b_real)
        for root in roots:
            prefix = root + "/"
            if s.startswith(prefix):
                s = s[len(prefix) :]
                break
            if cand_real.startswith(prefix):
                s = cand_real[len(prefix) :]
                break
    while s.startswith("./"):
        s = s[2:]
    s = re.sub(r"/+", "/", s).rstrip("/")
    return s or None


def normalize_changed_files(
    files: Optional[Sequence[Any]],
    *,
    work_dir: Optional[str] = None,
    repo_root: Optional[str] = None,
    limit: int = MAX_RECORDED_CHANGED_FILES,
) -> List[str]:
    if not files or isinstance(files, (str, bytes)):
        return []
    seen: Set[str] = set()
    for item in files:
        norm = _normalize_changed_file_path(
            item, work_dir=work_dir, repo_root=repo_root
        )
        if norm:
            seen.add(norm)
    ordered = sorted(seen)
    if limit > 0 and len(ordered) > limit:
        return ordered[:limit]
    return ordered


def _merge_changed_files(
    existing: Optional[Sequence[Any]],
    new_files: Optional[Sequence[Any]],
    *,
    work_dir: Optional[str] = None,
    repo_root: Optional[str] = None,
) -> List[str]:
    combined: List[Any] = []
    if isinstance(existing, list):
        combined.extend(existing)
    if isinstance(new_files, list):
        combined.extend(new_files)
    return normalize_changed_files(
        combined,
        work_dir=work_dir,
        repo_root=repo_root,
        limit=MAX_RECORDED_CHANGED_FILES,
    )


def _manifest_session_scope(manifest: Dict[str, Any]) -> Optional[str]:
    for key in ("rootConversationId", "parentConversationId"):
        val = manifest.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _manifest_repo_identity(
    manifest: Dict[str, Any], cache: Dict[Tuple[str, str], str]
) -> Optional[str]:
    recorded = manifest.get("repoCommonDir")
    if isinstance(recorded, str) and recorded.strip():
        return os.path.realpath(recorded.strip())
    work_dir = str(manifest.get("workDir") or "").strip()
    repo_root = str(manifest.get("repoRoot") or "").strip()
    if not work_dir and not repo_root:
        return None
    cache_key = (work_dir, repo_root)
    if cache_key in cache:
        return cache[cache_key] or None
    ident = ""
    if work_dir and os.path.isdir(work_dir):
        ident = detect_git_common_dir(work_dir, repo_root or work_dir)
    elif repo_root and os.path.isdir(repo_root):
        ident = detect_git_common_dir(repo_root, repo_root)
    elif repo_root:
        ident = os.path.realpath(repo_root)
    elif work_dir:
        ident = os.path.realpath(work_dir)
    cache[cache_key] = ident
    return ident or None


def _extract_manifest_changed_files(
    delegations_dir: Path, manifest: Dict[str, Any]
) -> List[str]:
    work_dir = str(manifest.get("workDir") or "")
    repo_root = str(manifest.get("repoRoot") or "")
    recorded = manifest.get("changedFiles")
    if isinstance(recorded, list):
        return normalize_changed_files(
            recorded, work_dir=work_dir, repo_root=repo_root
        )
    # Legacy manifest fallback: inspect committed result.json if present
    state = str(manifest.get("state") or "")
    if state not in VALID_RESULT_STATUSES:
        return []
    directory = job_dir_for(delegations_dir, manifest["jobId"])
    verify = verify_legacy_result if legacy_results(manifest) else verify_current_result
    verified = verify(directory, manifest)
    return normalize_changed_files((verified.payload or {}).get("files_changed", []),
                                   work_dir=work_dir, repo_root=repo_root)


def compute_repeated_file_edits(
    delegations_dir: Path,
    target_manifest: Dict[str, Any],
    *,
    threshold: Optional[int] = None,
    window_jobs: int = DEFAULT_REPEATED_FILE_EDITS_WINDOW,
) -> Optional[Dict[str, Any]]:
    """Compute neutral factual telemetry for files edited repeatedly across recent jobs
    in the same root session and repository (skipping 0-file / read-only jobs).
    """
    eff_threshold = (
        resolve_repeated_file_edits_threshold() if threshold is None else int(threshold)
    )
    if eff_threshold <= 0:
        return None
    if target_manifest.get("state") not in TERMINAL_STATES:
        return None
    target_job_id = target_manifest.get("jobId")
    if not isinstance(target_job_id, str) or not target_job_id.strip():
        return None
    session_id = _manifest_session_scope(target_manifest)
    if session_id is None:
        return None
    repo_cache: Dict[Tuple[str, str], str] = {}
    repo_identity = _manifest_repo_identity(target_manifest, repo_cache)
    if repo_identity is None:
        return None
    target_files = _extract_manifest_changed_files(delegations_dir, target_manifest)
    if not target_files:
        return None

    # Collect finished modifying jobs in the same (session_id, repo_identity)
    modifying_jobs: List[Tuple[Tuple[str, str, str], str, Set[str]]] = []
    seen_ids: Set[str] = set()

    def _sort_key(d: Dict[str, Any]) -> Tuple[str, str, str]:
        ended = str(d.get("endedAt") or "")
        started = str(d.get("startedAt") or "")
        return (ended or started, started, str(d.get("jobId") or ""))

    if delegations_dir.is_dir():
        for entry in sorted(delegations_dir.glob("*.json")):
            jid = entry.stem
            try:
                validate_job_id(jid)
            except ValueError:
                continue
            d = target_manifest if jid == target_job_id else read_json_file(entry)
            if not isinstance(d, dict) or d.get("jobId") != jid:
                continue
            if d.get("state") not in TERMINAL_STATES:
                continue
            if _manifest_session_scope(d) != session_id:
                continue
            if _manifest_repo_identity(d, repo_cache) != repo_identity:
                continue
            files = (
                target_files
                if jid == target_job_id
                else _extract_manifest_changed_files(delegations_dir, d)
            )
            if not files:
                continue
            modifying_jobs.append((_sort_key(d), jid, set(files)))
            seen_ids.add(jid)

    if target_job_id not in seen_ids:
        modifying_jobs.append((_sort_key(target_manifest), target_job_id, set(target_files)))

    modifying_jobs.sort(key=lambda item: item[0])
    target_idx = -1
    for idx, (_, jid, _) in enumerate(modifying_jobs):
        if jid == target_job_id:
            target_idx = idx
            break
    if target_idx < 0:
        return None

    prefix = modifying_jobs[: target_idx + 1]
    eff_window = max(eff_threshold, int(window_jobs))
    recent_slice = prefix[-eff_window:]

    repeated: List[Dict[str, Any]] = []
    for path in target_files:
        consec_ids: List[str] = []
        for _, jid, fset in reversed(prefix):
            if path in fset:
                consec_ids.append(jid)
            else:
                break
        consec_count = len(consec_ids)

        recent_ids = [jid for _, jid, fset in recent_slice if path in fset]
        recent_count = len(recent_ids)

        if consec_count >= eff_threshold or recent_count >= eff_threshold:
            if consec_count > len(recent_ids):
                matched_ids = list(reversed(consec_ids))
            else:
                matched_ids = recent_ids
            repeated.append(
                {
                    "path": path,
                    "recentJobs": recent_count,
                    "consecutiveJobs": consec_count,
                    "jobIds": matched_ids,
                }
            )

    if not repeated:
        return None

    repeated.sort(
        key=lambda item: (-item["consecutiveJobs"], -item["recentJobs"], item["path"])
    )
    if len(repeated) > MAX_REPEATED_FILE_EDITS_ITEMS:
        repeated = repeated[:MAX_REPEATED_FILE_EDITS_ITEMS]

    return {
        "threshold": eff_threshold,
        "windowJobs": eff_window,
        "scope": "root_session_repo",
        "files": repeated,
    }


def collect_git_diff_summary(work_dir: str, base_commit: Optional[str]) -> Tuple[str, str]:
    if not os.path.isdir(work_dir):
        return "", ""
    diff_stat = ""
    if base_commit and is_valid_git_commit(base_commit):
        rc, out = run_git(work_dir, ["diff", "--stat", f"{base_commit}..HEAD", "--"])
        rc_wt, out_wt = run_git(work_dir, ["diff", "--stat", base_commit, "--"])
        # Prefer working-tree diff against baseCommit when it includes uncommitted changes;
        # otherwise fall back to baseCommit..HEAD.
        diff_stat = out_wt if out_wt else out
    _, status_short = run_git(work_dir, ["status", "--short"])
    return diff_stat, status_short


# ---------------------------------------------------------------------------
# Repo-scoped single-writer lock
# ---------------------------------------------------------------------------


class RepoLockError(RuntimeError):
    def __init__(self, blocking_job_id: str, repo_root: str, lock_payload: Dict[str, Any]):
        self.blocking_job_id = blocking_job_id
        self.repo_root = repo_root
        self.lock_payload = lock_payload
        super().__init__(
            f"Repository '{repo_root}' is locked by active job '{blocking_job_id}'"
        )


def generate_run_id(round_num: int) -> str:
    return f"r{round_num}-{uuid.uuid4().hex[:10]}"


_checkout = workspace.checkout_for_manifest


def _holder_checker(root: Path) -> Callable[[Any], str]:
    def check(holder: Any) -> str:
        if isinstance(holder, TakeoverHolder):
            # Only handback may retire an epoch, even after an exec session exits.
            return "alive"
        if isinstance(holder, WriterHolder):
            if _is_lock_holder_alive(root, holder.to_dict()):
                return "alive"
            return "dead" if any((holder.pid, holder.owner_pid, holder.launcher_pid,
                                  holder.supervisor_pid, holder.child_pid)) else "unknown"
        if isinstance(holder, ReaderHolder):
            data = read_json_typed(manifest_path_for(root, holder.job_id))
            has_identity = bool(holder.pid and (holder.pid_start_time or "").strip())
            if data.status == "missing":
                extra = getattr(holder, "extra", None) or {}
                for key in ("remoteEndpoint", "remote_endpoint", "appServerUrl", "app_server_url"):
                    for endpoint in (getattr(holder, key, None), extra.get(key)):
                        if endpoint and not str(endpoint).strip().startswith("stdio://"):
                            return "unknown"
                if not has_identity:
                    return "unknown"
                return workspace.default_holder_liveness_checker(holder)
            m = data.data
            if (not m or m.get("jobId") != holder.job_id or not m.get("runId")
                    or m["runId"] != holder.run_id):
                return "unknown"
            if not any(type(m.get(k)) is int and m[k] > 0 for k in ("childPid", "supervisorPid")):
                if m.get("state") not in TERMINAL_STATES or not has_identity:
                    return "unknown"
                launcher = m.get("launcherPid")
                start = m.get("launcherPidStartTime")
                if launcher and start:
                    if _is_pid_alive_or_unknown(launcher, start):
                        return "alive"
                elif launcher and is_pid_alive(launcher):
                    return "alive"
                if workspace.default_holder_liveness_checker(holder) != "dead":
                    return "unknown"
            return "alive" if _protected(m) or _is_manifest_process_alive(m) else "dead"
        return workspace.default_holder_liveness_checker(holder)
    return check


def _register_reader(root: Path, checkout: str, job: str, run: str,
                     pid: Optional[int] = None) -> None:
    pid = pid or os.getpid()
    start = _get_pid_start_time(pid)
    if not start:
        raise workspace.CheckoutStateError("Cannot verify reader process identity")
    workspace.register_checkout_reader(root, checkout, ReaderHolder(job, run, pid, start, now_iso()))


def _release_occupancy(root: Path, checkout: Optional[str], job: str, mode: str,
                       number: int, run: Optional[str]) -> None:
    if not checkout:
        return
    if mode == "readonly":
        workspace.unregister_checkout_reader(root, checkout, job, expected_run_id=run)
    else:
        release_repo_lock(root, checkout, job, expected_round=number, expected_run_id=run)


def _stop_evidence(local_stopped: bool, is_unix: bool, remote_stopped: bool,
                   pending: bool = False, *, killed: bool = False) -> StopEvidence:
    return workspace.evaluate_stop_evidence(
        local_pid_states=["gone_or_reused" if local_stopped else "unknown"],
        kill_delivered=killed, is_remote_unix=is_unix,
        remote_probe_result="confirmed_stopped" if remote_stopped else "unknown",
        stop_pending_cleared=not pending,
    )


def _terminal_stop_evidence(m: Dict[str, Any], *, resuming: bool = False) -> StopEvidence:
    """Re-probe unresolved stops before reusing a thread or deleting history."""
    pending = _has_pending_stop(m)
    unix = _is_unix_app_server(m.get("backend"), m.get("appServerUrl"))
    # A supervisor may still be exiting after publishing a verified local result.
    if resuming and not pending:
        local = not (workspace.process_group_live(m, child_only=True)
                     or _is_pid_alive_or_unknown(m.get("childPid"), m.get("childPidStartTime")))
    else:
        local = not _is_manifest_process_alive(m)
    turn = _current_run_turn_id(m)
    remote = not unix or not (pending or m.get("remoteTurnSubmitUncertain")
                              or m.get("remoteTurnConfirmedTerminal") is False
                              or (turn and m.get("remoteTurnConfirmedTerminal") is not True))
    if local and not remote:
        remote = not _is_unix_turn_still_active_or_unknown(
            m.get("appServerUrl"), m.get("childThreadId"), turn,
            pre_submit_turn_ids=m.get("preSubmitTurnIds"),
            submit_uncertain=bool(m.get("remoteTurnSubmitUncertain")) and turn is None,
        )
    return _stop_evidence(local, unix, remote, pending and not (local and remote))


def _manifest_matches_fence(
    disk: Dict[str, Any],
    job_id: str,
    round_num: int,
    expected_run_id: Optional[str],
) -> bool:
    if disk.get("jobId") != job_id:
        return False
    disk_round = disk.get("round")
    if disk_round is not None and disk_round != round_num:
        return False
    if expected_run_id is not None and disk.get("runId") != expected_run_id:
        return False
    return True


def _current_run_turn_id(
    obj: Optional[Dict[str, Any]],
    expected_run_id: Optional[str] = None,
) -> Optional[str]:
    """Return a turn ID ONLY when it belongs to the current runId (never a prior round's lastTurnId)."""
    if not isinstance(obj, dict):
        return None
    obj_run_id = obj.get("runId")
    if expected_run_id is not None and obj_run_id not in (None, expected_run_id):
        return None
    eff_run_id = expected_run_id if expected_run_id is not None else obj_run_id

    active_tid = obj.get("activeTurnId")
    if isinstance(active_tid, str) and active_tid.strip():
        return active_tid.strip()

    last_tid = obj.get("lastTurnId")
    if isinstance(last_tid, str) and last_tid.strip():
        last_run_id = obj.get("lastTurnRunId")
        if isinstance(eff_run_id, str) and eff_run_id:
            if last_run_id == eff_run_id:
                return last_tid.strip()
            return None
        if eff_run_id is None and last_run_id is None:
            return last_tid.strip()
    return None


def _is_starting_launcher_alive(manifest: Dict[str, Any]) -> bool:
    """Return True while state=='starting', supervisorPid is not set yet, and launcherPid is alive/unknown."""
    if manifest.get("state") != "starting":
        return False
    if manifest.get("supervisorPid") is not None:
        return False
    lpid = manifest.get("launcherPid")
    if lpid is None:
        return False
    return _is_pid_alive_or_unknown(lpid, manifest.get("launcherPidStartTime"))


def _try_unlink_control_socket(
    delegations_dir: Path,
    job_id: str,
    sock_path: Optional[str],
    sock_stat: Any,
    run_id: Optional[str] = None,
) -> bool:
    """Safely unlink an orphaned control socket verified by path, type, and (dev, ino)."""
    if not isinstance(sock_path, str) or not sock_path.strip():
        return False
    if not isinstance(sock_stat, dict):
        return False
    dev = sock_stat.get("dev")
    ino = sock_stat.get("ino")
    if (
        isinstance(dev, bool)
        or isinstance(ino, bool)
        or not isinstance(dev, int)
        or not isinstance(ino, int)
    ):
        return False
    try:
        return app_server_backend.unlink_owned_socket(
            sock_path,
            dev,
            ino,
            job_dir=job_dir_for(delegations_dir, job_id),
            job_id=job_id,
            run_id=run_id,
        )
    except Exception:
        return False


def _is_manifest_process_alive(manifest: Dict[str, Any]) -> bool:
    """Return True if manifest's supervisor, child, or starting launcher is alive or identity-unknown."""
    if _is_starting_launcher_alive(manifest):
        return True
    sup_alive = _is_pid_alive_or_unknown(
        manifest.get("supervisorPid"), manifest.get("supervisorPidStartTime")
    )
    child_alive = _is_pid_alive_or_unknown(
        manifest.get("childPid"), manifest.get("childPidStartTime")
    )
    return bool(sup_alive or child_alive or workspace.process_group_live(manifest))


def _is_unix_turn_still_active_or_unknown(
    app_server_url: Optional[str],
    thread_id: Optional[str],
    turn_id: Optional[str] = None,
    timeout: float = 3.0,
    *,
    pre_submit_turn_ids: Optional[Sequence[str]] = None,
    submit_uncertain: bool = False,
) -> bool:
    """Return True if a remote unix:// turn cannot be confirmed terminal."""
    if not isinstance(app_server_url, str) or not app_server_url.strip().startswith("unix://"):
        return False
    if not isinstance(thread_id, str) or not thread_id.strip():
        # Cannot probe without a thread ID; conservatively assume unknown/active if flagged unconfirmed
        return True
    probe = app_server_backend.probe_unix_turn_status(
        app_server_url.strip(),
        thread_id.strip(),
        turn_id=turn_id.strip() if isinstance(turn_id, str) and turn_id.strip() else None,
        timeout=timeout,
        pre_submit_turn_ids=pre_submit_turn_ids,
        submit_uncertain=bool(submit_uncertain),
    )
    return not (bool(probe.get("ok")) and probe.get("terminal") is True)


def _is_lock_holder_alive(
    delegations_dir: Path, lock_data: Dict[str, Any]
) -> bool:
    if workspace.process_group_live(lock_data, child_only=True):
        return True
    blocking_job_id = lock_data.get("jobId")
    lock_round = lock_data.get("round")
    lock_run_id = lock_data.get("runId")
    lock_backend = lock_data.get("backend")
    lock_url = lock_data.get("appServerUrl")
    lock_tid = lock_data.get("childThreadId")
    lock_turn_id = _current_run_turn_id(lock_data, lock_run_id)
    lock_remote_unconfirmed = (lock_data.get("remoteTurnConfirmedTerminal") is False
                               or bool(lock_data.get("remoteTurnSubmitUncertain")))
    lock_stop_pending = _has_pending_stop(lock_data)

    manifest_same_run: Optional[Dict[str, Any]] = None
    if isinstance(blocking_job_id, str) and blocking_job_id:
        try:
            result = read_json_typed(manifest_path_for(delegations_dir, blocking_job_id))
        except ValueError:
            return True
        if result.status not in ("valid", "missing"):
            return True
        m = result.data
        if m is not None and (m.get("jobId") != blocking_job_id or not m.get("state")):
            return True
        if m is not None:
            same_run = True
            if lock_round is not None and m.get("round") is not None and m.get("round") != lock_round:
                same_run = False
            if lock_run_id is not None and m.get("runId") is not None and m.get("runId") != lock_run_id:
                same_run = False
            if same_run:
                stop_pending = _has_pending_stop(m) or lock_stop_pending
                exiting = m.get("state") in TERMINAL_STATES and not stop_pending
                if (m.get("takeoverPending") or m.get("quarantined") or workspace.manual_takeover(m)
                        or workspace.process_group_live(m, child_only=exiting)):
                    return True
                manifest_same_run = m
                if m.get("state") in TERMINAL_STATES:
                    # If a local child process from this lock is still alive or identity-unknown,
                    # treat the repo lock as still held until the writer is confirmed gone.
                    if _is_pid_alive_or_unknown(
                        lock_data.get("childPid"), lock_data.get("childPidStartTime")
                    ) or _is_pid_alive_or_unknown(
                        m.get("childPid"), m.get("childPidStartTime")
                    ):
                        return True
                    if stop_pending and (
                        workspace.process_group_live(lock_data) or _is_pid_alive_or_unknown(
                            lock_data.get("supervisorPid"), lock_data.get("supervisorPidStartTime")
                        )
                        or _is_pid_alive_or_unknown(
                            m.get("supervisorPid"), m.get("supervisorPidStartTime")
                        )
                    ):
                        return True
                    # For unix:// app-server jobs, if remote turn is not confirmed terminal
                    # (or stopPending is set), probe the daemon before allowing lock reclamation.
                    eff_backend = m.get("backend") or lock_backend
                    eff_url = m.get("appServerUrl") or lock_url
                    eff_unconfirmed = (
                        m.get("remoteTurnConfirmedTerminal") is False
                        or m.get("remoteTurnSubmitUncertain")
                        or lock_remote_unconfirmed
                        or stop_pending
                    )
                    if _is_unix_app_server(eff_backend, eff_url) and eff_unconfirmed:
                        eff_tid = m.get("childThreadId") or lock_tid
                        eff_turn = (
                            _current_run_turn_id(m, lock_run_id)
                            or lock_turn_id
                        )
                        eff_submit_uncertain = (
                            (
                                bool(m.get("remoteTurnSubmitUncertain"))
                                if "remoteTurnSubmitUncertain" in m
                                else bool(lock_data.get("remoteTurnSubmitUncertain"))
                            )
                            and eff_turn is None
                        )
                        eff_pre_ids = (
                            m.get("preSubmitTurnIds")
                            if isinstance(m.get("preSubmitTurnIds"), list)
                            else lock_data.get("preSubmitTurnIds")
                        )
                        if _is_unix_turn_still_active_or_unknown(
                            eff_url,
                            eff_tid,
                            eff_turn,
                            pre_submit_turn_ids=eff_pre_ids,
                            submit_uncertain=eff_submit_uncertain,
                        ):
                            return True
                    return False
                if _is_manifest_process_alive(m):
                    return True

    if workspace.process_group_live(lock_data):
        return True
    for pid_key, start_key in (
        ("pid", "pidStartTime"),
        ("supervisorPid", "supervisorPidStartTime"),
        ("childPid", "childPidStartTime"),
        ("ownerPid", "ownerPidStartTime"),
        ("launcherPid", "launcherPidStartTime"),
    ):
        if _is_pid_alive_or_unknown(lock_data.get(pid_key), lock_data.get(start_key)):
            return True

    # Even if supervisor/owner PIDs died or manifest disappeared, if lock tracks an
    # unconfirmed unix:// remote turn, verify with daemon before declaring lock stale.
    eff_backend = (
        manifest_same_run.get("backend") if manifest_same_run is not None else lock_backend
    )
    eff_url = (
        manifest_same_run.get("appServerUrl") if manifest_same_run is not None else lock_url
    )
    eff_unconfirmed = lock_remote_unconfirmed or lock_stop_pending or (
        manifest_same_run is not None
        and (
            manifest_same_run.get("remoteTurnConfirmedTerminal") is False
            or manifest_same_run.get("remoteTurnSubmitUncertain")
            or _has_pending_stop(manifest_same_run)
        )
    )
    if _is_unix_app_server(eff_backend, eff_url) and eff_unconfirmed:
        eff_tid = (
            (manifest_same_run.get("childThreadId") if manifest_same_run else None)
            or lock_tid
        )
        eff_turn = (
            _current_run_turn_id(manifest_same_run, lock_run_id)
            or lock_turn_id
        )
        eff_submit_uncertain = (
            (
                bool(manifest_same_run.get("remoteTurnSubmitUncertain"))
                if (manifest_same_run is not None and "remoteTurnSubmitUncertain" in manifest_same_run)
                else bool(lock_data.get("remoteTurnSubmitUncertain"))
            )
            and eff_turn is None
        )
        eff_pre_ids = (
            manifest_same_run.get("preSubmitTurnIds")
            if (manifest_same_run is not None and isinstance(manifest_same_run.get("preSubmitTurnIds"), list))
            else lock_data.get("preSubmitTurnIds")
        )
        if _is_unix_turn_still_active_or_unknown(
            eff_url,
            eff_tid,
            eff_turn,
            pre_submit_turn_ids=eff_pre_ids,
            submit_uncertain=eff_submit_uncertain,
        ):
            return True

    return False


def acquire_repo_lock(
    delegations_dir: Path,
    repo_root: str,
    job_id: str,
    owner_pid: Optional[int] = None,
    round_num: Optional[int] = None,
    run_id: Optional[str] = None,
    *,
    backend: Optional[str] = None,
    app_server_url: Optional[str] = None,
    child_thread_id: Optional[str] = None,
    allow_foreign_worktree: bool = False,
) -> Dict[str, Any]:
    pid = owner_pid if owner_pid is not None else os.getpid()
    start = _get_pid_start_time(pid)
    writer = WriterHolder(
        job_id, run_id, pid, start, now_iso(), round=round_num, backend=backend,
        app_server_url=app_server_url, child_thread_id=child_thread_id,
        owner_pid=pid, owner_pid_start_time=start, launcher_pid=pid, launcher_pid_start_time=start,
    )
    try:
        state = workspace.acquire_checkout_writer(
            delegations_dir, repo_root, writer, allow_foreign_worktree=allow_foreign_worktree,
            liveness_checker=_holder_checker(delegations_dir),
        )
    except workspace.CheckoutBusyError as exc:
        raise RepoLockError(exc.blocking_job_id, repo_root, exc.state.to_dict() if exc.state else {}) from exc
    return dict(state.writer.to_dict(), repoRoot=state.checkout_realpath)


def _verify_repo_lock_owned(
    delegations_dir: Path,
    repo_root: str,
    job_id: str,
    expected_round: Optional[int] = None,
    expected_run_id: Optional[str] = None,
) -> bool:
    state = workspace.inspect_checkout_state(delegations_dir, repo_root, locked=True)
    w = state.writer if state else None
    return bool(w and w.job_id == job_id and (expected_round is None or w.round in (None, expected_round))
                and (expected_run_id is None or w.run_id == expected_run_id))


def update_repo_lock_pids(
    delegations_dir: Path,
    repo_root: str,
    job_id: str,
    supervisor_pid: Optional[int] = None,
    child_pid: Optional[int] = None,
    expected_round: Optional[int] = None,
    expected_run_id: Optional[str] = None,
    *,
    supervisor_pid_start_time: Optional[str] = None,
    child_pid_start_time: Optional[str] = None,
    backend: Optional[str] = None,
    app_server_url: Optional[str] = None,
    child_thread_id: Optional[str] = None,
    active_turn_id: Optional[str] = None,
    last_turn_id: Optional[str] = None,
    last_turn_run_id: Optional[str] = None,
    clear_turn_ids: bool = False,
    remote_turn_confirmed_terminal: Optional[bool] = None,
    remote_turn_submit_uncertain: Optional[bool] = None,
    pre_submit_turn_ids: Optional[Sequence[str]] = None,
    stop_pending: Optional[bool] = None,
    stop_pending_run_id: Optional[str] = None,
) -> bool:
    """Atomically update repo lock metadata if still owned by (job_id, expected_round, expected_run_id).

    Returns True if lock ownership matched and was updated, False otherwise.
    """
    def update(holder: WriterHolder) -> WriterHolder:
        existing = holder.to_dict()
        if supervisor_pid is not None:
            sup_st = (
                supervisor_pid_start_time
                if supervisor_pid_start_time is not None
                else _get_pid_start_time(supervisor_pid)
            )
            existing["supervisorPid"] = supervisor_pid
            existing["supervisorPidStartTime"] = sup_st
            existing["ownerPid"] = supervisor_pid
            existing["ownerPidStartTime"] = sup_st
        if child_pid is not None:
            child_st = (
                child_pid_start_time
                if child_pid_start_time is not None
                else _get_pid_start_time(child_pid)
            )
            existing["childPid"] = child_pid
            existing["childPidStartTime"] = child_st
        if backend is not None:
            existing["backend"] = backend
        if app_server_url is not None:
            existing["appServerUrl"] = app_server_url
        if child_thread_id is not None:
            existing["childThreadId"] = child_thread_id
        if clear_turn_ids:
            existing["activeTurnId"] = None
            existing["lastTurnId"] = None
            existing["lastTurnRunId"] = None
            existing["preSubmitTurnIds"] = None
        if active_turn_id is not None:
            existing["activeTurnId"] = active_turn_id
        if last_turn_id is not None:
            existing["lastTurnId"] = last_turn_id
            existing["lastTurnRunId"] = (
                last_turn_run_id if last_turn_run_id is not None else existing.get("runId")
            )
        elif last_turn_run_id is not None:
            existing["lastTurnRunId"] = last_turn_run_id
        if remote_turn_confirmed_terminal is not None:
            existing["remoteTurnConfirmedTerminal"] = remote_turn_confirmed_terminal
        if remote_turn_submit_uncertain is not None:
            existing["remoteTurnSubmitUncertain"] = bool(remote_turn_submit_uncertain)
        if pre_submit_turn_ids is not None:
            existing["preSubmitTurnIds"] = list(pre_submit_turn_ids)
        if stop_pending is not None:
            existing["stopPending"] = bool(stop_pending)
            existing["stopPendingRunId"] = (
                stop_pending_run_id if stop_pending else None
            )
        existing["updatedAt"] = now_iso()
        return WriterHolder.from_dict(existing)

    with workspace.checkout_flock(delegations_dir, repo_root):
        if not _verify_repo_lock_owned(delegations_dir, repo_root, job_id, expected_round, expected_run_id):
            return False
        return workspace.update_checkout_writer(
            delegations_dir, repo_root, job_id, update, expected_run_id=expected_run_id,
        ) is not None


def release_repo_lock(
    delegations_dir: Path,
    repo_root: str,
    job_id: str,
    expected_round: Optional[int] = None,
    expected_run_id: Optional[str] = None,
) -> bool:
    # Legacy writers can lack a round. Check the optional fence under the same flock.
    with workspace.checkout_flock(delegations_dir, repo_root):
        if not _verify_repo_lock_owned(delegations_dir, repo_root, job_id, expected_round, expected_run_id):
            return False
        return workspace.release_checkout_writer(
            delegations_dir, repo_root, job_id, expected_run_id=expected_run_id,
        )

# ---------------------------------------------------------------------------
# Manifest management (atomic + race-safe)
# ---------------------------------------------------------------------------


def build_takeover_command(thread_id: Optional[str]) -> Optional[str]:
    if not thread_id:
        return None
    return f"codex resume --all --include-non-interactive {thread_id}"


def read_manifest_locked(
    delegations_dir: Path,
    job_id: str,
) -> Optional[Dict[str, Any]]:
    """Read a job manifest under its per-job flock."""
    mpath = manifest_path_for(delegations_dir, job_id)
    lpath = manifest_lock_path_for(delegations_dir, job_id)
    with file_flock(lpath):
        return read_json_file(mpath)


def _cap_manifest_diff_stat(
    diff_stat: str, max_bytes: int = MAX_MANIFEST_DIFF_STAT_BYTES
) -> str:
    encoded = diff_stat.encode("utf-8")
    if len(encoded) <= max_bytes:
        return diff_stat
    suffix = MANIFEST_DIFF_STAT_TRUNCATED_SUFFIX
    prefix_bytes = max_bytes - len(suffix.encode("utf-8"))
    if prefix_bytes < 0:
        return ""
    # The encoded input is valid UTF-8, so only a partial final character can be dropped.
    return encoded[:prefix_bytes].decode("utf-8", errors="ignore") + suffix


def _record_round(root: Path, m: Dict[str, Any]) -> None:
    """Called once under the manifest flock on an active -> terminal transition."""
    run, number = m.get("runId"), m.get("round")
    if not run or not number:
        return  # pre-fence manifest
    path = round_record_path(job_dir_for(root, m["jobId"]), number)
    committed = m.get("committedResultRunId") == run
    if os.path.lexists(path):
        if committed:
            raise ValueError(f"Round already recorded: {path}")
        return
    full_diff_stat, _ = collect_git_diff_summary(m.get("workDir") or "", m.get("baseCommit"))
    m["roundDiffStat"] = _cap_manifest_diff_stat(full_diff_stat)
    branch = m.get("branch")
    if branch and _checkout_branch(m.get("workDir") or "") != branch:
        branch = None  # A branch change during execution cannot establish lineage.
    record = RoundCommitRecord(
        number, run, m["state"], committed, schema_version=2, job_id=m["jobId"],
        repo_common_dir=m.get("repoCommonDir") or m.get("repoRoot"),
        checkout_realpath=_checkout(m), branch=branch,
        result_path=f"round-{number}-result.json" if committed else None,
        result_sha256=m.get("committedResultSha256") if committed else None,
        turn_id=_current_run_turn_id(m), usage=m.get("roundTokenUsage") or m.get("tokenUsage"),
        compaction_count=m.get("compactionCount") or 0, base_commit=m.get("baseCommit"),
        diff_stat_from_base=full_diff_stat, ended_at=m.get("endedAt"),
    )
    atomic_write_json(path, record.to_dict())
    if committed:
        m.setdefault("committedRounds", {})[str(number)] = round_binding(record)


def _publish_result(disk: Dict[str, Any], result_file: Path, payload: Dict[str, Any]) -> None:
    if disk.get("state") not in ACTIVE_STATES or os.path.lexists(
        round_record_path(result_file.parent, disk["round"])
    ):
        raise ValueError("Cannot overwrite a finalized round")
    # Publish the validated snapshot to both paths, including fallback messages.
    # Never hash a second, potentially different snapshot of the child output.
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(result_file, text)
    atomic_write_json(result_file.with_name("result.json"), payload)
    disk["committedResultSha256"] = compute_bytes_sha256(text.encode("utf-8"))
    disk["resultSchemaVersion"] = 2


def update_manifest_locked(delegations_dir: Path, job_id: str, mutator: Any) -> Optional[Dict[str, Any]]:
    return _manifest_transaction(delegations_dir, job_id, mutator)[1]


def _manifest_transaction(
    delegations_dir: Path,
    job_id: str,
    mutator: Any,
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Atomically read-modify-write a job manifest under per-job flock."""
    mpath = manifest_path_for(delegations_dir, job_id)
    lpath = manifest_lock_path_for(delegations_dir, job_id)
    with file_flock(lpath):
        current = read_json_file(mpath)
        if current is None:
            return "missing_manifest", None
        was_active = current.get("state") in ACTIVE_STATES
        updated = mutator(current)
        if updated is None:
            return "noop_fenced", current
        if was_active and updated.get("state") in TERMINAL_STATES:
            _record_round(delegations_dir, updated)
        workspace.normalize_stop_fields(updated)
        atomic_write_json(mpath, updated)
        return "updated", updated


def reconcile_manifest_liveness(
    delegations_dir: Path, job_id: str, startup_grace_seconds: float = 2.0
) -> Optional[Dict[str, Any]]:
    """Verify live PIDs for active manifests; cleanly fail crashed supervisors."""
    mpath = manifest_path_for(delegations_dir, job_id)
    current = read_json_file(mpath)
    if current is None:
        return None
    if (current.get("state") not in ACTIVE_STATES
            or not job_identity_matches(job_dir_for(delegations_dir, job_id), current)):
        return current

    sup_pid = current.get("supervisorPid")
    if _is_manifest_process_alive(current):
        return current

    # Give a brand-new or resuming 'starting' job without supervisorPid a tiny grace window
    if current.get("state") == "starting" and sup_pid is None:
        ref_dt = parse_iso(current.get("lastEventAt")) or parse_iso(current.get("startedAt"))
        if ref_dt and (now_utc() - ref_dt).total_seconds() < startup_grace_seconds:
            return current

    # Snapshot exact round/run/turn identity BEFORE any unlocked remote probe so a stale
    # probe result can NEVER overwrite or release a newer round's manifest/lock.
    orig_round = current.get("round")
    orig_run_id = current.get("runId")
    orig_thread_id = current.get("childThreadId")
    orig_turn_id = _current_run_turn_id(current, orig_run_id)
    orig_submit_uncertain = bool(current.get("remoteTurnSubmitUncertain")) and orig_turn_id is None
    orig_pre_submit_turn_ids = (
        list(current["preSubmitTurnIds"])
        if isinstance(current.get("preSubmitTurnIds"), list)
        else None
    )
    orig_repo_root = _checkout(current)

    is_unix = _is_unix_app_server(current.get("backend"), current.get("appServerUrl"))
    remote_confirmed_terminal = True
    if is_unix:
        if orig_thread_id or current.get("remoteTurnConfirmedTerminal") is False or orig_submit_uncertain:
            remote_confirmed_terminal = not _is_unix_turn_still_active_or_unknown(
                current.get("appServerUrl"),
                orig_thread_id,
                orig_turn_id,
                pre_submit_turn_ids=orig_pre_submit_turn_ids,
                submit_uncertain=orig_submit_uncertain,
            )

    committed_failure = False
    sock_to_unlink: Optional[Tuple[Optional[str], Any, Optional[str]]] = None

    def _mark_crashed(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        nonlocal committed_failure, sock_to_unlink
        if disk.get("round") != orig_round or _checkout(disk) != orig_repo_root:
            return None
        if disk.get("runId") != orig_run_id:
            return None
        if disk.get("state") not in ACTIVE_STATES:
            return None
        if _is_manifest_process_alive(disk):
            return None
        if disk.get("state") == "starting" and disk.get("supervisorPid") is None:
            disk_ref = parse_iso(disk.get("lastEventAt")) or parse_iso(disk.get("startedAt"))
            if disk_ref and (now_utc() - disk_ref).total_seconds() < startup_grace_seconds:
                return None
        if is_unix:
            if disk.get("childThreadId") != orig_thread_id:
                return None
            if _current_run_turn_id(disk, orig_run_id) != orig_turn_id:
                return None
            if (bool(disk.get("remoteTurnSubmitUncertain")) and orig_turn_id is None) != orig_submit_uncertain:
                return None

        if disk.get("controlSocketPath") and disk.get("controlSocketStat"):
            sock_to_unlink = (
                str(disk["controlSocketPath"]),
                disk["controlSocketStat"],
                orig_run_id,
            )

        disk["state"] = "failed"
        disk["phase"] = None
        disk["committedResultRunId"] = None
        if is_unix:
            disk["remoteTurnConfirmedTerminal"] = remote_confirmed_terminal
            disk["remoteTurnSubmitUncertain"] = (
                False if remote_confirmed_terminal else orig_submit_uncertain
            )
            if remote_confirmed_terminal and "activeTurnId" in disk:
                disk["activeTurnId"] = None
        else:
            if "activeTurnId" in disk:
                disk["activeTurnId"] = None
        if "controlSocketPath" in disk:
            disk["controlSocketPath"] = None
        if "controlSocketStat" in disk:
            disk["controlSocketStat"] = None
        disk["endedAt"] = now_iso()
        disk["lastEventAt"] = disk["endedAt"]
        if not disk.get("errorSummary"):
            if is_unix and not remote_confirmed_terminal:
                disk["errorSummary"] = (
                    "Supervisor exited while remote unix:// app-server turn could not be confirmed stopped"
                )
            else:
                disk["errorSummary"] = (
                    "Supervisor and child Codex process are no longer running"
                )
        committed_failure = True
        return disk

    updated = update_manifest_locked(delegations_dir, job_id, _mark_crashed)
    if committed_failure:
        if sock_to_unlink is not None:
            _try_unlink_control_socket(
                delegations_dir,
                job_id,
                sock_to_unlink[0],
                sock_to_unlink[1],
                run_id=sock_to_unlink[2],
            )
        if orig_repo_root:
            if workspace.can_release_checkout_writer(_stop_evidence(True, is_unix, remote_confirmed_terminal)):
                _release_occupancy(delegations_dir, orig_repo_root, job_id, current.get("mode"),
                                   orig_round, orig_run_id)
            elif current.get("mode") != "readonly":
                update_repo_lock_pids(
                    delegations_dir,
                    orig_repo_root,
                    job_id,
                    expected_round=orig_round,
                    expected_run_id=orig_run_id,
                    child_thread_id=orig_thread_id,
                    active_turn_id=orig_turn_id,
                    last_turn_id=orig_turn_id,
                    last_turn_run_id=(orig_run_id if orig_turn_id else None),
                    clear_turn_ids=(orig_turn_id is None),
                    remote_turn_confirmed_terminal=False,
                    remote_turn_submit_uncertain=orig_submit_uncertain,
                    pre_submit_turn_ids=orig_pre_submit_turn_ids,
                )
    return updated


# ---------------------------------------------------------------------------
# JSONL event parsing & result contract validation
# ---------------------------------------------------------------------------


def _truncate(text: str, max_len: int = 64) -> str:
    collapsed = re.sub(r"\s+", " ", text).strip()
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 1].rstrip() + "…"


def extract_thread_id_from_event(event: Dict[str, Any]) -> Optional[str]:
    tid = event.get("thread_id")
    if isinstance(tid, str) and tid.strip():
        return tid.strip()
    payload = event.get("payload")
    if isinstance(payload, dict):
        ptid = payload.get("thread_id") or payload.get("id")
        if isinstance(ptid, str) and ptid.strip() and event.get("type") in (
            "thread.started",
            "session_meta",
        ):
            return ptid.strip()
    return None


def _read_session_meta_cwd(jsonl_path: Path) -> Optional[str]:
    try:
        with jsonl_path.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(5):
                line = fh.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("type") == "session_meta":
                    payload = obj.get("payload")
                    if isinstance(payload, dict):
                        cwd = payload.get("cwd")
                        if isinstance(cwd, str) and cwd.strip() and os.path.isdir(cwd):
                            return os.path.realpath(cwd)
    except OSError:
        return None
    return None


def discover_codex_session_cwd(
    thread_id: Optional[str],
    codex_home: Optional[Path] = None,
    allow_full_scan: bool = True,
) -> Optional[str]:
    """Locate Codex rollout JSONL for thread_id and extract session_meta.payload.cwd."""
    if not thread_id or not isinstance(thread_id, str) or not thread_id.strip():
        return None
    tid = thread_id.strip()
    sessions_dir = (codex_home or get_codex_home()) / "sessions"
    if not sessions_dir.is_dir():
        return None

    pattern = f"*{tid}*.jsonl"
    # Fast path: check today and yesterday (local and UTC) before walking all history
    seen_dirs = set()
    candidate_dirs: List[Path] = []
    for base_dt in (datetime.now(), now_utc()):
        for delta_days in (0, 1):
            d = base_dt - timedelta(days=delta_days)
            day_dir = sessions_dir / f"{d.year:04d}" / f"{d.month:02d}" / f"{d.day:02d}"
            key = str(day_dir)
            if key not in seen_dirs and day_dir.is_dir():
                seen_dirs.add(key)
                candidate_dirs.append(day_dir)

    for day_dir in candidate_dirs:
        for match in sorted(day_dir.glob(pattern), reverse=True):
            cwd = _read_session_meta_cwd(match)
            if cwd:
                return cwd

    if not allow_full_scan:
        return None

    # Fallback: walk entire sessions tree (handles custom test layouts or older threads)
    try:
        for match in sorted(sessions_dir.rglob(pattern), reverse=True):
            cwd = _read_session_meta_cwd(match)
            if cwd:
                return cwd
    except OSError:
        return None
    return None


def sync_session_workdir(
    delegations_dir: Path,
    job_id: str,
    manifest: Dict[str, Any],
    allow_full_scan: bool = True,
) -> Dict[str, Any]:
    """Ensure manifest.workDir reflects Codex's actual rollout cwd (never overrides managedWorktree)."""
    if manifest.get("managedWorktree") or manifest.get("backend") == "app-server":
        return manifest
    tid = manifest.get("childThreadId")
    if not isinstance(tid, str) or not tid.strip():
        return manifest
    home = manifest.get("codexHome")
    discovered = discover_codex_session_cwd(
        tid, codex_home=Path(home) if home else None, allow_full_scan=allow_full_scan
    )
    if not discovered:
        return manifest
    return _set_session_workdir(delegations_dir, job_id, manifest, discovered)


def _set_session_workdir(root: Path, job: str, manifest: Dict[str, Any], discovered: str) -> Dict[str, Any]:
    discover_checkout = (manifest.get("isWorktree") and not manifest.get("managedWorktree")
                         and manifest.get("backend", "exec") == "exec")
    if not discover_checkout and manifest.get("workDir") == discovered:
        return manifest
    checkout = None
    if discover_checkout:
        is_git, checkout, _ = detect_git_info(discovered)
        if not is_git or (manifest.get("repoCommonDir") and
                          detect_git_common_dir(checkout) != manifest["repoCommonDir"]):
            raise workspace.CheckoutStateError("Cannot verify discovered Git checkout")
        if manifest.get("checkoutRealpath") not in (None, checkout):
            raise workspace.CheckoutStateError("Discovered checkout changed")

    def apply(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if (disk.get("managedWorktree") or disk.get("runId") != manifest.get("runId")
                or disk.get("round") != manifest.get("round")):
            return None
        if discover_checkout and disk.get("state") not in ACTIVE_STATES:
            if disk.get("state") in PROTECTED_EXTERNAL_STATES or _has_pending_stop(disk):
                return None
            if disk.get("checkoutRealpath") == checkout and disk.get("workDir") == discovered:
                return None
            disk["checkoutRealpath"] = checkout
        elif discover_checkout:
            if disk.get("checkoutRealpath"):
                if disk["checkoutRealpath"] != checkout:
                    raise workspace.CheckoutStateError("Concurrent checkout mismatch")
                state = workspace.inspect_checkout_state(root, checkout)
                if not state:
                    raise workspace.CheckoutStateError("Discovered checkout lost occupancy")
                holder = state.readers.get(job) if disk.get("mode") == "readonly" else state.writer
                if not holder or holder.job_id != job or holder.run_id != disk.get("runId"):
                    raise workspace.CheckoutStateError("Discovered checkout changed owner")
                return None
            if disk.get("mode") == "readonly":
                _register_reader(root, checkout, job, disk.get("runId"), disk.get("supervisorPid"))
            else:
                acquire_repo_lock(root, checkout, job, owner_pid=disk.get("supervisorPid"),
                                  round_num=disk.get("round"), run_id=disk.get("runId"),
                                  backend="exec", allow_foreign_worktree=disk.get("allowForeignWorktree", False))
                if not update_repo_lock_pids(root, checkout, job, child_pid=disk.get("childPid"),
                                             expected_run_id=disk.get("runId")):
                    raise workspace.CheckoutStateError("Checkout registration failed")
            disk["checkoutRealpath"] = checkout
        elif disk.get("workDir") == discovered or disk.get("takeover"):
            return None
        disk["workDir"] = discovered
        return disk

    with workspace.checkout_flock(root, checkout) if discover_checkout else nullcontext():
        return update_manifest_locked(root, job, apply) or manifest


def extract_last_tool_from_event(event: Dict[str, Any]) -> Optional[str]:
    etype = event.get("type")
    if etype == "turn.started":
        return "thinking"

    if etype in ("item.started", "item.updated", "item.completed"):
        item = event.get("item")
        if not isinstance(item, dict):
            return None
        itype = item.get("type")
        if itype == "command_execution":
            cmd = item.get("command") or item.get("cmd") or ""
            if isinstance(cmd, list):
                cmd = " ".join(str(x) for x in cmd)
            if isinstance(cmd, str) and cmd.strip():
                return f"cmd: {_truncate(_unwrap_shell_command(cmd), 56)}"
            return "cmd: shell"

        if itype == "file_change":
            changes = item.get("changes")
            paths: List[str] = []
            if isinstance(changes, list):
                for c in changes:
                    if isinstance(c, dict) and isinstance(c.get("path"), str):
                        paths.append(os.path.basename(c["path"]))
                    elif isinstance(c, str):
                        paths.append(os.path.basename(c))
            elif isinstance(item.get("path"), str):
                paths.append(os.path.basename(item["path"]))
            elif isinstance(item.get("file_path"), str):
                paths.append(os.path.basename(item["file_path"]))
            if paths:
                head = paths[0]
                suffix = f" (+{len(paths) - 1})" if len(paths) > 1 else ""
                return _truncate(f"edit: {head}{suffix}", 60)
            return "edit: file"

        if itype == "mcp_tool_call":
            server = item.get("server")
            tool = item.get("tool") or item.get("name")
            if isinstance(server, str) and isinstance(tool, str):
                return _truncate(f"mcp: {server}.{tool}", 60)
            if isinstance(tool, str):
                return _truncate(f"mcp: {tool}", 60)
            return "mcp: tool"

        if itype == "web_search":
            q = item.get("query") or ""
            if isinstance(q, str) and q.strip():
                return f"search: {_truncate(q, 52)}"
            return "search"

        if itype == "reasoning":
            text = item.get("text") or item.get("summary")
            if isinstance(text, str) and text.strip():
                return f"thinking: {_truncate(text, 48)}"
            return "thinking"

        if itype == "todo_list":
            return "planning"

        if itype == "collab_tool_call":
            tool = item.get("tool") or "subagent"
            return _truncate(f"collab: {tool}", 56)

        if itype == "error":
            msg = item.get("message") or "error"
            return f"error: {_truncate(str(msg), 52)}"

    return None


def extract_error_from_event(event: Dict[str, Any]) -> Optional[str]:
    etype = event.get("type")
    if etype == "error":
        msg = event.get("message")
        if isinstance(msg, str) and msg.strip():
            return _truncate(msg, 240)
    if etype == "turn.failed":
        err = event.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            return _truncate(err["message"], 240)
        if isinstance(err, str) and err.strip():
            return _truncate(err, 240)
    if etype in ("item.started", "item.completed"):
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "error":
            msg = item.get("message")
            if isinstance(msg, str) and msg.strip():
                return _truncate(msg, 240)
    return None


def load_and_validate_result_file(path: Path) -> Tuple[bool, Optional[Dict[str, Any]], Optional[str]]:
    verified = verify_committed_result_bytes(path, expected_schema_version=2)
    if verified.integrity == "decode_error":
        return False, None, f"Invalid JSON in result file: {verified.error}"
    return verified.integrity == "ok", verified.payload, verified.error



# ---------------------------------------------------------------------------
# Codex CLI command builders
# ---------------------------------------------------------------------------


def build_codex_exec_cmd(
    codex_bin: str,
    work_dir: str,
    mode: str,
    schema_path: Path,
    result_path: Path,
    cli_model: Optional[str],
    cli_effort: Optional[str],
    worktree: bool,
    is_git_repo: bool,
    images: Sequence[str],
    cli_service_tier: Optional[str] = None,
) -> List[str]:
    cmd: List[str] = [codex_bin, "exec", "-C", work_dir]

    if mode == "yolo":
        cmd.append("--dangerously-bypass-approvals-and-sandbox")
    elif mode == "workspace":
        cmd.extend(["-c", 'approval_policy="never"', "--sandbox", "workspace-write"])
    elif mode == "readonly":
        cmd.extend(["-c", 'approval_policy="never"', "--sandbox", "read-only"])
    else:
        raise ValueError(f"Unsupported mode: {mode}")

    if worktree:
        cmd.append("--worktree")
    if not is_git_repo:
        cmd.append("--skip-git-repo-check")

    if cli_model:
        cmd.extend(["-m", cli_model])
    if cli_effort:
        cmd.extend(["-c", f'model_reasoning_effort="{cli_effort}"'])
    if cli_service_tier:
        cmd.extend(["-c", f'service_tier="{cli_service_tier}"'])

    for img in images:
        cmd.extend(["-i", img])

    cmd.extend(
        [
            "--json",
            "--output-schema",
            str(schema_path),
            "-o",
            str(result_path),
            "-",
        ]
    )
    return cmd


def build_codex_resume_cmd(
    codex_bin: str,
    thread_id: str,
    mode: str,
    schema_path: Path,
    result_path: Path,
    cli_model: Optional[str],
    cli_effort: Optional[str],
    is_git_repo: bool,
    images: Sequence[str],
    cli_service_tier: Optional[str] = None,
) -> List[str]:
    cmd: List[str] = [codex_bin, "exec", "resume"]

    if mode == "yolo":
        cmd.append("--dangerously-bypass-approvals-and-sandbox")
    elif mode == "workspace":
        cmd.extend(
            [
                "-c",
                'approval_policy="never"',
                "-c",
                'sandbox_mode="workspace-write"',
            ]
        )
    elif mode == "readonly":
        cmd.extend(
            [
                "-c",
                'approval_policy="never"',
                "-c",
                'sandbox_mode="read-only"',
            ]
        )
    else:
        raise ValueError(f"Unsupported mode: {mode}")

    if not is_git_repo:
        cmd.append("--skip-git-repo-check")

    if cli_model:
        cmd.extend(["-m", cli_model])
    if cli_effort:
        cmd.extend(["-c", f'model_reasoning_effort="{cli_effort}"'])
    if cli_service_tier:
        cmd.extend(["-c", f'service_tier="{cli_service_tier}"'])

    for img in images:
        cmd.extend(["-i", img])

    cmd.extend(
        [
            "--json",
            "--output-schema",
            str(schema_path),
            "-o",
            str(result_path),
            thread_id,
            "-",
        ]
    )
    return cmd


# ---------------------------------------------------------------------------
# Detached Supervisor
# ---------------------------------------------------------------------------


def _read_tail_error(stderr_path: Path) -> Optional[str]:
    if not stderr_path.is_file():
        return None
    try:
        lines = [ln.strip() for ln in stderr_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    except OSError:
        return None
    # Prefer non-MCP noise lines if present
    useful = [ln for ln in lines if "rmcp::transport::worker" not in ln]
    target = useful[-1] if useful else (lines[-1] if lines else None)
    return _truncate(target, 240) if target else None


@contextmanager
def _spawn_guard(root: Path, checkout: Optional[str], job: str) -> Iterator[None]:
    with workspace.checkout_flock(root, checkout) if checkout else nullcontext():
        with file_flock(manifest_lock_path_for(root, job)):
            yield


def _spawn_child(mpath: Path, disk: Dict[str, Any], spawn: Callable[[], Any]) -> Any:
    """Inside _spawn_guard, keep intent on disk until the PID and PGID publish together."""
    if disk.get("childSpawnPending"):
        raise workspace.CheckoutStateError("Previous child spawn is still unconfirmed")
    if disk.get("mode") == "readonly" and disk.get("checkoutRealpath"):
        # Transfer the launcher registration before a local child can execute.
        root, checkout, job = mpath.parent, disk["checkoutRealpath"], disk["jobId"]
        state = workspace.inspect_checkout_state(root, checkout)
        reader = state.readers.get(job) if state else None
        if not reader or reader.run_id != disk.get("runId"):
            raise workspace.CheckoutStateError("Child spawn lost reader")
        _register_reader(root, checkout, job, reader.run_id)
    atomic_write_json(mpath, dict(disk, childSpawnPending=True))
    try:
        return spawn()
    except OSError:
        atomic_write_json(mpath, disk)
        raise


def _forget_reaped_child(mpath: Path, disk: Dict[str, Any]) -> None:
    disk.update(childPid=None, childPidStartTime=None)
    disk.pop("childPgid", None)
    try:
        atomic_write_json(mpath, disk)
    except OSError:
        pass  # The persisted PID or pending intent remains authoritative.


def _recommend_handoff(m: Dict[str, Any]) -> None:
    m["handoffRecommended"] = ((m.get("contextWindowFillPct") or 0) >= 75.0
                               or (m.get("compactionCount") or 0) >= 1)


def _bind_round_checkout(spec: Dict[str, Any], m: Dict[str, Any], number: int) -> None:
    """Bind command metadata to the active manifest before touching a checkout."""
    mode = m.get("mode") or spec.get("mode") or "yolo"
    if mode not in SUPPORTED_MODES or spec.get("mode", mode) != mode:
        raise ValueError("Round permission mode mismatch")
    spec["mode"] = mode
    if (m.get("repoRoot") and spec.get("repoRoot")
            and os.path.realpath(m["repoRoot"]) != os.path.realpath(spec["repoRoot"])):
        raise ValueError("Round source repository mismatch")
    work = m.get("workDir") or spec.get("workDir") or spec["cwd"]
    if any(os.path.realpath(spec[key]) != os.path.realpath(work)
           for key in ("cwd", "workDir") if spec.get(key)):
        raise ValueError("Round working directory mismatch")
    if (number == 1 and m.get("backend", "exec") == "exec" and m.get("isWorktree")
            and not m.get("managedWorktree") and not m.get("checkoutRealpath")):
        if not spec.get("isWorktree") or spec.get("checkoutRealpath"):
            raise ValueError("Unverified exec worktree")
        return
    known, actual = workspace.resolve_checkout_root(work)
    checkout = _checkout(m)
    if (known is None or checkout != actual or (spec.get("checkoutRealpath")
            and os.path.realpath(spec["checkoutRealpath"]) != actual)):
        raise ValueError("Round checkout mismatch")
    spec["checkoutRealpath"] = actual


def _with_checkout_finalization(runner: Callable) -> Callable:
    def supervise(delegations_dir: Path, job_id: str, round_num: int, cmd_spec: Dict[str, Any],
                  expected_run_id: Optional[str] = None) -> int:
        run = expected_run_id or cmd_spec.get("runId")
        spec = dict(cmd_spec)
        try:
            m = read_json_file(manifest_path_for(delegations_dir, job_id))
            if m and _manifest_matches_fence(m, job_id, round_num, run) and m.get("state") in ACTIVE_STATES:
                try:
                    _bind_round_checkout(spec, m, round_num)
                except ValueError as exc:
                    message = ("invalid_managed_worktree: " if m.get("managedWorktree") else "") + str(exc)
                    def fail(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                        if (_manifest_matches_fence(disk, job_id, round_num, run)
                                and disk.get("state") in ACTIVE_STATES):
                            return dict(disk, state="failed", errorSummary=message, endedAt=now_iso())
                        return None
                    update_manifest_locked(delegations_dir, job_id, fail)
                    return 1
            return runner(delegations_dir, job_id, round_num, spec, run)
        finally:
            if not spec.get("checkoutOwnershipLost") and not spec.get("childStillRunning"):
                _finish_supervisor_checkout(delegations_dir, job_id, round_num, run, spec)
    return supervise


@_with_checkout_finalization
def _run_app_server_supervisor(
    delegations_dir: Path,
    job_id: str,
    round_num: int,
    cmd_spec: Dict[str, Any],
    expected_run_id: Optional[str] = None,
) -> int:
    job_dir = job_dir_for(delegations_dir, job_id)
    work_dir: str = str(cmd_spec.get("workDir") or cmd_spec["cwd"])
    prompt_file = Path(cmd_spec["promptFile"])
    result_file = Path(cmd_spec["resultFile"])
    events_file = Path(cmd_spec["eventsFile"])
    master_events_file = job_dir / "events.jsonl"
    stream_file = Path(cmd_spec.get("streamFile") or (job_dir / "stream.jsonl"))
    stderr_file = Path(cmd_spec["stderrFile"])
    kind = cmd_spec.get("roundKind") or ("resume" if cmd_spec.get("resumeThreadId") else "start")
    baseline = cmd_spec.get("baselineTokenUsage")
    timings_file = Path(
        cmd_spec.get("timingsFile") or (job_dir / f"round-{round_num}-timings.json")
    )
    repo_root = cmd_spec.get("checkoutRealpath") or cmd_spec["repoRoot"]
    managed_worktree: bool = bool(cmd_spec.get("managedWorktree"))
    mode: str = str(cmd_spec.get("mode") or "yolo")
    run_id: Optional[str] = (
        expected_run_id if expected_run_id is not None else cmd_spec.get("runId")
    )
    codex_bin: Optional[str] = cmd_spec.get("codexBin") or resolve_codex_bin()
    listen_url: str = str(cmd_spec.get("appServerUrl") or "stdio://")
    is_unix_transport = listen_url.startswith("unix://")
    raw_disabled = cmd_spec.get("disabledPluginIds")
    disabled_plugins: Optional[List[str]]
    if raw_disabled is None:
        disabled_plugins = None
    elif isinstance(raw_disabled, list):
        disabled_plugins = normalize_disabled_plugins(raw_disabled, strict=True)
    else:
        disabled_plugins = None
    model_arg: Optional[str] = cmd_spec.get("model")
    effort_arg: Optional[str] = cmd_spec.get("effort")
    service_tier_arg: Optional[str] = cmd_spec.get("serviceTier")
    images: Tuple[str, ...] = tuple(
        str(x) for x in (cmd_spec.get("images") or ()) if isinstance(x, str) and x
    )
    resume_thread_id: Optional[str] = cmd_spec.get("resumeThreadId") or None

    sigterm_received = threading.Event()

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        sigterm_received.set()

    signal.signal(signal.SIGTERM, _handle_sigterm)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    # Check whether manifest is missing, already superseded, or no longer active before spawn
    initial_manifest = read_json_file(manifest_path_for(delegations_dir, job_id))
    if initial_manifest is None:
        return 1
    if not _manifest_matches_fence(initial_manifest, job_id, round_num, run_id):
        return 0
    if not cmd_spec.get("mode") and initial_manifest.get("mode"):
        mode = str(initial_manifest.get("mode"))
    uses_repo_lock = mode != "readonly"
    if initial_manifest.get("managedWorktree"):
        managed_worktree = True
    if initial_manifest.get("state") not in ACTIVE_STATES:
        return 0

    if managed_worktree:
        wt_ok, wt_reason = app_server_backend.validate_managed_worktree_path(
            cmd_spec["repoRoot"], delegations_dir, job_id, work_dir,
            repo_common_dir=cmd_spec.get("repoCommonDir") or initial_manifest.get("repoCommonDir"),
        )
        if not wt_ok:
            fail_ts = now_iso()

            def _fail_wt(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                    return None
                if disk.get("state") not in ACTIVE_STATES:
                    return None
                disk["state"] = "failed"
                disk["phase"] = None
                disk["activeTurnId"] = None
                disk["controlSocketPath"] = None
                disk["controlSocketStat"] = None
                disk["committedResultRunId"] = None
                disk["endedAt"] = fail_ts
                disk["lastEventAt"] = fail_ts
                disk["errorSummary"] = f"invalid_managed_worktree: {wt_reason}"
                return disk

            update_manifest_locked(delegations_dir, job_id, _fail_wt)
            return 1

    try:
        prompt_text = prompt_file.read_text(encoding="utf-8")
    except OSError as exc:
        def _fail_prompt(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                return None
            if disk.get("state") not in ACTIVE_STATES:
                return None
            disk["state"] = "failed"
            disk["phase"] = None
            disk["activeTurnId"] = None
            disk["controlSocketPath"] = None
            disk["controlSocketStat"] = None
            disk["committedResultRunId"] = None
            disk["endedAt"] = now_iso()
            disk["lastEventAt"] = disk["endedAt"]
            disk["errorSummary"] = f"Supervisor failed to read prompt file: {exc}"
            return disk

        update_manifest_locked(delegations_dir, job_id, _fail_prompt)
        return 1

    sup_pid = os.getpid()
    sup_start_time = _get_pid_start_time(sup_pid)
    init_fenced_out = False
    init_externally_stopped = False
    init_inactive = False

    def _mark_sup_started(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        nonlocal init_fenced_out, init_externally_stopped, init_inactive
        if not _manifest_matches_fence(disk, job_id, round_num, run_id):
            init_fenced_out = True
            return None
        if disk.get("state") in PROTECTED_EXTERNAL_STATES:
            init_externally_stopped = True
            disk["supervisorPid"] = sup_pid
            disk["supervisorPidStartTime"] = sup_start_time
            disk["phase"] = None
            disk["activeTurnId"] = None
            disk["controlSocketPath"] = None
            disk["controlSocketStat"] = None
            return disk
        if disk.get("state") not in ACTIVE_STATES:
            init_inactive = True
            return None
        disk["supervisorPid"] = sup_pid
        disk["supervisorPidStartTime"] = sup_start_time
        return disk

    sup_marked = update_manifest_locked(delegations_dir, job_id, _mark_sup_started)
    if sup_marked is None:
        return 1
    if init_fenced_out or init_inactive:
        return 0
    if init_externally_stopped:
        return 0

    if uses_repo_lock:
        # Legacy unmanaged app-server worktrees were launched without a holder.
        # Acquire one before using the same mandatory update path as new jobs.
        if (initial_manifest.get("isWorktree") and not managed_worktree
                and "checkoutRealpath" not in initial_manifest):
            acquire_repo_lock(delegations_dir, repo_root, job_id, round_num=round_num,
                              run_id=run_id, backend="app-server", app_server_url=listen_url)
        lock_ok = update_repo_lock_pids(
            delegations_dir,
            repo_root,
            job_id,
            supervisor_pid=sup_pid,
            supervisor_pid_start_time=sup_start_time,
            expected_round=round_num,
            expected_run_id=run_id,
            backend="app-server",
            app_server_url=listen_url if is_unix_transport else None,
        )
        if not lock_ok:
            cmd_spec["checkoutOwnershipLost"] = True
            fail_ts = now_iso()

            def _fail_lost_lock(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                    return None
                if disk.get("state") not in ACTIVE_STATES:
                    return None
                disk["state"] = "failed"
                disk["phase"] = None
                disk["activeTurnId"] = None
                disk["controlSocketPath"] = None
                disk["controlSocketStat"] = None
                disk["committedResultRunId"] = None
                disk["endedAt"] = fail_ts
                disk["lastEventAt"] = fail_ts
                disk["errorSummary"] = "Repo lock ownership lost before spawning app-server"
                return disk

            update_manifest_locked(delegations_dir, job_id, _fail_lost_lock)
            return 1

    finalized = False
    last_progress_flush_m = 0.0
    last_flushed_phase: Optional[str] = None
    last_flushed_usage: Optional[Dict[str, Any]] = None
    progress_lock = threading.Lock()
    observed_child_pid: Optional[int] = None
    observed_child_start_time: Optional[str] = None
    observed_thread_id: Optional[str] = resume_thread_id
    observed_turn_id: Optional[str] = None
    observed_sock_path: Optional[str] = None
    observed_sock_stat: Optional[Dict[str, int]] = None
    turn_submitting_flag = False
    turn_started_flag = False
    remote_confirmed_terminal = True
    remote_submit_uncertain = False
    observed_pre_submit_turn_ids: Optional[List[str]] = None
    externally_stopped_seen = False
    spawn_lock_lost = False

    def _spawn_under_lock(spawn_fn: Callable[[], Any]) -> Any:
        """Atomically check active/fence/lock, spawn stdio:// child, and register childPid under manifest lock."""
        nonlocal observed_child_pid, observed_child_start_time, externally_stopped_seen, spawn_lock_lost
        mpath = manifest_path_for(delegations_dir, job_id)
        with _spawn_guard(delegations_dir, repo_root, job_id):
            disk = read_json_file(mpath)
            if (
                disk is None
                or sigterm_received.is_set()
                or externally_stopped_seen
                or not _manifest_matches_fence(disk, job_id, round_num, run_id)
                or disk.get("state") in PROTECTED_EXTERNAL_STATES
                or disk.get("state") not in ACTIVE_STATES
            ):
                if (
                    disk is None
                    or not _manifest_matches_fence(disk, job_id, round_num, run_id)
                    or disk.get("state") in PROTECTED_EXTERNAL_STATES
                ):
                    externally_stopped_seen = True
                raise app_server_backend.AppServerSpawnAbortedError(
                    "Manifest fence or active state lost before spawning app-server"
                )
            if uses_repo_lock and not _verify_repo_lock_owned(
                delegations_dir,
                repo_root,
                job_id,
                expected_round=round_num,
                expected_run_id=run_id,
            ):
                cmd_spec["checkoutOwnershipLost"] = True
                spawn_lock_lost = True
                raise RuntimeError("Repo lock ownership lost before spawning app-server")

            proc = _spawn_child(mpath, disk, spawn_fn)
            c_pid: Optional[int] = None
            c_start: Optional[str] = None
            try:
                c_pid = getattr(proc, "pid", None)
                c_start = (
                    _get_pid_start_time(c_pid)
                    if isinstance(c_pid, int) and c_pid > 0
                    else None
                )
                if isinstance(c_pid, int) and c_pid > 0:
                    observed_child_pid = c_pid
                    observed_child_start_time = c_start
                    disk["supervisorPid"] = sup_pid
                    disk["supervisorPidStartTime"] = sup_start_time
                    disk["childPid"] = c_pid
                    disk["childPgid"] = c_pid
                    disk["childPidStartTime"] = c_start
                    disk["lastEventAt"] = now_iso()
                    atomic_write_json(mpath, disk)
                    if uses_repo_lock:
                        lock_ok = update_repo_lock_pids(
                            delegations_dir,
                            repo_root,
                            job_id,
                            supervisor_pid=sup_pid,
                            supervisor_pid_start_time=sup_start_time,
                            child_pid=c_pid,
                            child_pid_start_time=c_start,
                            expected_round=round_num,
                            expected_run_id=run_id,
                        )
                        if not lock_ok:
                            cmd_spec["checkoutOwnershipLost"] = True
                            spawn_lock_lost = True
                            raise RuntimeError(
                                "Repo lock ownership lost while registering app-server childPid"
                            )
            except Exception:
                reaped = _reap_unregistered_child_proc(
                    proc, expected_start_time=c_start
                )
                if reaped:
                    observed_child_pid = None
                    observed_child_start_time = None
                    _forget_reaped_child(mpath, disk)
                raise
            return proc

    def _on_control_socket_started(
        control_sock_path: Path, sock_stat: Optional[Dict[str, int]]
    ) -> None:
        nonlocal observed_sock_path, observed_sock_stat, externally_stopped_seen
        observed_sock_path = str(control_sock_path)
        observed_sock_stat = dict(sock_stat) if isinstance(sock_stat, dict) else None

        def _apply_sock(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            nonlocal externally_stopped_seen
            if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                externally_stopped_seen = True
                return None
            disk["controlSocketPath"] = str(control_sock_path)
            disk["controlSocketStat"] = (
                dict(sock_stat) if isinstance(sock_stat, dict) else None
            )
            if disk.get("state") in PROTECTED_EXTERNAL_STATES:
                externally_stopped_seen = True
                return disk
            return disk

        status, registered = _manifest_transaction(delegations_dir, job_id, _apply_sock)
        if (status != "updated" or not registered or externally_stopped_seen
                or registered.get("controlSocketPath") != observed_sock_path):
            raise RuntimeError("Control socket registration lost manifest or run fence")

    def _on_thread_started(
        tid: str, child_pid: Optional[int], control_sock_path: Optional[Path]
    ) -> None:
        nonlocal observed_child_pid, observed_child_start_time, observed_thread_id, externally_stopped_seen
        ts = now_iso()
        c_start = (observed_child_start_time if observed_child_pid == child_pid
                   else _get_pid_start_time(child_pid))
        if tid:
            observed_thread_id = tid
        if child_pid is not None:
            observed_child_pid = child_pid
            observed_child_start_time = c_start

        def _apply_thread(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            nonlocal externally_stopped_seen
            if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                externally_stopped_seen = True
                return None
            if tid and not disk.get("childThreadId"):
                disk["childThreadId"] = tid
                disk["takeoverCommand"] = build_takeover_command(tid)
            if child_pid is not None:
                disk["childPid"] = child_pid
                disk["childPidStartTime"] = c_start
            if disk.get("state") in PROTECTED_EXTERNAL_STATES:
                externally_stopped_seen = True
                disk["phase"] = None
                return disk
            if control_sock_path is not None:
                disk["controlSocketPath"] = str(control_sock_path)
                if observed_sock_stat is not None and not disk.get("controlSocketStat"):
                    disk["controlSocketStat"] = dict(observed_sock_stat)
            disk["state"] = "running"
            disk["lastEventAt"] = ts
            return disk

        status, _ = _manifest_transaction(delegations_dir, job_id, _apply_thread)
        if status != "updated" or externally_stopped_seen:
            raise RuntimeError("Thread registration lost manifest or run fence")
        if uses_repo_lock and (child_pid is not None or tid):
            if not update_repo_lock_pids(
                delegations_dir,
                repo_root,
                job_id,
                supervisor_pid=sup_pid,
                supervisor_pid_start_time=sup_start_time,
                child_pid=child_pid,
                child_pid_start_time=c_start,
                expected_round=round_num,
                expected_run_id=run_id,
                child_thread_id=tid or None,
            ):
                raise RuntimeError("Thread registration lost checkout")

    def _send_turn_start_under_lock(
        tid: str,
        pre_turn_ids: Optional[Sequence[str]],
        send_fn: Callable[[], None],
    ) -> None:
        """Atomically check active/fence/lock, persist uncertain submit state, and write turn/start bytes under manifest lock."""
        nonlocal observed_thread_id, observed_pre_submit_turn_ids
        nonlocal turn_submitting_flag, remote_confirmed_terminal, remote_submit_uncertain
        nonlocal externally_stopped_seen
        ts = now_iso()
        pre_list: Optional[List[str]] = (
            [str(x).strip() for x in pre_turn_ids if isinstance(x, str) and x.strip()]
            if pre_turn_ids is not None
            else None
        )
        mpath = manifest_path_for(delegations_dir, job_id)
        with _spawn_guard(delegations_dir, repo_root, job_id):
            disk = read_json_file(mpath)
            if (
                disk is None
                or sigterm_received.is_set()
                or externally_stopped_seen
                or not _manifest_matches_fence(disk, job_id, round_num, run_id)
                or disk.get("state") in PROTECTED_EXTERNAL_STATES
                or disk.get("state") not in ACTIVE_STATES
            ):
                if (
                    disk is None
                    or not _manifest_matches_fence(disk, job_id, round_num, run_id)
                    or disk.get("state") in PROTECTED_EXTERNAL_STATES
                ):
                    externally_stopped_seen = True
                raise app_server_backend.AppServerTurnStartAbortedError(
                    "Manifest fence or active state lost before sending turn/start"
                )
            _bind_round_checkout(cmd_spec, disk, round_num)
            if uses_repo_lock and not _verify_repo_lock_owned(
                delegations_dir,
                repo_root,
                job_id,
                expected_round=round_num,
                expected_run_id=run_id,
            ):
                cmd_spec["checkoutOwnershipLost"] = True
                raise RuntimeError("Repo lock ownership lost before sending turn/start")

            if tid:
                disk["childThreadId"] = tid
                if not disk.get("takeoverCommand"):
                    disk["takeoverCommand"] = build_takeover_command(tid)
            disk["activeTurnId"] = None
            disk["lastTurnId"] = None
            disk["lastTurnRunId"] = None
            disk["preSubmitTurnIds"] = pre_list
            if is_unix_transport:
                disk["remoteTurnConfirmedTerminal"] = False
                disk["remoteTurnSubmitUncertain"] = True
            disk["lastEventAt"] = ts
            atomic_write_json(mpath, disk)

            if uses_repo_lock:
                lock_ok = update_repo_lock_pids(
                    delegations_dir,
                    repo_root,
                    job_id,
                    expected_round=round_num,
                    expected_run_id=run_id,
                    child_thread_id=tid or None,
                    clear_turn_ids=True,
                    remote_turn_confirmed_terminal=(False if is_unix_transport else None),
                    remote_turn_submit_uncertain=(True if is_unix_transport else None),
                    pre_submit_turn_ids=(
                        list(pre_list)
                        if (is_unix_transport and pre_list is not None)
                        else None
                    ),
                )
                if not lock_ok:
                    cmd_spec["checkoutOwnershipLost"] = True
                    if is_unix_transport:
                        disk["remoteTurnConfirmedTerminal"] = True
                        disk["remoteTurnSubmitUncertain"] = False
                        atomic_write_json(mpath, disk)
                    raise RuntimeError("Repo lock ownership lost before sending turn/start")

            if tid:
                observed_thread_id = tid
            observed_pre_submit_turn_ids = (
                list(pre_list) if pre_list is not None else None
            )
            turn_submitting_flag = True
            if is_unix_transport:
                remote_confirmed_terminal = False
                remote_submit_uncertain = True

            # Write turn/start request bytes onto transport while still holding manifest lock;
            # lock is released immediately before waiting for the JSON-RPC response.
            send_fn()

    def _on_turn_submit_rejected(_exc: Exception) -> None:
        """Server explicitly rejected turn/start with JSON-RPC error -> clear uncertain state."""
        nonlocal turn_submitting_flag, remote_confirmed_terminal, remote_submit_uncertain
        turn_submitting_flag = False
        remote_submit_uncertain = False
        remote_confirmed_terminal = True
        if not is_unix_transport:
            return

        def _clear_rejected(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                return None
            if _current_run_turn_id(disk, run_id) is not None:
                return None
            disk["remoteTurnSubmitUncertain"] = False
            disk["remoteTurnConfirmedTerminal"] = True
            return disk

        update_manifest_locked(delegations_dir, job_id, _clear_rejected)
        if uses_repo_lock:
            update_repo_lock_pids(
                delegations_dir,
                repo_root,
                job_id,
                expected_round=round_num,
                expected_run_id=run_id,
                remote_turn_confirmed_terminal=True,
                remote_turn_submit_uncertain=False,
            )

    def _history_delivered() -> None:
        def confirm(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                return None
            disk.update(handoffDeliveryState="delivered", injectUncertain=False)
            return disk

        if _manifest_transaction(delegations_dir, job_id, confirm)[0] != "updated":
            raise RuntimeError("Handoff lost run fence")

    def _on_turn_started(turn_id: str) -> None:
        nonlocal observed_turn_id, turn_started_flag, remote_confirmed_terminal, remote_submit_uncertain
        ts = now_iso()
        observed_turn_id = turn_id
        turn_started_flag = True
        remote_submit_uncertain = False
        if is_unix_transport:
            remote_confirmed_terminal = False

        def register(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            if (not _manifest_matches_fence(disk, job_id, round_num, run_id)
                    or disk.get("state") not in ACTIVE_STATES or externally_stopped_seen
                    or not observed_sock_path or disk.get("controlSocketPath") != observed_sock_path):
                return None
            if _checkout(disk) != repo_root or disk.get("mode", mode) != mode:
                raise RuntimeError("Turn registration checkout or mode changed")
            disk.update(activeTurnId=turn_id, lastTurnId=turn_id, lastTurnRunId=run_id,
                        state="running", lastEventAt=ts)
            if is_unix_transport:
                disk.update(remoteTurnConfirmedTerminal=False, remoteTurnSubmitUncertain=False)
            if uses_repo_lock:
                if not update_repo_lock_pids(
                    delegations_dir, repo_root, job_id, expected_round=round_num,
                    expected_run_id=run_id, active_turn_id=turn_id,
                    last_turn_id=turn_id, last_turn_run_id=run_id,
                    remote_turn_confirmed_terminal=False if is_unix_transport else None,
                    remote_turn_submit_uncertain=False if is_unix_transport else None,
                ):
                    raise RuntimeError("Turn registration lost checkout")
            elif mode == "readonly":
                state = workspace.inspect_checkout_state(delegations_dir, repo_root)
                reader = state.readers.get(job_id) if state else None
                if not reader or reader.run_id != run_id or not sup_start_time:
                    raise RuntimeError("Turn registration lost reader")
                workspace.register_checkout_reader(
                    delegations_dir, repo_root,
                    ReaderHolder(job_id, run_id, sup_pid, sup_start_time, reader.acquired_at),
                )
            if kind == "handoff":
                disk.update(handoffDeliveryState="delivered", injectUncertain=False)
            return disk

        with workspace.checkout_flock(delegations_dir, repo_root):
            status, _ = _manifest_transaction(delegations_dir, job_id, register)
            if status != "updated":
                raise RuntimeError(f"Turn registration failed: {status}")

    def _on_progress(
        last_tool: Optional[str],
        phase: str,
        token_usage: Optional[Dict[str, Any]],
    ) -> None:
        nonlocal last_progress_flush_m, last_flushed_phase, last_flushed_usage
        now_m = time.monotonic()
        with progress_lock:
            phase_changed = phase != last_flushed_phase
            if not phase_changed and token_usage == last_flushed_usage and (now_m - last_progress_flush_m) < 0.2:
                return
            last_progress_flush_m = now_m
            last_flushed_phase = phase
            last_flushed_usage = token_usage

        ts = now_iso()

        def _apply_progress(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                return None
            if disk.get("state") in PROTECTED_EXTERNAL_STATES:
                return None
            if last_tool is not None:
                disk["lastTool"] = last_tool
            if phase:
                disk["phase"] = phase
            if token_usage is not None:
                disk["tokenUsage"] = token_usage
                disk.update(app_server_backend.compute_context_telemetry(
                    token_usage, baseline_token_usage=baseline, is_fresh_thread=kind in ("start", "handoff"),
                    is_fork=kind == "fork",
                ))
            disk["compactionCount"] = compactions
            _recommend_handoff(disk)
            disk["lastEventAt"] = ts
            if disk.get("state") == "starting":
                disk["state"] = "running"
            return disk

        update_manifest_locked(delegations_dir, job_id, _apply_progress)

    def _is_externally_stopped() -> bool:
        if sigterm_received.is_set() or externally_stopped_seen:
            return True
        disk = read_json_file(manifest_path_for(delegations_dir, job_id))
        if disk is None:
            # Manifest disappeared mid-run: stop child cleanly!
            return True
        if not _manifest_matches_fence(disk, job_id, round_num, run_id):
            return True
        return disk.get("state") in PROTECTED_EXTERNAL_STATES

    compactions = 0

    def _on_compaction(count: int) -> None:
        nonlocal compactions, last_progress_flush_m
        if count != compactions:
            compactions = count
            last_progress_flush_m = 0.0

    round_cfg = app_server_backend.AppServerRoundConfig(
        codex_bin=codex_bin,
        job_id=job_id,
        job_dir=job_dir,
        round_num=round_num,
        cwd=work_dir,
        prompt_text=prompt_text,
        mode=mode,
        run_id=run_id,
        thread_id=resume_thread_id,
        model=model_arg,
        effort=effort_arg,
        service_tier=service_tier_arg,
        images=images,
        output_schema=build_wire_output_schema(version=2, strip_constraints=True),
        disabled_plugin_ids=disabled_plugins,
        developer_instructions=build_protocol_contract("app_server_developer", kind),
        baseline_token_usage=baseline,
        session_op="handoff_inject" if kind == "handoff" else kind,
        handoff_inject_items=cmd_spec.get("handoffInjectItems"),
        handoff_inline_fallback_text=cmd_spec.get("handoffInlineFallbackText"),
        fork_source_thread_id=cmd_spec.get("forkedFromThreadId"),
        fork_last_turn_id=cmd_spec.get("forkedFromTurnId"),
        listen_url=listen_url,
        result_file=result_file,
        round_events_file=events_file,
        master_events_file=master_events_file,
        stream_file=stream_file,
        stderr_file=stderr_file,
    )

    try:
        round_res = app_server_backend.run_app_server_round(
            round_cfg,
            spawn_under_lock=_spawn_under_lock,
            on_thread_started=_on_thread_started,
            send_turn_start_under_lock=_send_turn_start_under_lock,
            on_turn_submit_rejected=_on_turn_submit_rejected,
            on_turn_started=_on_turn_started,
            on_history_delivered=_history_delivered,
            on_progress=_on_progress,
            on_control_socket_ready=_on_control_socket_started,
            on_compaction=_on_compaction,
            is_externally_stopped=_is_externally_stopped,
        )

        if round_res.thread_id:
            observed_thread_id = round_res.thread_id
        if round_res.turn_id:
            observed_turn_id = round_res.turn_id
        if round_res.pre_submit_turn_ids is not None:
            observed_pre_submit_turn_ids = list(round_res.pre_submit_turn_ids)
        if round_res.control_socket_stat is not None:
            observed_sock_stat = dict(round_res.control_socket_stat)
        if round_res.control_socket_path is not None and observed_sock_path is None:
            observed_sock_path = str(round_res.control_socket_path)

        if is_unix_transport:
            remote_submit_uncertain = (
                bool(round_res.turn_submit_uncertain) and observed_turn_id is None
            )
            remote_confirmed_terminal = (
                bool(round_res.turn_confirmed_terminal)
                and not bool(round_res.protocol_error)
                and not remote_submit_uncertain
            )
            if not remote_confirmed_terminal and observed_thread_id:
                probe = app_server_backend.probe_unix_turn_status(
                    listen_url,
                    observed_thread_id,
                    turn_id=observed_turn_id,
                    timeout=3.0,
                    pre_submit_turn_ids=observed_pre_submit_turn_ids,
                    submit_uncertain=remote_submit_uncertain,
                )
                if probe.get("ok") and probe.get("terminal") is True:
                    remote_confirmed_terminal = True
                    remote_submit_uncertain = False
        else:
            remote_confirmed_terminal = True
            remote_submit_uncertain = False

        stdio_exit_ok = (listen_url != "stdio://") or (round_res.exit_code == 0)
        round_succeeded = bool(
            round_res.ok
            and stdio_exit_ok
            and round_res.turn_confirmed_terminal
            and not round_res.protocol_error
        )

        valid_result = False
        parsed_result: Optional[Dict[str, Any]] = None
        result_err: Optional[str] = None

        if round_succeeded:
            valid_result, parsed_result, result_err = load_and_validate_result_file(result_file)
            if not valid_result and round_res.final_message:
                try:
                    candidate = json.loads(round_res.final_message)
                    ok_cand, parsed_cand, cand_err = validate_result_payload(candidate, schema_version=2)
                    if ok_cand and parsed_cand is not None:
                        valid_result, parsed_result, result_err = True, parsed_cand, None
                    elif cand_err and result_err:
                        result_err = f"{result_err}; fallback final_message invalid: {cand_err}"
                except ValueError as exc:
                    if result_err:
                        result_err = f"{result_err}; fallback final_message not valid JSON: {exc}"

        final_ts = now_iso()
        timings_dict: Dict[str, Optional[str]] = dict(round_res.timings)
        timings_dict["finalizedAt"] = final_ts
        commit_fenced_out = False
        sock_to_unlink_final: Optional[Tuple[Optional[str], Any]] = None

        def _finalize(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            nonlocal commit_fenced_out, sock_to_unlink_final
            if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                commit_fenced_out = True
                return None

            if round_res.thread_id and not disk.get("childThreadId"):
                disk["childThreadId"] = round_res.thread_id
                disk["takeoverCommand"] = build_takeover_command(round_res.thread_id)
            if observed_turn_id:
                disk["lastTurnId"] = observed_turn_id
                disk["lastTurnRunId"] = run_id
            else:
                disk["lastTurnId"] = None
                disk["lastTurnRunId"] = None
            if round_res.last_tool is not None:
                disk["lastTool"] = round_res.last_tool
            if round_res.token_usage is not None:
                disk["tokenUsage"] = round_res.token_usage
            disk.update(
                roundTokenUsage=round_res.round_token_usage,
                contextWindowFillPct=round_res.context_window_fill_pct,
                lastInputFillPct=round_res.last_input_fill_pct,
                compactionCount=round_res.compaction_count,
                steerReceipts=round_res.steer_receipts,
                preSubmitTurnIds=observed_pre_submit_turn_ids,
            )
            _recommend_handoff(disk)
            if kind == "handoff":
                delivery = round_res.handoff_delivery_state or "failed"
                disk.update(handoffDeliveryState=delivery, injectUncertain=delivery != "delivered")
                disk["handoffDelivery"] = ("inject_uncertain" if round_res.inject_uncertain else
                                           "inline_fallback" if round_res.inject_fallback_used else
                                           "inject_items" if delivery == "delivered" else None)
            if kind == "fork" and round_res.forked_last_turn_id:
                disk["forkedFromTurnId"] = round_res.forked_last_turn_id
            if is_unix_transport:
                disk["remoteTurnConfirmedTerminal"] = remote_confirmed_terminal
                disk["remoteTurnSubmitUncertain"] = (
                    False if remote_confirmed_terminal else remote_submit_uncertain
                )
                if remote_confirmed_terminal:
                    disk["activeTurnId"] = None
                elif observed_turn_id:
                    disk["activeTurnId"] = observed_turn_id
                else:
                    disk["activeTurnId"] = None
            else:
                disk["activeTurnId"] = None
            if disk.get("controlSocketPath") and disk.get("controlSocketStat"):
                sock_to_unlink_final = (
                    str(disk["controlSocketPath"]),
                    disk["controlSocketStat"],
                )
            elif observed_sock_path and observed_sock_stat:
                sock_to_unlink_final = (observed_sock_path, observed_sock_stat)
            disk["controlSocketPath"] = None
            disk["controlSocketStat"] = None
            disk["phase"] = None
            disk["timings"] = dict(timings_dict)

            # CRITICAL RACE GUARD: NEVER overwrite human_takeover or cancelled,
            # and NEVER publish latest_result_file when externally stopped!
            if disk.get("state") in PROTECTED_EXTERNAL_STATES:
                if not disk.get("endedAt"):
                    disk["endedAt"] = final_ts
                return disk

            if round_succeeded and valid_result and parsed_result is not None:
                _publish_result(disk, result_file, parsed_result)
                r_status = parsed_result["status"]
                disk["state"] = r_status
                disk["resultPath"] = str(result_file)
                disk["committedResultRunId"] = run_id
                disk["changedFiles"] = _merge_changed_files(
                    disk.get("changedFiles"),
                    parsed_result.get("files_changed"),
                    work_dir=str(disk.get("workDir") or work_dir),
                    repo_root=str(disk.get("repoRoot") or repo_root),
                )
                if r_status in ("blocked", "failed"):
                    disk["errorSummary"] = (
                        parsed_result.get("blocker_reason")
                        or parsed_result.get("summary")
                        or round_res.error_message
                        or f"Codex reported status '{r_status}'"
                    )
                else:
                    disk["errorSummary"] = None
            else:
                disk["state"] = "failed"
                disk["committedResultRunId"] = None
                tail_err = _read_tail_error(stderr_file)
                if round_res.turn_status == "interrupted":
                    disk["errorSummary"] = (
                        round_res.error_message
                        or tail_err
                        or "App-server turn was interrupted"
                    )
                elif round_res.turn_status == "stopped":
                    disk["errorSummary"] = (
                        round_res.error_message
                        or tail_err
                        or "App-server turn stopped unexpectedly"
                    )
                elif not round_succeeded:
                    disk["errorSummary"] = (
                        round_res.error_message
                        or tail_err
                        or f"App-server turn failed (status={round_res.turn_status}, exitCode={round_res.exit_code})"
                    )
                else:
                    disk["errorSummary"] = (
                        result_err
                        or tail_err
                        or "App-server turn completed without valid result.json"
                    )

            disk["endedAt"] = final_ts
            disk["lastEventAt"] = final_ts
            return disk

        update_manifest_locked(delegations_dir, job_id, _finalize)
        if not commit_fenced_out and sock_to_unlink_final is not None:
            _try_unlink_control_socket(
                delegations_dir,
                job_id,
                sock_to_unlink_final[0],
                sock_to_unlink_final[1],
                run_id=run_id,
            )
        if not commit_fenced_out:
            try:
                atomic_write_json(
                    timings_file,
                    {
                        "jobId": job_id,
                        "round": round_num,
                        "runId": run_id,
                        "backend": "app-server",
                        "exitCode": round_res.exit_code,
                        "turnStatus": round_res.turn_status,
                        "turnConfirmedTerminal": remote_confirmed_terminal,
                        "steerCount": round_res.steer_count,
                        **timings_dict,
                    },
                )
            except OSError:
                pass
        finalized = True
        return 1 if spawn_lock_lost else 0
    except Exception as exc:
        if is_unix_transport and (turn_submitting_flag or turn_started_flag):
            remote_confirmed_terminal = False
        if not finalized:
            err_msg = _truncate(f"Supervisor unexpected error: {exc}", 240)
            err_ts = now_iso()
            sock_to_unlink_err: Optional[Tuple[Optional[str], Any]] = None

            def _fail_unexpected(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                nonlocal sock_to_unlink_err
                if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                    return None
                disk["phase"] = None
                if is_unix_transport and not remote_confirmed_terminal:
                    disk["remoteTurnConfirmedTerminal"] = False
                    disk["remoteTurnSubmitUncertain"] = (
                        remote_submit_uncertain and observed_turn_id is None
                    )
                    if observed_pre_submit_turn_ids is not None:
                        disk["preSubmitTurnIds"] = list(observed_pre_submit_turn_ids)
                    elif "preSubmitTurnIds" not in disk:
                        disk["preSubmitTurnIds"] = None
                else:
                    disk["activeTurnId"] = None
                if disk.get("controlSocketPath") and disk.get("controlSocketStat"):
                    sock_to_unlink_err = (
                        str(disk["controlSocketPath"]),
                        disk["controlSocketStat"],
                    )
                elif observed_sock_path and observed_sock_stat:
                    sock_to_unlink_err = (observed_sock_path, observed_sock_stat)
                disk["controlSocketPath"] = None
                disk["controlSocketStat"] = None
                if disk.get("state") in PROTECTED_EXTERNAL_STATES:
                    if not disk.get("endedAt"):
                        disk["endedAt"] = err_ts
                    return disk
                disk["state"] = "failed"
                disk["committedResultRunId"] = None
                disk["endedAt"] = err_ts
                disk["lastEventAt"] = err_ts
                if not disk.get("errorSummary"):
                    disk["errorSummary"] = err_msg
                return disk

            try:
                update_manifest_locked(delegations_dir, job_id, _fail_unexpected)
            except Exception:
                pass
            if sock_to_unlink_err is not None:
                _try_unlink_control_socket(
                    delegations_dir,
                    job_id,
                    sock_to_unlink_err[0],
                    sock_to_unlink_err[1],
                    run_id=run_id,
                )
        return 1
    finally:
        if uses_repo_lock and not spawn_lock_lost and is_unix_transport and not remote_confirmed_terminal:
            try:
                update_repo_lock_pids(
                    delegations_dir,
                    repo_root,
                    job_id,
                    expected_round=round_num,
                    expected_run_id=run_id,
                    child_thread_id=observed_thread_id,
                    active_turn_id=observed_turn_id,
                    last_turn_id=observed_turn_id,
                    last_turn_run_id=(run_id if observed_turn_id else None),
                    clear_turn_ids=(observed_turn_id is None),
                    remote_turn_confirmed_terminal=False,
                    remote_turn_submit_uncertain=(
                        remote_submit_uncertain and observed_turn_id is None
                    ),
                    pre_submit_turn_ids=(
                        list(observed_pre_submit_turn_ids)
                        if observed_pre_submit_turn_ids is not None
                        else None
                    ),
                )
            except Exception:
                pass


def run_supervisor(
    delegations_dir: Path,
    job_id: str,
    round_num: int,
    cmd_json_path: Path,
    expected_run_id: Optional[str] = None,
) -> int:
    cmd_spec = read_json_file(cmd_json_path)
    if not cmd_spec:
        return 1

    backend = cmd_spec.get("backend", LEGACY_MANIFEST_BACKEND)
    run = expected_run_id or cmd_spec.get("runId")
    runner = _run_app_server_supervisor if backend == "app-server" else _run_exec_supervisor
    return runner(delegations_dir, job_id, round_num, cmd_spec, run)


def _finish_supervisor_checkout(root: Path, job: str, number: int, run: Optional[str],
                                spec: Dict[str, Any]) -> None:
    """Fence release against takeover, cancellation, late cwd discovery and a newer run."""
    path = manifest_path_for(root, job)
    snapshot = read_json_file(path) or spec
    if (snapshot.get("backend", "exec") == "exec" and snapshot.get("isWorktree")
            and not snapshot.get("managedWorktree") and not snapshot.get("checkoutRealpath")):
        return  # No occupancy was registered before exec worktree discovery.
    checkout = _checkout(snapshot)
    if not checkout:
        return
    with workspace.checkout_flock(root, checkout):
        result = read_json_typed(path)
        if result.status not in ("missing", "valid"):
            return
        m = result.data
        if m is not None:
            if (not _manifest_matches_fence(m, job, number, run) or _checkout(m) != checkout
                    or m.get("takeoverPending") or m.get("state") in ACTIVE_STATES):
                return
        if m is None and _is_unix_app_server(spec.get("backend"), spec.get("appServerUrl")):
            # Missing manifest cannot certify remote termination. Reclamation probes the holder.
            return
        m = m or spec
        unix = _is_unix_app_server(m.get("backend"), m.get("appServerUrl"))
        evidence = _stop_evidence(
            not workspace.process_group_live(m, child_only=True) and not _is_pid_alive_or_unknown(m.get("childPid"), m.get("childPidStartTime")),
            unix, m.get("remoteTurnConfirmedTerminal") is not False and not m.get("remoteTurnSubmitUncertain"),
            _has_pending_stop(m),
        )
        if workspace.can_release_checkout_writer(evidence):
            _release_occupancy(root, checkout, job, m.get("mode"), number, run)


@_with_checkout_finalization
def _run_exec_supervisor(delegations_dir: Path, job_id: str, round_num: int,
                         cmd_spec: Dict[str, Any], expected_run_id: Optional[str]) -> int:
    job_dir = job_dir_for(delegations_dir, job_id)
    argv: List[str] = cmd_spec["argv"]
    cwd: str = cmd_spec["cwd"]
    prompt_file = Path(cmd_spec["promptFile"])
    result_file = Path(cmd_spec["resultFile"])
    events_file = Path(cmd_spec["eventsFile"])
    master_events_file = job_dir / "events.jsonl"
    stderr_file = Path(cmd_spec["stderrFile"])
    timings_file = Path(
        cmd_spec.get("timingsFile") or (job_dir / f"round-{round_num}-timings.json")
    )
    repo_root = cmd_spec.get("checkoutRealpath") or cmd_spec["repoRoot"]
    is_worktree: bool = bool(cmd_spec.get("isWorktree"))
    managed_worktree: bool = bool(cmd_spec.get("managedWorktree"))
    mode: str = str(cmd_spec.get("mode") or "yolo")
    run_id: Optional[str] = (
        expected_run_id if expected_run_id is not None else cmd_spec.get("runId")
    )

    timings: Dict[str, Optional[str]] = {
        "spawnedAt": None,
        "firstEventAt": None,
        "turnCompletedAt": None,
        "stdoutEofAt": None,
        "processExitedAt": None,
        "finalizedAt": None,
    }

    child_proc: Optional[subprocess.Popen[str]] = None
    sigterm_received = threading.Event()

    def _handle_sigterm(signum: int, _frame: Any) -> None:
        sigterm_received.set()
        if child_proc is not None and child_proc.poll() is None:
            try:
                workspace.signal_owned_child(child_proc, signal.SIGTERM)
            except OSError:
                pass

    signal.signal(signal.SIGTERM, _handle_sigterm)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    # Check whether manifest is missing, already superseded, or no longer active before spawn
    initial_manifest = read_json_file(manifest_path_for(delegations_dir, job_id))
    if initial_manifest is None:
        return 1
    if not _manifest_matches_fence(initial_manifest, job_id, round_num, run_id):
        return 0
    if not cmd_spec.get("mode") and initial_manifest.get("mode"):
        mode = str(initial_manifest.get("mode"))
    # Only initial exec --worktree discovery has no checkout until rollout.
    uses_repo_lock = mode != "readonly" and bool(cmd_spec.get("checkoutRealpath"))
    if initial_manifest.get("managedWorktree"):
        managed_worktree = True
    if initial_manifest.get("state") not in ACTIVE_STATES:
        return 0

    if managed_worktree:
        wt_ok, wt_reason = app_server_backend.validate_managed_worktree_path(
            cmd_spec["repoRoot"], delegations_dir, job_id, cwd,
            repo_common_dir=cmd_spec.get("repoCommonDir") or initial_manifest.get("repoCommonDir"),
        )
        if not wt_ok:
            fail_ts = now_iso()

            def _fail_wt_exec(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                    return None
                if disk.get("state") not in ACTIVE_STATES:
                    return None
                disk["state"] = "failed"
                disk["phase"] = None
                disk["committedResultRunId"] = None
                disk["endedAt"] = fail_ts
                disk["lastEventAt"] = fail_ts
                disk["errorSummary"] = f"invalid_managed_worktree: {wt_reason}"
                return disk

            update_manifest_locked(delegations_dir, job_id, _fail_wt_exec)
            return 1

    # Atomically verify active manifest + fence and record supervisorPid BEFORE spawning child,
    # then verify repo lock ownership BEFORE spawning child so a late supervisor never spawns
    # after losing its manifest or repo lock.
    sup_pid = os.getpid()
    sup_start_time = _get_pid_start_time(sup_pid)
    pre_fenced_out = False
    pre_externally_stopped = False
    pre_inactive = False

    def _mark_exec_sup_started(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        nonlocal pre_fenced_out, pre_externally_stopped, pre_inactive
        if not _manifest_matches_fence(disk, job_id, round_num, run_id):
            pre_fenced_out = True
            return None
        if disk.get("state") in PROTECTED_EXTERNAL_STATES:
            pre_externally_stopped = True
            disk["supervisorPid"] = sup_pid
            disk["supervisorPidStartTime"] = sup_start_time
            disk["phase"] = None
            return disk
        if disk.get("state") not in ACTIVE_STATES:
            pre_inactive = True
            return None
        disk["supervisorPid"] = sup_pid
        disk["supervisorPidStartTime"] = sup_start_time
        return disk

    pre_marked = update_manifest_locked(delegations_dir, job_id, _mark_exec_sup_started)
    if pre_marked is None:
        return 1
    if pre_fenced_out or pre_inactive:
        return 0
    if pre_externally_stopped:
        return 0

    if uses_repo_lock:
        lock_ok = update_repo_lock_pids(
            delegations_dir,
            repo_root,
            job_id,
            supervisor_pid=sup_pid,
            supervisor_pid_start_time=sup_start_time,
            expected_round=round_num,
            expected_run_id=run_id,
        )
        if not lock_ok:
            cmd_spec["checkoutOwnershipLost"] = True
            fail_ts = now_iso()

            def _fail_exec_lost_lock(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                    return None
                if disk.get("state") not in ACTIVE_STATES:
                    return None
                disk["state"] = "failed"
                disk["phase"] = None
                disk["committedResultRunId"] = None
                disk["endedAt"] = fail_ts
                disk["lastEventAt"] = fail_ts
                disk["errorSummary"] = "Repo lock ownership lost before spawning codex"
                return disk

            update_manifest_locked(delegations_dir, job_id, _fail_exec_lost_lock)
            return 1

    prompt_fh = None
    stderr_fh = None
    try:
        prompt_fh = prompt_file.open("rb")
        stderr_fh = stderr_file.open("ab")
    except OSError as exc:
        if prompt_fh is not None:
            prompt_fh.close()
        if stderr_fh is not None:
            stderr_fh.close()

        def _fail_open(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                return None
            if disk.get("state") in PROTECTED_EXTERNAL_STATES:
                return None
            disk["state"] = "failed"
            disk["phase"] = None
            disk["committedResultRunId"] = None
            disk["endedAt"] = now_iso()
            disk["lastEventAt"] = disk["endedAt"]
            disk["errorSummary"] = f"Supervisor failed to open I/O files: {exc}"
            return disk

        update_manifest_locked(delegations_dir, job_id, _fail_open)
        return 1

    # Execute pre-spawn active/fence/lock check, subprocess.Popen, and childPid +
    # repo-lock registration atomically inside ONE SINGLE manifest flock critical
    # section so a concurrent cancel/takeover NEVER sees a window where the child
    # was spawned without childPid persisted!
    mpath = manifest_path_for(delegations_dir, job_id)
    child_proc: Optional[subprocess.Popen[str]] = None
    c_pid: Optional[int] = None
    c_start_time: Optional[str] = None
    abort_rc: Optional[int] = None

    with _spawn_guard(delegations_dir, repo_root, job_id):
        pre_spawn_disk = read_json_file(mpath)
        if (
            pre_spawn_disk is None
            or sigterm_received.is_set()
            or not _manifest_matches_fence(pre_spawn_disk, job_id, round_num, run_id)
            or pre_spawn_disk.get("state") in PROTECTED_EXTERNAL_STATES
            or pre_spawn_disk.get("state") not in ACTIVE_STATES
        ):
            abort_rc = 1 if pre_spawn_disk is None else 0
        elif uses_repo_lock and not _verify_repo_lock_owned(
            delegations_dir,
            repo_root,
            job_id,
            expected_round=round_num,
            expected_run_id=run_id,
        ):
            cmd_spec["checkoutOwnershipLost"] = True
            fail_ts = now_iso()
            pre_spawn_disk["state"] = "failed"
            pre_spawn_disk["phase"] = None
            pre_spawn_disk["committedResultRunId"] = None
            pre_spawn_disk["endedAt"] = fail_ts
            pre_spawn_disk["lastEventAt"] = fail_ts
            pre_spawn_disk["errorSummary"] = "Repo lock ownership lost before spawning codex"
            _record_round(delegations_dir, pre_spawn_disk)
            atomic_write_json(mpath, pre_spawn_disk)
            abort_rc = 1
        else:
            try:
                child_proc = _spawn_child(mpath, pre_spawn_disk, lambda: subprocess.Popen(
                    argv,
                    cwd=cwd,
                    env=build_child_codex_env(),
                    start_new_session=True,
                    stdin=prompt_fh,
                    stdout=subprocess.PIPE,
                    stderr=stderr_fh,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                ))
            except OSError as exc:
                fail_ts = now_iso()
                pre_spawn_disk["state"] = "failed"
                pre_spawn_disk["phase"] = None
                pre_spawn_disk["committedResultRunId"] = None
                pre_spawn_disk["endedAt"] = fail_ts
                pre_spawn_disk["lastEventAt"] = fail_ts
                pre_spawn_disk["errorSummary"] = f"Failed to spawn codex: {exc}"
                _record_round(delegations_dir, pre_spawn_disk)
                atomic_write_json(mpath, pre_spawn_disk)
                abort_rc = 1
            except BaseException:
                prompt_fh.close()
                stderr_fh.close()
                raise
            else:
                try:
                    timings["spawnedAt"] = now_iso()
                    c_pid = child_proc.pid
                    c_start_time = _get_pid_start_time(c_pid)
                    pre_spawn_disk["supervisorPid"] = sup_pid
                    pre_spawn_disk["supervisorPidStartTime"] = sup_start_time
                    pre_spawn_disk["childPid"] = c_pid
                    pre_spawn_disk["childPgid"] = c_pid
                    pre_spawn_disk["childPidStartTime"] = c_start_time
                    pre_spawn_disk["timings"] = dict(timings)
                    pre_spawn_disk["state"] = "running"
                    pre_spawn_disk["phase"] = None
                    pre_spawn_disk["lastEventAt"] = timings["spawnedAt"]
                    atomic_write_json(mpath, pre_spawn_disk)
                    if uses_repo_lock:
                        lock_ok = update_repo_lock_pids(
                            delegations_dir,
                            repo_root,
                            job_id,
                            supervisor_pid=sup_pid,
                            supervisor_pid_start_time=sup_start_time,
                            child_pid=c_pid,
                            child_pid_start_time=c_start_time,
                            expected_round=round_num,
                            expected_run_id=run_id,
                        )
                        if not lock_ok:
                            cmd_spec["checkoutOwnershipLost"] = True
                            reaped = _reap_unregistered_child_proc(
                                child_proc, expected_start_time=c_start_time
                            )
                            if child_proc is not None and child_proc.stdout is not None:
                                try:
                                    child_proc.stdout.close()
                                except OSError:
                                    pass
                            if reaped:
                                child_proc = None
                                c_pid = None
                                c_start_time = None
                                pre_spawn_disk.update(childPid=None, childPidStartTime=None)
                                pre_spawn_disk.pop("childPgid", None)
                            fail_ts = now_iso()
                            pre_spawn_disk["state"] = "failed"
                            pre_spawn_disk["phase"] = None
                            pre_spawn_disk["committedResultRunId"] = None
                            pre_spawn_disk["endedAt"] = fail_ts
                            pre_spawn_disk["lastEventAt"] = fail_ts
                            pre_spawn_disk["errorSummary"] = (
                                "Repo lock ownership lost while registering codex childPid"
                            )
                            try:
                                _record_round(delegations_dir, pre_spawn_disk)
                                atomic_write_json(mpath, pre_spawn_disk)
                            except OSError:
                                pass
                            abort_rc = 1
                except Exception:
                    reaped = _reap_unregistered_child_proc(
                        child_proc, expected_start_time=c_start_time
                    )
                    if child_proc is not None and child_proc.stdout is not None:
                        try:
                            child_proc.stdout.close()
                        except OSError:
                            pass
                    if reaped:
                        child_proc = None
                        c_pid = None
                        c_start_time = None
                        _forget_reaped_child(mpath, pre_spawn_disk)
                    try:
                        prompt_fh.close()
                    except OSError:
                        pass
                    try:
                        stderr_fh.close()
                    except OSError:
                        pass
                    raise

    if abort_rc is not None:
        prompt_fh.close()
        stderr_fh.close()
        return abort_rc

    assert child_proc is not None and c_pid is not None
    # Child owns inherited FDs now
    prompt_fh.close()

    finalized = False
    watchdog_stop = threading.Event()
    watchdog_thread: Optional[threading.Thread] = None

    try:
        if sigterm_received.is_set():
            stopped_sig = terminate_pid_gracefully(
                c_pid,
                first_sig=signal.SIGINT,
                wait_seconds=1.0,
                fallback_sig=signal.SIGTERM,
                fallback_wait=1.0,
                force_sig=signal.SIGKILL,
                force_wait=0.5,
                expected_start_time=c_start_time,
            )
            if stopped_sig:
                try:
                    child_proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
            if child_proc.poll() is None:
                _reap_unregistered_child_proc(
                    child_proc, expected_start_time=c_start_time
                )
            timings["processExitedAt"] = now_iso()
            timings["finalizedAt"] = timings["processExitedAt"]
            try:
                atomic_write_json(
                    timings_file,
                    {
                        "jobId": job_id,
                        "round": round_num,
                        "runId": run_id,
                        "exitCode": child_proc.returncode,
                        **timings,
                    },
                )
            except OSError:
                pass
            finalized = True
            return 0

        manifest_disappeared = threading.Event()
        mpath = manifest_path_for(delegations_dir, job_id)

        def _manifest_watchdog() -> None:
            while not watchdog_stop.wait(0.2):
                if child_proc.poll() is not None:
                    return
                if not mpath.exists():
                    manifest_disappeared.set()
                    stopped_wd = terminate_pid_gracefully(
                        c_pid,
                        first_sig=signal.SIGTERM,
                        wait_seconds=1.0,
                        fallback_sig=signal.SIGKILL,
                        fallback_wait=0.5,
                        expected_start_time=c_start_time,
                    )
                    if not stopped_wd and child_proc.poll() is None:
                        try:
                            workspace.signal_owned_child(child_proc, signal.SIGTERM, c_start_time)
                            child_proc.wait(timeout=1.0)
                        except Exception:
                            pass
                        if child_proc.poll() is None:
                            try:
                                workspace.signal_owned_child(child_proc, signal.SIGKILL, c_start_time)
                                child_proc.wait(timeout=1.0)
                            except Exception:
                                pass
                    return

        watchdog_thread = threading.Thread(
            target=_manifest_watchdog, name="agy2codex-manifest-watchdog", daemon=True
        )
        watchdog_thread.start()

        last_flush_monotonic = 0.0
        last_discover_monotonic = 0.0
        discover_attempts = 0
        allow_full_workdir_scan = round_num > 1
        last_tool: Optional[str] = None
        seen_thread_id: Optional[str] = None
        discovered_work_dir: Optional[str] = None
        stream_error: Optional[str] = None
        last_agent_message_text: Optional[str] = None
        turn_failed = False
        current_phase: Optional[str] = None
        dirty_tool = False

        def _maybe_discover_workdir(force: bool = False) -> bool:
            nonlocal discovered_work_dir, last_discover_monotonic, discover_attempts
            if managed_worktree or discovered_work_dir is not None or not seen_thread_id:
                return False
            now_m = time.monotonic()
            if not force:
                if discover_attempts >= WORKDIR_DISCOVERY_MAX_ATTEMPTS:
                    return False
                if (
                    last_discover_monotonic > 0.0
                    and (now_m - last_discover_monotonic) < WORKDIR_DISCOVERY_MIN_INTERVAL
                ):
                    return False
            last_discover_monotonic = now_m
            discover_attempts += 1
            found = discover_codex_session_cwd(
                seen_thread_id, allow_full_scan=allow_full_workdir_scan
            )
            if found:
                if is_worktree:
                    synced = _set_session_workdir(delegations_dir, job_id, initial_manifest, found)
                    if not synced.get("checkoutRealpath"):
                        return False
                    cmd_spec["checkoutRealpath"] = synced["checkoutRealpath"]
                    found = synced["workDir"]
                discovered_work_dir = found
                return True
            return False

        def _flush_progress(force: bool = False) -> None:
            nonlocal last_flush_monotonic, dirty_tool
            now_m = time.monotonic()
            if not force and (now_m - last_flush_monotonic) < 1.0:
                return
            _maybe_discover_workdir()
            ts = now_iso()
            tid_snap = seen_thread_id
            wd_snap = discovered_work_dir
            tool_snap = last_tool
            phase_snap = current_phase
            timings_snap = dict(timings)

            def _apply(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                    return None
                changed = False
                if tid_snap and not disk.get("childThreadId"):
                    disk["childThreadId"] = tid_snap
                    disk["takeoverCommand"] = build_takeover_command(tid_snap)
                    changed = True
                if wd_snap and not is_worktree and disk.get("workDir") != wd_snap:
                    disk["workDir"] = wd_snap
                    changed = True
                if disk.get("state") in PROTECTED_EXTERNAL_STATES:
                    # Preserve external human_takeover / cancelled state unconditionally
                    return disk if changed else None
                if tool_snap is not None:
                    disk["lastTool"] = tool_snap
                if phase_snap is not None:
                    disk["phase"] = phase_snap
                disk["timings"] = timings_snap
                disk["lastEventAt"] = ts
                if disk.get("state") == "starting":
                    disk["state"] = "running"
                return disk

            update_manifest_locked(delegations_dir, job_id, _apply)
            last_flush_monotonic = now_m
            dirty_tool = False

        assert child_proc.stdout is not None
        with events_file.open("a", encoding="utf-8") as round_ev_fh, master_events_file.open(
            "a", encoding="utf-8"
        ) as master_ev_fh:
            for raw_line in child_proc.stdout:
                round_ev_fh.write(raw_line)
                round_ev_fh.flush()
                master_ev_fh.write(raw_line)
                master_ev_fh.flush()

                line = raw_line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue

                if timings["firstEventAt"] is None:
                    timings["firstEventAt"] = now_iso()

                tid = extract_thread_id_from_event(event)
                immediate = False
                if tid and tid != seen_thread_id:
                    seen_thread_id = tid
                    immediate = True
                if seen_thread_id and discovered_work_dir is None and _maybe_discover_workdir():
                    immediate = True

                tool = extract_last_tool_from_event(event)
                if tool is not None:
                    last_tool = tool
                    dirty_tool = True

                err = extract_error_from_event(event)
                if err:
                    stream_error = err

                etype = event.get("type")
                if etype == "turn.failed":
                    turn_failed = True
                elif etype == "turn.completed":
                    if timings["turnCompletedAt"] is None:
                        timings["turnCompletedAt"] = now_iso()
                    # Keep state == "running" and publish additive phase="finalizing";
                    # continue draining stdout to EOF and wait for child exit before finalizing.
                    current_phase = "finalizing"
                    immediate = True
                elif etype == "item.completed":
                    item = event.get("item")
                    if isinstance(item, dict) and item.get("type") == "agent_message":
                        txt = item.get("text")
                        if isinstance(txt, str) and txt.strip():
                            last_agent_message_text = txt.strip()

                if immediate:
                    _flush_progress(force=True)
                elif dirty_tool:
                    _flush_progress(force=False)

        timings["stdoutEofAt"] = now_iso()
        exit_code = child_proc.wait()
        timings["processExitedAt"] = now_iso()
        stderr_fh.close()

        # Post-exit result resolution: never pre-write -o or latest_result_file before exit
        # and before verifying fence + PROTECTED_EXTERNAL_STATES under manifest lock.
        valid_result = False
        parsed_result: Optional[Dict[str, Any]] = None
        result_err: Optional[str] = None

        if exit_code == 0 and not turn_failed:
            valid_result, parsed_result, result_err = load_and_validate_result_file(result_file)
            if not valid_result and last_agent_message_text:
                try:
                    candidate = json.loads(last_agent_message_text)
                    ok_cand, parsed_cand, cand_err = validate_result_payload(candidate, schema_version=2)
                    if ok_cand and parsed_cand is not None:
                        valid_result, parsed_result, result_err = True, parsed_cand, None
                    elif cand_err and result_err:
                        result_err = f"{result_err}; fallback agent_message invalid: {cand_err}"
                except ValueError as exc:
                    if result_err:
                        result_err = f"{result_err}; fallback agent_message not valid JSON: {exc}"

        _maybe_discover_workdir(force=True)
        if (is_worktree and not cmd_spec.get("checkoutRealpath")
                and (read_json_file(mpath) or {}).get("state") in ACTIVE_STATES):
            raise workspace.CheckoutStateError("No verified session checkout")
        final_ts = now_iso()
        timings["finalizedAt"] = final_ts
        commit_fenced_out = False

        def _finalize(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            nonlocal commit_fenced_out
            if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                commit_fenced_out = True
                return None

            if seen_thread_id and not disk.get("childThreadId"):
                disk["childThreadId"] = seen_thread_id
                disk["takeoverCommand"] = build_takeover_command(seen_thread_id)
            if discovered_work_dir and not is_worktree and disk.get("workDir") != discovered_work_dir:
                disk["workDir"] = discovered_work_dir
            if last_tool is not None:
                disk["lastTool"] = last_tool
            disk["timings"] = dict(timings)
            disk["phase"] = None

            # CRITICAL RACE GUARD: NEVER overwrite human_takeover or cancelled,
            # and NEVER publish latest_result_file when externally stopped!
            if disk.get("state") in PROTECTED_EXTERNAL_STATES:
                if not disk.get("endedAt"):
                    disk["endedAt"] = final_ts
                return disk

            if disk.get("handoffDelivery") == "inline_exec" and round_num == 1:
                delivered = bool(timings["turnCompletedAt"] or valid_result)
                disk.update(handoffDeliveryState="delivered" if delivered else "uncertain",
                            injectUncertain=not delivered)

            if valid_result and parsed_result is not None and exit_code == 0 and not turn_failed and not manifest_disappeared.is_set():
                _publish_result(disk, result_file, parsed_result)
                r_status = parsed_result["status"]
                disk["state"] = r_status
                disk["resultPath"] = str(result_file)
                disk["committedResultRunId"] = run_id
                disk["changedFiles"] = _merge_changed_files(
                    disk.get("changedFiles"),
                    parsed_result.get("files_changed"),
                    work_dir=str(disk.get("workDir") or cwd),
                    repo_root=str(disk.get("repoRoot") or repo_root),
                )
                if r_status in ("blocked", "failed"):
                    disk["errorSummary"] = (
                        parsed_result.get("blocker_reason")
                        or parsed_result.get("summary")
                        or stream_error
                        or f"Codex reported status '{r_status}'"
                    )
                else:
                    disk["errorSummary"] = None
            else:
                disk["state"] = "failed"
                disk["committedResultRunId"] = None
                if exit_code < 0:
                    sig_num = -exit_code
                    disk["errorSummary"] = (
                        stream_error
                        or f"Codex terminated by signal {sig_num}"
                    )
                elif turn_failed:
                    tail_err = _read_tail_error(stderr_file)
                    disk["errorSummary"] = (
                        stream_error
                        or tail_err
                        or "Codex reported turn.failed"
                    )
                elif exit_code != 0:
                    tail_err = _read_tail_error(stderr_file)
                    disk["errorSummary"] = (
                        stream_error
                        or tail_err
                        or f"Codex exited with non-zero code {exit_code}"
                    )
                else:
                    tail_err = _read_tail_error(stderr_file)
                    disk["errorSummary"] = (
                        stream_error
                        or tail_err
                        or result_err
                        or "Codex exited without valid result.json"
                    )

            disk["endedAt"] = final_ts
            disk["lastEventAt"] = final_ts
            return disk

        update_manifest_locked(delegations_dir, job_id, _finalize)
        if not commit_fenced_out:
            try:
                atomic_write_json(
                    timings_file,
                    {
                        "jobId": job_id,
                        "round": round_num,
                        "runId": run_id,
                        "exitCode": exit_code,
                        **timings,
                    },
                )
            except OSError:
                pass
        finalized = True
        return 0
    except Exception as exc:
        if child_proc is not None and child_proc.poll() is None:
            _reap_unregistered_child_proc(
                child_proc, expected_start_time=c_start_time
            )
        if not finalized:
            err_msg = _truncate(f"Supervisor unexpected error: {exc}", 240)
            err_ts = now_iso()
            timings["finalizedAt"] = err_ts

            def _fail_unexpected(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                    return None
                disk["phase"] = None
                disk["timings"] = dict(timings)
                if disk.get("state") in PROTECTED_EXTERNAL_STATES:
                    if not disk.get("endedAt"):
                        disk["endedAt"] = err_ts
                    return disk
                disk["state"] = "failed"
                disk["committedResultRunId"] = None
                disk["endedAt"] = err_ts
                disk["lastEventAt"] = err_ts
                if not disk.get("errorSummary"):
                    disk["errorSummary"] = err_msg
                return disk

            try:
                update_manifest_locked(delegations_dir, job_id, _fail_unexpected)
            except Exception:
                pass
            try:
                atomic_write_json(
                    timings_file,
                    {
                        "jobId": job_id,
                        "round": round_num,
                        "runId": run_id,
                        "exitCode": child_proc.returncode if child_proc is not None else None,
                        **timings,
                    },
                )
            except OSError:
                pass
        return 1
    finally:
        watchdog_stop.set()
        if watchdog_thread is not None and watchdog_thread.is_alive():
            watchdog_thread.join(timeout=1.0)
        if child_proc is not None and child_proc.poll() is None:
            reaped = _reap_unregistered_child_proc(
                child_proc, expected_start_time=c_start_time
            )
            cmd_spec["childStillRunning"] = (not reaped) or (
                child_proc.poll() is None and _is_pid_alive_or_unknown(child_proc.pid, c_start_time)
            )
        if child_proc is not None and child_proc.stdout is not None:
            try:
                child_proc.stdout.close()
            except OSError:
                pass
        try:
            stderr_fh.close()
        except OSError:
            pass


def spawn_detached_supervisor(
    root: Path, job: str, number: int, launch: Tuple[List[str], Any],
) -> int:
    argv, log = launch
    proc = subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=log, start_new_session=True, close_fds=True,
    )
    return proc.pid


# ---------------------------------------------------------------------------
# Helpers for CLI commands
# ---------------------------------------------------------------------------


class _Request:
    def __init__(self, request_id: str):
        self.store = ReceiptStore(get_delegations_dir())
        self.id = request_id
        self.phase = "pre_spawn"
        self.response: Optional[Dict[str, Any]] = None


_request: ContextVar[Optional[_Request]] = ContextVar("request", default=None)


def _dispatched(job: str, number: int, run: str, turn: Optional[str] = None) -> None:
    request = _request.get()
    if request:
        request.store.mark_dispatched(request.id, job_id=job, round_num=number, run_id=run, turn_id=turn)
        request.phase = "dispatched"


def _dispatch_supervisor(root: Path, job: str, number: int, run: str, cmd: Path) -> int:
    """Prepare all I/O before the receipt crosses the Popen boundary."""
    directory = job_dir_for(root, job)
    directory.mkdir(parents=True, exist_ok=True)
    argv = [
        sys.executable, str(Path(__file__).resolve()), "_supervise",
        "--delegations-dir", str(root), "--job-id", job, "--round", str(number),
        "--cmd-json", str(cmd), "--run-id", run,
    ]
    request = _request.get()
    with (directory / "supervisor.log").open("ab") as log:
        launch = (argv, log)
        _dispatched(job, number, run)
        if request:
            request.phase = "dispatched_uncertain"
        pid = spawn_detached_supervisor(root, job, number, launch)
        if request:
            request.phase = "dispatched"
    return pid


def _freeze_images(args: argparse.Namespace) -> Tuple[Tuple[str, bytes], ...]:
    if not hasattr(args, "_frozen_images"):
        paths = _validate_images(getattr(args, "image", None))
        args._frozen_images = tuple((Path(p).suffix, Path(p).read_bytes()) for p in paths)
    return args._frozen_images


def _freeze_inputs(args: argparse.Namespace) -> None:
    _freeze_images(args)
    source = getattr(args, "spec", None) or getattr(args, "message_file", None)
    args._frozen_text = Path(source).expanduser().read_bytes() if source else None


def _attachment_paths(args: argparse.Namespace, directory: Path, prefix: str) -> List[str]:
    paths = []
    for i, (suffix, data) in enumerate(args._frozen_images):
        path = directory / f"{prefix}-image-{i}{suffix}"
        with path.open("xb") as fh:
            os.fchmod(fh.fileno(), 0o400)
            fh.write(data)
        paths.append(str(path))
    return paths


def _request_intent(args: argparse.Namespace) -> str:
    _freeze_inputs(args)
    params = {k: v for k, v in vars(args).items()
              if not k.startswith("_") and k not in ("func", "subcommand", "start_wait", "image")}
    params["images"] = [data for _, data in args._frozen_images]
    params["disabled_plugin_ids"] = params.pop("disable_plugin", None)
    if params.get("spec"):
        name = "spec_file" if args.subcommand == "start" else "message_file"
        if params.get(name):
            raise ValueError("Cannot combine --message-file and --spec")
        params[name] = params.pop("spec")
    if params.get("message_file") and params.get("message") is not None:
        # Inline and file messages are concatenated. Hash both components.
        params["spec_file"] = params.pop("message_file")
    for key in ("spec_file", "message_file"):
        if params.get(key):
            params[key] = args._frozen_text
    if args.subcommand == "start":
        params["prompt_text"] = params.pop("prompt", None)
    fast, slow = params.pop("fast", False), params.pop("no_fast", False)
    if fast or slow:
        if (fast and slow) or params.get("service_tier"):
            raise ValueError("Choose one service tier")
        params["service_tier"] = "priority" if fast else "default"
    return compute_request_payload_hash(args.subcommand, params)


def _invoke(args: argparse.Namespace) -> int:
    request_id = getattr(args, "request_id", None)
    if request_id is None or getattr(args, "dry_run", False):
        return args.func(args)
    request = _Request(request_id)
    decision = request.store.begin_or_replay(request_id, args.subcommand, _request_intent(args))
    if decision.kind == "replay_completed":
        _emit_json(decision.response)
        return decision.exit_code
    if decision.kind != "execute_new":
        return _error_json(decision.kind, decision.error or decision.kind,
                           jobId=decision.job_id, phase=decision.phase)
    token = _request.set(request)
    try:
        code = args.func(args)
    finally:
        _request.reset(token)
        if request.phase == "pre_spawn":
            request.store.abort_pre_spawn(request.id)
    if request.response is None:
        raise ReceiptError("Missing command response")
    if request.phase == "dispatched":
        request.store.complete_receipt(
            request.id, exit_code=code, response=request.response,
            turn_id=request.response.get("turnId") or request.response.get("activeTurnId"),
        )
    _emit_json(request.response)
    return code


def _emit_json(data: Any, stream: Any = None) -> None:
    request = _request.get()
    if request is not None and stream is None:
        request.response = data
        return
    out = stream or sys.stdout
    out.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    out.flush()


def _error_json(code: str, message: str, exit_code: int = 1, **extra: Any) -> int:
    payload: Dict[str, Any] = {"ok": False, "error": code, "message": message}
    payload.update(extra)
    _emit_json(payload)
    return exit_code


def _derive_title(explicit_title: Optional[str], text: str) -> str:
    if explicit_title and explicit_title.strip():
        return _truncate(explicit_title.strip(), 80)
    for line in text.splitlines():
        cleaned = line.strip().lstrip("#").strip()
        if cleaned:
            return _truncate(cleaned, 72)
    return "Codex delegation task"


def _ensure_schema_in_job_dir(job_dir: Path) -> Path:
    target = job_dir / "result.schema.json"
    if RESULT_SCHEMA_SOURCE.is_file():
        atomic_write_text(target, RESULT_SCHEMA_SOURCE.read_text(encoding="utf-8"))
    else:
        atomic_write_json(target, RESULT_SCHEMA_V2)
    wire = job_dir / "result.wire.schema.json"
    atomic_write_json(wire, build_wire_output_schema(version=2, strip_constraints=True))
    return wire


def _validate_images(images: Optional[Sequence[str]]) -> List[str]:
    resolved: List[str] = []
    for raw in images or []:
        p = Path(os.path.expanduser(raw)).resolve()
        if not p.is_file():
            raise ValueError(f"Image file not found: {raw}")
        resolved.append(str(p))
    return resolved


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def cmd_models(args: argparse.Namespace) -> int:
    info = load_models_info()
    if args.json:
        payload = {
            "codexBin": info["codexBin"],
            "codexHome": info["codexHome"],
            "defaultBackend": info["defaultBackend"],
            "supportedBackends": info["supportedBackends"],
            "defaultModel": info["defaultModel"],
            "codexConfigModel": info["codexConfigModel"],
            "defaultEffort": info["defaultEffort"],
            "codexConfigEffort": info["codexConfigEffort"],
            "defaultEffortSource": info["defaultEffortSource"],
            "defaultEffortOverride": info["defaultEffortOverride"],
            "defaultServiceTier": info["defaultServiceTier"],
            "codexConfigServiceTier": info["codexConfigServiceTier"],
            "aliases": info["aliases"],
            "models": info["visibleModels"],
        }
        _emit_json(payload)
        return 0

    effort_suffix = ""
    if info["defaultEffortOverride"]:
        effort_suffix = (
            f" (source: {info['defaultEffortSource']}, "
            f"override: {info['defaultEffortOverride']})"
        )
    elif info["defaultEffortSource"]:
        effort_suffix = f" (source: {info['defaultEffortSource']})"

    print(f"Codex binary        : {info['codexBin'] or '(not found)'}")
    print(
        f"Default backend     : {info['defaultBackend']} "
        f"(supported: {', '.join(info['supportedBackends'])})"
    )
    print(f"Default model       : {info['defaultModel'] or '(unset)'}")
    print(f"Codex config model  : {info['codexConfigModel'] or '(unset)'}")
    print(f"Default effort      : {info['defaultEffort'] or '(unset)'}{effort_suffix}")
    if info["defaultEffortOverride"]:
        print(f"Codex config effort : {info['codexConfigEffort'] or '(unset)'}")
    print(f"Default service tier: {info['defaultServiceTier'] or '(unset)'}")
    print(f"Codex config tier   : {info['codexConfigServiceTier'] or '(unset)'}")
    print("")
    print("Short aliases (newest visible):")
    if info["aliases"]:
        for alias, slug in info["aliases"].items():
            print(f"  {alias:<8} -> {slug}")
    else:
        print("  (none)")
    print("")
    print("Visible models:")
    for m in info["visibleModels"]:
        efforts = ", ".join(m["supportedReasoningLevels"]) or "(unknown)"
        marker = " *default*" if m["slug"] == info["defaultModel"] else ""
        print(f"  {m['slug']:<18} ({m['displayName']}){marker}")
        print(f"    efforts: {efforts}")
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    data = context.read_job_view(
        get_delegations_dir(), args.job_id, round_num=args.round, from_round=args.from_round,
        view=args.view, item=args.item, cmd_tail=args.cmd_tail, max_bytes=args.max_bytes,
    )
    if args.json:
        _emit_json(data)
    else:
        print(f"{data['jobId']} · {data['backend']} · {args.view}")
        key = {"summary": "rounds", "diff": "diffs", "result": "results"}.get(args.view, args.view)
        for row in data[key]:
            print(row["pointer"], row.get("summary") or json.dumps(row, ensure_ascii=False))
        if data.get("truncated"):
            print("Some items were omitted or shortened.")
    return 0


def cmd_derive(args: argparse.Namespace) -> int:
    source = _job_snapshot(get_delegations_dir(), args.source_job_id)
    args = argparse.Namespace(**vars(args))
    args.mode = args.mode or source.get("mode")
    if args.mode not in SUPPORTED_MODES:
        return _error_json("invalid_mode", "Source mode unknown. Specify --mode.")
    args.repo = getattr(args, "repo", None) or source.get("workDir") or source.get("repoRoot")
    if not args.repo:
        return _error_json("invalid_repo", "Missing source checkout")
    if args.subcommand == "fork":
        thread = source.get("childThreadId")
        if source.get("backend") != "app-server" or not isinstance(thread, str) or not thread.strip():
            return _error_json("unsupported_fork", "Fork requires an app-server source thread.")
        args.backend = "app-server"
        inherited = validate_app_server_url(source.get("appServerUrl")) or "stdio://"
        target = (validate_app_server_url(args.app_server_url) or "stdio://"
                  if args.app_server_url is not None else inherited)
        if target != inherited or source.get("codexHome") != os.path.realpath(str(get_codex_home())):
            return _error_json("storage_mismatch", "Fork requires the same codexHome and appServerUrl.")
        args.app_server_url = target
    args.prompt = args.message
    args.spec = args.spec or args.message_file
    return _start(args, source)


def cmd_start(args: argparse.Namespace) -> int:
    return _start(args, None)


def _start(args: argparse.Namespace, source: Optional[Dict[str, Any]]) -> int:
    kind = args.subcommand if source else "start"
    preview = getattr(args, "dry_run", False)
    try:
        backend = resolve_backend(getattr(args, "backend", None), strict=True)
    except ValueError as exc:
        return _error_json("invalid_argument", str(exc))

    raw_app_server_url = getattr(args, "app_server_url", None)
    raw_disable_plugins = getattr(args, "disable_plugin", None)

    if backend == "exec":
        if raw_app_server_url is not None:
            return _error_json(
                "unsupported_option",
                "--app-server-url is only supported with --backend app-server.",
                exit_code=2,
            )
        if raw_disable_plugins is not None:
            return _error_json(
                "unsupported_option",
                "--disable-plugin is only supported with --backend app-server.",
                exit_code=2,
            )

    try:
        validated_url = validate_app_server_url(raw_app_server_url)
    except ValueError as exc:
        return _error_json("invalid_argument", str(exc), exit_code=2)

    disabled_plugins: Optional[List[str]]
    if raw_disable_plugins is None:
        disabled_plugins = None
    else:
        try:
            disabled_plugins = normalize_disabled_plugins(raw_disable_plugins, strict=True)
        except ValueError as exc:
            return _error_json("invalid_arguments", str(exc), exit_code=2)

    try:
        start_wait_sec = _validate_finite_float("--start-wait", args.start_wait, min_value=0.0)
    except ValueError as exc:
        return _error_json("invalid_argument", str(exc), exit_code=2)

    custom_app_server_url: Optional[str] = (
        validated_url if (validated_url and validated_url != "stdio://") else None
    )
    needs_codex_bin = not (
        backend == "app-server"
        and custom_app_server_url is not None
        and custom_app_server_url.startswith("unix://")
    )
    codex_bin = resolve_codex_bin()
    if needs_codex_bin and not codex_bin and not preview:
        return _error_json(
            "codex_not_found",
            "Could not find codex binary via $CODEX_BIN, PATH, or ChatGPT.app fallback.",
        )

    work_dir_path = Path(os.path.expanduser(args.repo)).resolve()
    if not work_dir_path.is_dir():
        return _error_json("invalid_repo", f"Directory does not exist: {args.repo}")
    work_dir = str(work_dir_path)

    spec_chunks: List[str] = []
    if args.spec:
        sp = Path(os.path.expanduser(args.spec))
        spec_text, spec_err = read_text_file_safe(
            sp, label="Spec file", not_found_code="spec_not_found", frozen=getattr(args, "_frozen_text", None)
        )
        if spec_err is not None or spec_text is None:
            err_code, err_msg = spec_err or ("file_read_error", f"Could not read spec file: {args.spec}")
            return _error_json(err_code, err_msg)
        spec_chunks.append(spec_text.strip())
    if args.prompt:
        spec_chunks.append(args.prompt.strip())
    if not any(spec_chunks):
        return _error_json("missing_prompt", "Either --spec or --prompt is required.")
    user_prompt = "\n\n".join(c for c in spec_chunks if c)

    try:
        images = _freeze_images(args)
        model_res = resolve_model_and_effort(args.model, args.effort)
        tier_res = resolve_service_tier(
            args.service_tier,
            fast=bool(args.fast),
            no_fast=bool(args.no_fast),
        )
    except ValueError as exc:
        return _error_json("invalid_argument", str(exc))

    is_git, repo_root, base_commit = detect_git_info(work_dir)
    repo_common_dir = detect_git_common_dir(work_dir, repo_root)
    if args.worktree and not is_git:
        return _error_json(
            "worktree_requires_git",
            f"--worktree requires a Git repository, but '{work_dir}' is not in a Git repo.",
        )

    delegations_dir = get_delegations_dir()
    parent_id, root_id = resolve_parent_lineage(args.parent, args.root_parent)

    ts_slug = now_utc().strftime("%Y%m%d-%H%M%S")
    job_id = f"cdx-{ts_slug}-{uuid.uuid4().hex[:6]}"
    job_dir = job_dir_for(delegations_dir, job_id)
    mpath = manifest_path_for(delegations_dir, job_id)
    round_num = 1
    run_id = generate_run_id(round_num)
    managed_worktree = False

    if args.worktree and not is_valid_git_commit(base_commit):
        return _error_json("unborn_head", "--worktree requires a committed Git HEAD")
    foreign = workspace.detect_managed_worktree_owner(delegations_dir, work_dir)
    allow_foreign = getattr(args, "allow_foreign_worktree", False)
    if args.worktree:
        rc, listing = run_git(work_dir, ["worktree", "list", "--porcelain", "-z"])
        primary = listing.split("\0", 1)[0]
        if rc or not primary.startswith("worktree "):
            return _error_json("invalid_repo", "Cannot resolve primary Git checkout")
        repo_root = os.path.realpath(primary[len("worktree "):])
        if (not os.path.isdir(repo_root) or detect_git_common_dir(repo_root) != repo_common_dir
                or workspace.detect_managed_worktree_owner(delegations_dir, repo_root)):
            return _error_json("invalid_repo", "Cannot verify primary Git checkout")
    if foreign and not args.worktree and args.mode != "readonly" and not allow_foreign:
        return _error_json("foreign_managed_worktree", "Specify --allow-foreign-worktree to write here.",
                           exit_code=2, blockingJobId=foreign)
    branch = _checkout_branch(work_dir) if is_git else None
    base_dirty = bool(is_git and run_git(work_dir, ["status", "--porcelain"])[1])
    target_path = str(delegations_dir / "worktrees" / job_id) if args.worktree else work_dir
    scope = dict(
        target_mode=args.mode, target_repo_identity=repo_common_dir,
        target_branch_or_worktree={"branch": None if args.worktree else branch, "workDir": repo_root},
        target_session_scope=root_id or parent_id,
    )
    metadata = {}
    command_options = {"roundKind": kind}
    full_prompt = _prompt_with_contract(user_prompt, backend, kind)
    if source:
        metadata["sourceBaseCommit"] = source.get("baseCommit")
    if kind == "handoff":
        model = load_models_info()["allModels"].get(model_res["effectiveModel"], {})
        window = model.get("contextWindow")
        cutoff = min(args.from_round or source.get("round", 1), source.get("round", 1))
        if args.from_round is not None and args.from_round < 1:
            raise ValueError("--from-round must be positive")
        bundle = context.build_handoff_bundle(
            delegations_dir, args.source_job_id, full_prompt, images=images, from_round=cutoff,
            model_context_window=window if type(window) is int and window > 0 else None,
            max_handoff_tokens=args.max_handoff_tokens, max_handoff_bytes=args.max_handoff_bytes,
            cmd_tail=args.cmd_tail, pitfalls_mode=args.include_pitfalls, **scope,
        )
        metadata.update(handoffFromJobId=args.source_job_id, handoffFromRound=cutoff,
                        handoffStats=bundle.stats.to_dict(), injectUncertain=True, handoffDeliveryState="pending",
                        handoffDelivery="inline_exec" if backend == "exec" else None)
        if preview:
            _emit_json({**bundle.to_dry_run_dict(), **metadata, "dryRun": True,
                        "backend": backend, "mode": args.mode, "baseCommit": base_commit,
                        "baseDirty": base_dirty, "model": model_res["effectiveModel"]})
            return 0
        if backend == "exec":
            full_prompt = bundle.to_inline_prompt_prefix() + full_prompt
        else:
            command_options.update(handoffInjectItems=bundle.to_inject_items(),
                                   handoffInlineFallbackText=bundle.to_inline_prompt_prefix())
    elif kind == "fork":
        metadata.update(forkedFromJobId=args.source_job_id, forkedFromThreadId=source["childThreadId"],
                        forkedFromTurnId=args.at_turn)
        command_options.update(metadata)
    else:
        pitfalls = context.collect_opt_in_pitfalls(
            delegations_dir, mode=getattr(args, "include_pitfalls", "off"), **scope,
        )
        if pitfalls.rendered_text:
            full_prompt = pitfalls.rendered_text + "\n\n" + full_prompt

    delegations_dir.mkdir(parents=True, exist_ok=True)
    checkout = (target_path if backend == "app-server" else None) if args.worktree else repo_root
    uses_repo_lock = bool(checkout and args.mode != "readonly")
    if checkout:
        if uses_repo_lock:
            acquire_repo_lock(delegations_dir, checkout, job_id, round_num=round_num, run_id=run_id,
                              backend=backend, app_server_url=custom_app_server_url,
                              allow_foreign_worktree=allow_foreign)
        else:
            _register_reader(delegations_dir, checkout, job_id, run_id)


    manifest_written = False
    spawned = False
    sup_pid: Optional[int] = None
    manifest: Dict[str, Any] = {}
    worktree_create_error: Optional[str] = None
    try:
        # Hold per-job manifest flock from managed worktree creation through initial manifest
        # persistence (and pre-manifest rollback) so concurrent untargeted `cleanup --force-worktree`
        # orphan sweeps serialize cleanly and can never delete a brand-new worktree mid-start.
        with _spawn_guard(delegations_dir, checkout, job_id):
            if backend == "app-server" and args.worktree:
                try:
                    wt_path = app_server_backend.create_managed_worktree(
                        repo_root, delegations_dir, job_id, ref=base_commit
                    )
                except (app_server_backend.WorktreeError, ValueError) as exc:
                    worktree_create_error = str(exc)
                else:
                    work_dir = str(wt_path)
                    managed_worktree = True
                    valid_git, verified_root, head = detect_git_info(work_dir)
                    if not valid_git or head != base_commit or verified_root != checkout:
                        raise ValueError("Managed worktree root or HEAD differs from requested checkout")
                    checkout = verified_root
            elif not os.path.isdir(work_dir):
                raise ValueError("Checkout disappeared before launch")

            if worktree_create_error is None:
                try:
                    job_dir.mkdir(parents=True, exist_ok=True)
                    images = _attachment_paths(args, job_dir, "round-1")
                    schema_path = _ensure_schema_in_job_dir(job_dir)
                    prompt_file = job_dir / f"round-{round_num}-prompt.md"
                    result_file = job_dir / f"round-{round_num}-result.json"
                    events_file = job_dir / f"round-{round_num}-events.jsonl"
                    stream_file = job_dir / "stream.jsonl"
                    stderr_file = job_dir / f"round-{round_num}-stderr.log"
                    timings_file = job_dir / f"round-{round_num}-timings.json"
                    cmd_json_path = job_dir / f"round-{round_num}-cmd.json"

                    atomic_write_text(job_dir / "round-1-goal.md", user_prompt)
                    atomic_write_text(prompt_file, full_prompt)

                    argv: List[str] = []
                    if backend == "exec":
                        assert codex_bin is not None
                        argv = build_codex_exec_cmd(
                            codex_bin=codex_bin,
                            work_dir=work_dir,
                            mode=args.mode,
                            schema_path=schema_path,
                            result_path=result_file,
                            cli_model=model_res["cliModel"],
                            cli_effort=model_res["cliEffort"],
                            worktree=bool(args.worktree),
                            is_git_repo=is_git,
                            images=images,
                            cli_service_tier=tier_res["cliServiceTier"],
                        )

                    atomic_write_json(
                        cmd_json_path,
                        {
                            **command_options,
                            "checkoutRealpath": checkout,
                            "backend": backend,
                            "argv": argv,
                            "codexBin": codex_bin,
                            "appServerUrl": custom_app_server_url or "stdio://",
                            "disabledPluginIds": disabled_plugins,
                            "cwd": work_dir,
                            "workDir": work_dir,
                            "model": model_res["cliModel"],
                            "effort": model_res["cliEffort"],
                            "serviceTier": tier_res["cliServiceTier"],
                            "mode": args.mode,
                            "promptFile": str(prompt_file),
                            "resultFile": str(result_file),
                            "eventsFile": str(events_file),
                            "streamFile": str(stream_file),
                            "stderrFile": str(stderr_file),
                            "schemaFile": str(schema_path),
                            "timingsFile": str(timings_file),
                            "images": list(images),
                            "resumeThreadId": None,
                            "repoRoot": repo_root,
                            "repoCommonDir": repo_common_dir,
                            "isWorktree": bool(args.worktree),
                            "managedWorktree": managed_worktree,
                            "isResume": False,
                            "round": round_num,
                            "runId": run_id,
                        },
                    )

                    started_iso = now_iso()
                    launcher_pid = os.getpid()
                    launcher_start_time = _get_pid_start_time(launcher_pid)
                    manifest = {
                        "schemaVersion": SCHEMA_VERSION,
                        "harness": HARNESS_NAME,
                        "backend": backend,
                        "appServerUrl": custom_app_server_url,
                        "disabledPluginIds": disabled_plugins,
                        "activeTurnId": None,
                        "lastTurnId": None,
                        "lastTurnRunId": None,
                        "remoteTurnConfirmedTerminal": None,
                        "remoteTurnSubmitUncertain": False,
                        "preSubmitTurnIds": None,
                        "stopPending": False,
                        "stopPendingRunId": None,
                        "controlSocketPath": None,
                        "controlSocketStat": None,
                        "jobId": job_id,
                        "parentConversationId": parent_id,
                        "rootConversationId": root_id,
                        "parentAppDataDir": str(get_app_data_dir()),
                        "parentSource": "antigravity",
                        "childSource": "codex",
                        "childThreadId": None,
                        "childPid": None,
                        "childPidStartTime": None,
                        "supervisorPid": None,
                        "supervisorPidStartTime": None,
                        "launcherPid": launcher_pid,
                        "launcherPidStartTime": launcher_start_time,
                        "repoRoot": repo_root,
                        "repoCommonDir": repo_common_dir,
                        "workDir": work_dir,
                        "isWorktree": bool(args.worktree),
                        "managedWorktree": managed_worktree,
                        "baseCommit": base_commit,
                        "changedFiles": None,
                        "title": _derive_title(args.title, user_prompt),
                        "hasUserGoal": True,
                        "model": model_res["effectiveModel"],
                        "effort": model_res["effectiveEffort"],
                        "serviceTier": tier_res["effectiveServiceTier"],
                        "explicitModel": model_res["cliModel"],
                        "explicitEffort": model_res["cliEffort"],
                        "explicitServiceTier": tier_res["cliServiceTier"],
                        "mode": args.mode,
                        "round": round_num,
                        "runId": run_id,
                        "committedResultRunId": None,
                        "maxRounds": args.max_rounds,
                        "state": "starting",
                        "phase": None,
                        "timings": None,
                        "tokenUsage": None,
                        "lastTool": None,
                        "lastEventAt": started_iso,
                        "startedAt": started_iso,
                        "endedAt": None,
                        "errorSummary": None,
                        "takeoverCommand": None,
                        "jobDir": str(job_dir),
                        "resultPath": str(result_file),
                        "checkoutRealpath": checkout,
                        "allowForeignWorktree": allow_foreign,
                        "baseDirty": base_dirty,
                        "branch": None if args.worktree else branch or None,
                        "roundDiffStat": None,
                        "resultSchemaVersion": 2,
                        "committedResultSha256": None,
                        "committedRounds": {},
                        "codexHome": os.path.realpath(str(get_codex_home())),
                        "roundTokenUsage": None,
                        "contextWindowFillPct": None,
                        "lastInputFillPct": None,
                        "compactionCount": 0,
                        "handoffRecommended": False,
                        "steerReceipts": [],
                        **metadata,
                    }
                    atomic_write_json(mpath, manifest)
                    manifest_written = True
                except Exception:
                    if managed_worktree and not manifest_written:
                        try:
                            app_server_backend.remove_managed_worktree(
                                repo_root, delegations_dir, job_id, work_dir, force=False, prune_repo=False
                            )
                        except Exception:
                            pass
                        managed_worktree = False
                    raise

        if worktree_create_error is not None:
            _release_occupancy(delegations_dir, checkout, job_id, args.mode, round_num, run_id)
            return _error_json("worktree_failed", worktree_create_error)

        pre_sup_disk = read_manifest_locked(delegations_dir, job_id)
        if (
            pre_sup_disk is None
            or not _manifest_matches_fence(pre_sup_disk, job_id, round_num, run_id)
            or pre_sup_disk.get("state") != "starting"
        ):
            latest = pre_sup_disk or manifest
            out = dict(latest)
            out["manifestPath"] = str(mpath)
            _emit_json(out)
            return 1 if latest.get("state") == "failed" else 0

        sup_pid = _dispatch_supervisor(delegations_dir, job_id, round_num, run_id, cmd_json_path)
        spawned = True
    except Exception as exc:
        request = _request.get()
        if not spawned and (not request or request.phase == "pre_spawn"):
            if manifest_written:
                fail_ts = now_iso()

                def _rollback_start(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                    if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                        return None
                    if disk.get("state") != "starting" or disk.get("state") in PROTECTED_EXTERNAL_STATES:
                        return None
                    disk["state"] = "failed"
                    disk["phase"] = None
                    disk["committedResultRunId"] = None
                    disk["endedAt"] = fail_ts
                    disk["lastEventAt"] = fail_ts
                    disk["errorSummary"] = f"Failed to initialize job: {exc}"
                    return disk

                try:
                    update_manifest_locked(delegations_dir, job_id, _rollback_start)
                except Exception:
                    pass
            _release_occupancy(delegations_dir, checkout, job_id, args.mode, round_num, run_id)
            if managed_worktree and not manifest_written:
                with _cleanup_guard(delegations_dir, job_id, work_dir) as blocker:
                    if not blocker and not mpath.exists():
                        app_server_backend.remove_managed_worktree(
                            repo_root, delegations_dir, job_id, work_dir, force=False, prune_repo=False
                        )
        return _error_json("start_failed", f"Failed to initialize job: {exc}", jobId=job_id)

    # Post-spawn bookkeeping: NEVER release repo lock or remove managed worktree once
    # supervisor is spawned — supervisor now owns lifecycle cleanup.
    try:
        sup_start_time = _get_pid_start_time(sup_pid)

        def _set_sup(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            if not _manifest_matches_fence(disk, job_id, round_num, run_id):
                return None
            disk["supervisorPid"] = sup_pid
            disk["supervisorPidStartTime"] = sup_start_time
            return disk

        update_manifest_locked(delegations_dir, job_id, _set_sup)
        if uses_repo_lock:
            update_repo_lock_pids(
                delegations_dir,
                checkout,
                job_id,
                supervisor_pid=sup_pid,
                supervisor_pid_start_time=sup_start_time,
                expected_round=round_num,
                expected_run_id=run_id,
            )
    except Exception:
        pass

    # Wait briefly (~5-10s max) for thread.started / childPid (and turnId for app-server, or worktree cwd for exec --worktree)
    deadline = time.monotonic() + max(0.5, start_wait_sec)
    latest = read_json_file(mpath) or manifest
    tid_seen_at: Optional[float] = None
    while time.monotonic() < deadline:
        latest = reconcile_manifest_liveness(delegations_dir, job_id) or latest
        if latest.get("state") in TERMINAL_STATES:
            break
        if latest.get("childThreadId"):
            if backend == "app-server":
                if latest.get("activeTurnId"):
                    break
                if tid_seen_at is None:
                    tid_seen_at = time.monotonic()
                elif (time.monotonic() - tid_seen_at) >= 1.0:
                    break
            elif not args.worktree:
                break
            else:
                latest = sync_session_workdir(
                    delegations_dir, job_id, latest, allow_full_scan=False
                )
                if latest.get("workDir") and os.path.realpath(str(latest["workDir"])) != os.path.realpath(work_dir):
                    break
                if tid_seen_at is None:
                    tid_seen_at = time.monotonic()
                elif (time.monotonic() - tid_seen_at) >= 0.6:
                    break
        time.sleep(0.05)

    out = {
        "jobId": latest["jobId"],
        "harness": latest.get("harness", HARNESS_NAME),
        "backend": latest.get("backend", backend),
        "state": latest["state"],
        "childThreadId": latest.get("childThreadId"),
        "childPid": latest.get("childPid"),
        "supervisorPid": latest.get("supervisorPid"),
        "activeTurnId": latest.get("activeTurnId"),
        "controlSocketPath": latest.get("controlSocketPath"),
        "repoRoot": latest.get("repoRoot"),
        "workDir": latest.get("workDir"),
        "isWorktree": latest.get("isWorktree"),
        "managedWorktree": latest.get("managedWorktree", False),
        "model": latest.get("model"),
        "effort": latest.get("effort"),
        "serviceTier": latest.get("serviceTier"),
        "mode": latest.get("mode"),
        "round": latest.get("round"),
        "runId": latest.get("runId"),
        "disabledPluginIds": latest.get("disabledPluginIds"),
        "manifestPath": str(mpath),
        "jobDir": str(job_dir),
        "takeoverCommand": latest.get("takeoverCommand"),
        "errorSummary": latest.get("errorSummary"),
        "baseCommit": latest.get("baseCommit"),
        "baseDirty": latest.get("baseDirty"),
        **{key: latest.get(key) for key in metadata},
    }
    _emit_json(out)
    return 1 if latest.get("state") == "failed" else 0


def _undelivered_steers(m: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [r for r in m.get("steerReceipts") or [] if isinstance(r, dict)
            and r.get("observationOutcome") not in ("delivered", "unverifiable")
            and (r.get("rpcOutcome") in ("rejected", "rpc_timeout", "disconnected")
                 or r.get("observationOutcome") == "not_observed")]


def cmd_status(args: argparse.Namespace) -> int:
    try:
        validate_job_id(args.job_id)
    except ValueError as exc:
        return _error_json("invalid_job_id", str(exc))
    delegations_dir = get_delegations_dir()
    m = reconcile_manifest_liveness(delegations_dir, args.job_id)
    if m is None:
        return _error_json("job_not_found", f"Job not found: {args.job_id}")
    m = sync_session_workdir(delegations_dir, args.job_id, m)
    payload = dict(m)
    payload["alive"] = _is_manifest_process_alive(m)
    payload["undeliveredSteers"] = _undelivered_steers(m)
    payload["manifestPath"] = str(manifest_path_for(delegations_dir, args.job_id))
    payload["repeatedFileEdits"] = compute_repeated_file_edits(delegations_dir, m)
    _emit_json(payload)
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    delegations_dir = get_delegations_dir()
    jobs: List[Dict[str, Any]] = []
    if delegations_dir.is_dir():
        for entry in sorted(delegations_dir.glob("*.json")):
            job_id = entry.stem
            try:
                validate_job_id(job_id)
            except ValueError:
                continue
            m = reconcile_manifest_liveness(delegations_dir, job_id)
            if m is None or not m.get("jobId"):
                continue
            if args.active and m.get("state") not in ACTIVE_STATES:
                continue
            if args.parent:
                if (
                    m.get("parentConversationId") != args.parent
                    and m.get("rootConversationId") != args.parent
                ):
                    continue
            item = dict(m)
            item["alive"] = _is_manifest_process_alive(m)
            jobs.append(item)

    jobs.sort(key=lambda x: str(x.get("startedAt") or ""), reverse=True)
    _emit_json({"count": len(jobs), "jobs": jobs})
    return 0


def _format_wait_heartbeat(
    job_id: str, manifest: Dict[str, Any], wait_started_m: float
) -> str:
    state = manifest.get("state") or "unknown"
    phase = manifest.get("phase")
    rnd = manifest.get("round")
    last_tool = manifest.get("lastTool")
    started_dt = parse_iso(manifest.get("startedAt"))
    if started_dt is not None:
        elapsed_s = max(0, int((now_utc() - started_dt).total_seconds()))
    else:
        elapsed_s = max(0, int(time.monotonic() - wait_started_m))
    parts = [f"[agy2codex] job={job_id}", f"state={state}"]
    if phase:
        parts.append(f"phase={phase}")
    if rnd is not None:
        parts.append(f"round={rnd}")
    parts.append(f"elapsed={elapsed_s}s")
    if last_tool:
        parts.append(f"lastTool={_truncate(str(last_tool), 48)}")
    return " ".join(parts)


def _format_repeated_file_edits_notice(
    repeated_file_edits: Dict[str, Any],
) -> Optional[str]:
    files = repeated_file_edits.get("files")
    if not isinstance(files, list) or not files:
        return None
    threshold = repeated_file_edits.get("threshold")
    top = files[0] if isinstance(files[0], dict) else {}
    top_path = str(top.get("path") or "")
    top_recent = top.get("recentJobs")
    top_consec = top.get("consecutiveJobs")
    return (
        f"[agy2codex] repeatedFileEdits: {len(files)} file(s) modified across "
        f">={threshold} recent jobs (top: {top_path} recent={top_recent} consecutive={top_consec})"
    )


def cmd_wait(args: argparse.Namespace) -> int:
    try:
        validate_job_id(args.job_id)
    except ValueError as exc:
        return _error_json("invalid_job_id", str(exc))
    try:
        timeout_sec = _validate_finite_float("--timeout", args.timeout, min_value=0.0)
        poll_interval_raw = _validate_finite_float(
            "--poll-interval", args.poll_interval, min_value=0.0, allow_zero=False
        )
        heartbeat_raw = _validate_finite_float(
            "--heartbeat", getattr(args, "heartbeat", 0.0), min_value=0.0
        )
    except ValueError as exc:
        return _error_json("invalid_argument", str(exc), exit_code=2)

    delegations_dir = get_delegations_dir()
    m = reconcile_manifest_liveness(delegations_dir, args.job_id)
    if m is None:
        return _error_json("job_not_found", f"Job not found: {args.job_id}")

    poll_interval = max(0.05, poll_interval_raw)
    eff_heartbeat = max(0.1, heartbeat_raw) if heartbeat_raw > 0.0 else 0.0
    sleep_interval = (
        min(poll_interval, eff_heartbeat) if eff_heartbeat > 0.0 else poll_interval
    )
    wait_start_m = time.monotonic()
    deadline = wait_start_m + timeout_sec
    next_heartbeat_at = wait_start_m + eff_heartbeat if eff_heartbeat > 0.0 else 0.0

    job_dir = job_dir_for(delegations_dir, args.job_id)
    while m.get("state") not in TERMINAL_STATES and job_identity_matches(job_dir, m):
        now_m = time.monotonic()
        if eff_heartbeat > 0.0 and now_m >= next_heartbeat_at:
            sys.stderr.write(_format_wait_heartbeat(args.job_id, m, wait_start_m) + "\n")
            sys.stderr.flush()
            next_heartbeat_at = now_m + eff_heartbeat
        remaining = deadline - now_m
        if remaining <= 0.0:
            _emit_json(
                {
                    "ok": False,
                    "timedOut": True,
                    "undeliveredSteers": _undelivered_steers(m),
                    "jobId": args.job_id,
                    "state": m.get("state"),
                    "manifest": m,
                }
            )
            return 124
        sleep_s = min(sleep_interval, remaining)
        if eff_heartbeat > 0.0:
            until_hb = next_heartbeat_at - now_m
            if until_hb > 0.0:
                sleep_s = min(sleep_s, until_hb)
        if sleep_s > 0.0:
            time.sleep(sleep_s)
        m = reconcile_manifest_liveness(delegations_dir, args.job_id) or m

    if job_identity_matches(job_dir, m):
        m = sync_session_workdir(delegations_dir, args.job_id, m)
    state = str(m.get("state"))
    result_data: Optional[Dict[str, Any]] = None
    integrity = integrity_error = None
    index = m.get("committedRounds")
    claimed = (m.get("committedResultRunId") or m.get("committedResultSha256")
               or (isinstance(index, dict) and str(m.get("round")) in index))
    indexed = m.get("schemaVersion") == 2 or any(
        key in m for key in ("resultSchemaVersion", "committedResultSha256", "committedRounds")
    )
    expected = (not job_identity_matches(job_dir, m)
                or (state in VALID_RESULT_STATUSES and (bool(claimed) or (indexed and state != "failed"))))
    if expected:
        verified = verify_current_result(job_dir, m)
        integrity, integrity_error = verified.integrity, verified.error
        result_data = verified.payload
    elif legacy_results(m) and state in VALID_RESULT_STATUSES:
        stored = verify_legacy_result(job_dir, m)
        if stored.integrity == "ok":
            result_data, integrity = stored.payload, "ok"

    if m.get("handoffRecommended"):
        print("Context is filling up. Consider a handoff for the next round.", file=sys.stderr)

    work_dir = str(m.get("workDir") or "")
    base_commit = m.get("baseCommit")
    diff_stat, git_status = collect_git_diff_summary(
        work_dir, base_commit if isinstance(base_commit, str) else None
    )

    action_map = {
        "done": "verify_diff_and_run_checks",
        "need_parent_input": "answer_via_resume_or_escalate",
        "human_takeover": "halt_and_wait_for_human",
        "blocked": "inspect_blocker_and_escalate",
        "failed": "inspect_error_and_decide",
        "cancelled": "none",
    }

    # Reuse the verified snapshot for legacy changed-file telemetry.
    telemetry = m if isinstance(m.get("changedFiles"), list) else dict(
        m, changedFiles=(result_data or {}).get("files_changed", [])
    )
    repeated_file_edits = compute_repeated_file_edits(delegations_dir, telemetry)
    if repeated_file_edits is not None:
        notice = _format_repeated_file_edits_notice(repeated_file_edits)
        if notice:
            sys.stderr.write(notice + "\n")
            sys.stderr.flush()

    _emit_json(
        {
            "jobId": args.job_id,
            "state": state,
            "actionRequired": action_map.get(state, "none"),
            "manifest": m,
            "result": result_data,
            "resultIntegrity": integrity,
            "resultIntegrityError": integrity_error,
            "undeliveredSteers": _undelivered_steers(m),
            "gitDiffStat": diff_stat,
            "gitStatus": git_status,
            "repeatedFileEdits": repeated_file_edits,
        }
    )
    if expected and integrity != "ok":
        return 1
    return EXIT_CODE_BY_STATE.get(state, 1)


def _history_unconfirmed(m: Dict[str, Any]) -> bool:
    if m.get("injectUncertain"):
        return True
    if "handoffDeliveryState" in m:
        return m["handoffDeliveryState"] != "delivered"
    if not (m.get("handoffFromJobId") or m.get("handoffDelivery")):
        return False
    timings = m.get("timings")
    return not (m.get("committedResultRunId") or m.get("committedRounds")
                or (isinstance(timings, dict) and timings.get("turnCompletedAt"))
                or (m.get("lastTurnId") and m.get("state") in ("done", "need_parent_input", "blocked")))


def cmd_resume(args: argparse.Namespace) -> int:
    try:
        validate_job_id(args.job_id)
    except ValueError as exc:
        return _error_json("invalid_job_id", str(exc))

    try:
        start_wait_sec = _validate_finite_float("--start-wait", args.start_wait, min_value=0.0)
    except ValueError as exc:
        return _error_json("invalid_argument", str(exc), exit_code=2)

    delegations_dir = get_delegations_dir()
    initial = _job_snapshot(delegations_dir, args.job_id)
    validate_app_server_url(initial.get("appServerUrl"))
    validate_app_server_url(args.app_server_url)
    if _history_unconfirmed(initial):
        return _error_json("inject_uncertain", "Injection was not confirmed. Use a fresh handoff.")
    if initial.get("quarantined"):
        return _error_json("quarantined", "Checkout is quarantined.", exit_code=2)
    m = reconcile_manifest_liveness(delegations_dir, args.job_id)
    if m is None:
        return _error_json("job_not_found", f"Job not found: {args.job_id}")

    if m.get("state") in ACTIVE_STATES:
        return _error_json(
            "job_still_running",
            f"Job '{args.job_id}' is still active (state={m.get('state')}). Wait or cancel first.",
        )

    if workspace.manual_takeover(m):
        return _error_json(
            "human_takeover_active",
            f"Job '{args.job_id}' is in human_takeover state. Do not resume while the user has control. Run handback first.",
            exit_code=2,
        )

    thread_id = m.get("childThreadId")
    if not isinstance(thread_id, str) or not thread_id.strip():
        return _error_json(
            "missing_thread_id",
            f"Job '{args.job_id}' has no childThreadId to resume.",
        )

    evidence = _terminal_stop_evidence(m, resuming=True)
    if not workspace.can_release_checkout_writer(evidence):
        if evidence.tree_verdict != "gone":
            return _error_json("stop_pending_unconfirmed", "Previous process stop unconfirmed.",
                               jobId=args.job_id, runId=m.get("runId"))
        return _error_json("remote_turn_not_confirmed_stopped", "Remote turn stop unconfirmed.",
                           jobId=args.job_id, threadId=thread_id, turnId=_current_run_turn_id(m))

    if m.get("state") == "human_takeover":
        return _error_json("human_takeover_active", "Run handback first.", exit_code=2)

    if args.message_file is not None and args.spec is not None:
        return _error_json(
            "conflicting_arguments",
            "Cannot combine --message-file and --spec; pass only one.",
            exit_code=2,
        )

    message_file_arg = args.message_file if args.message_file is not None else args.spec
    msg_chunks: List[str] = []
    if message_file_arg:
        mp = Path(os.path.expanduser(message_file_arg))
        msg_text, msg_err = read_text_file_safe(
            mp, label="Message file", not_found_code="message_file_not_found", frozen=getattr(args, "_frozen_text", None)
        )
        if msg_err is not None or msg_text is None:
            err_code, err_msg = msg_err or (
                "file_read_error",
                f"Could not read message file: {message_file_arg}",
            )
            return _error_json(err_code, err_msg)
        msg_chunks.append(msg_text.strip())
    if args.message:
        msg_chunks.append(args.message.strip())
    if not msg_chunks:
        return _error_json("missing_message", "Either --message, --message-file, or --spec is required.")
    reply_text = "\n\n".join(c for c in msg_chunks if c)

    try:
        backend = resolve_backend(str(m.get("backend") or LEGACY_MANIFEST_BACKEND), strict=True)
    except ValueError as exc:
        return _error_json("invalid_argument", str(exc))

    raw_url_override = getattr(args, "app_server_url", None)
    clear_plugins = bool(getattr(args, "clear_disabled_plugins", False))
    cli_plugins = getattr(args, "disable_plugin", None)

    if backend == "exec":
        if raw_url_override is not None:
            return _error_json(
                "unsupported_option",
                "--app-server-url is only supported with --backend app-server.",
                exit_code=2,
            )
        if cli_plugins is not None:
            return _error_json(
                "unsupported_option",
                "--disable-plugin is only supported with --backend app-server.",
                exit_code=2,
            )
        if clear_plugins:
            return _error_json(
                "unsupported_option",
                "--clear-disabled-plugins is only supported with --backend app-server.",
                exit_code=2,
            )

    if clear_plugins and cli_plugins is not None:
        return _error_json(
            "invalid_argument",
            "Cannot combine --clear-disabled-plugins with --disable-plugin.",
            exit_code=2,
        )

    if cli_plugins is not None:
        try:
            disabled_plugins: Optional[List[str]] = normalize_disabled_plugins(
                cli_plugins, strict=True
            )
        except ValueError as exc:
            return _error_json("invalid_arguments", str(exc), exit_code=2)
    elif clear_plugins:
        # Explicit empty list -> sends "disabledPluginIds": [] on turn/start!
        disabled_plugins = []
    else:
        prev_plugins = m.get("disabledPluginIds")
        if isinstance(prev_plugins, list) and len(prev_plugins) > 0:
            disabled_plugins = normalize_disabled_plugins(prev_plugins)
        else:
            disabled_plugins = None

    try:
        if raw_url_override is not None:
            validated_url = validate_app_server_url(raw_url_override)
            custom_app_server_url: Optional[str] = (
                validated_url if (validated_url and validated_url != "stdio://") else None
            )
        else:
            carried_url = m.get("appServerUrl")
            custom_app_server_url = (
                str(carried_url).strip()
                if isinstance(carried_url, str) and carried_url.strip() and carried_url.strip() != "stdio://"
                else None
            )

        images = _freeze_images(args)
        model_switched = args.model is not None
        effort_explicit = args.effort is not None
        req_model = args.model if model_switched else (m.get("explicitModel") or m.get("model"))
        if effort_explicit:
            req_effort = args.effort
        else:
            carried_explicit_effort = m.get("explicitEffort")
            prev_effort = m.get("effort")
            if isinstance(carried_explicit_effort, str) and carried_explicit_effort.strip():
                req_effort = carried_explicit_effort
            elif isinstance(prev_effort, str) and prev_effort.strip():
                info_now = load_models_info()
                if prev_effort == info_now["codexConfigEffort"]:
                    req_effort = "config"
                else:
                    req_effort = prev_effort
            else:
                req_effort = None
        model_res = resolve_model_and_effort(
            req_model,
            req_effort,
            clamp_effort_if_unsupported=(not effort_explicit),
            strict_model=model_switched,
        )
        tier_explicit = bool(args.fast or args.no_fast or args.service_tier is not None)
        if tier_explicit:
            tier_res = resolve_service_tier(
                args.service_tier,
                fast=bool(args.fast),
                no_fast=bool(args.no_fast),
                strict=True,
            )
        else:
            if "explicitServiceTier" in m:
                carried_tier = m.get("explicitServiceTier")
                req_tier = carried_tier if carried_tier is not None else "config"
            else:
                req_tier = m.get("serviceTier")
            tier_res = resolve_service_tier(req_tier, strict=False)
    except ValueError as exc:
        return _error_json("invalid_argument", str(exc))

    needs_codex_bin = not (
        backend == "app-server"
        and custom_app_server_url is not None
        and custom_app_server_url.startswith("unix://")
    )
    codex_bin = resolve_codex_bin()
    if needs_codex_bin and not codex_bin:
        return _error_json(
            "codex_not_found",
            "Could not find codex binary via $CODEX_BIN, PATH, or ChatGPT.app fallback.",
        )

    if m.get("isWorktree") and not m.get("managedWorktree") and not m.get("checkoutRealpath"):
        return _error_json("invalid_repo", "No verified exec worktree was recorded")
    m = sync_session_workdir(delegations_dir, args.job_id, m)
    work_dir = str(m.get("workDir") or "")
    repo_root = str(m.get("repoRoot") or work_dir)
    is_worktree = bool(m.get("isWorktree"))
    managed_worktree = bool(m.get("managedWorktree"))
    if managed_worktree:
        wt_ok, wt_reason = app_server_backend.validate_managed_worktree_path(
            repo_root, delegations_dir, args.job_id, work_dir, repo_common_dir=m.get("repoCommonDir")
        )
        if not wt_ok:
            return _error_json(
                "invalid_managed_worktree",
                f"Managed worktree validation failed for job '{args.job_id}': {wt_reason}",
                exit_code=1,
                jobId=args.job_id,
                workDir=work_dir,
                repoRoot=repo_root,
                reason=wt_reason,
            )
    mode = m.get("mode")
    if mode not in SUPPORTED_MODES or mode != initial.get("mode"):
        return _error_json("invalid_mode", "Missing, invalid, or changed permission mode.")
    checkout = _checkout(m)
    if not checkout or not os.path.isdir(work_dir):
        return _error_json("invalid_repo", "Missing resume checkout")
    is_git, actual_root, _ = detect_git_info(work_dir)
    common_dir = detect_git_common_dir(work_dir, actual_root)
    if (actual_root != checkout or (m.get("repoCommonDir")
                                   and os.path.realpath(m["repoCommonDir"]) != common_dir)):
        return _error_json("invalid_repo", "Resume checkout changed")
    if is_worktree and not managed_worktree:
        source_git, source = workspace.resolve_checkout_root(repo_root)
        if (not m.get("checkoutRealpath") or not is_git or not source_git or checkout == source
                or detect_git_common_dir(checkout) != detect_git_common_dir(source)):
            return _error_json("invalid_repo", "Unverified exec worktree root")
    uses_repo_lock = mode != "readonly"
    branch = _checkout_branch(work_dir) if is_git else None
    prev_round = int(m.get("round") or 1)
    new_round = prev_round + 1
    run_id = generate_run_id(new_round)


    prep_committed = False
    spawned = False
    sup_pid: Optional[int] = None
    try:
        job_dir = job_dir_for(delegations_dir, args.job_id)

        prompt_file = job_dir / f"round-{new_round}-prompt.md"
        result_file = job_dir / f"round-{new_round}-result.json"
        events_file = job_dir / f"round-{new_round}-events.jsonl"
        stream_file = job_dir / "stream.jsonl"
        stderr_file = job_dir / f"round-{new_round}-stderr.log"
        timings_file = job_dir / f"round-{new_round}-timings.json"
        cmd_json_path = job_dir / f"round-{new_round}-cmd.json"

        resume_ts = now_iso()
        launcher_pid = os.getpid()
        launcher_start_time = _get_pid_start_time(launcher_pid)
        race_error: Optional[Tuple[str, str, int]] = None

        def _prep_resume(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            nonlocal race_error, prep_committed
            if disk.get("state") in ACTIVE_STATES:
                race_error = (
                    "job_still_running",
                    f"Job '{args.job_id}' is still active (state={disk.get('state')}). Wait or cancel first.",
                    1,
                )
                return None
            if disk.get("state") == "human_takeover":
                race_error = (
                    "human_takeover_active",
                    f"Job '{args.job_id}' is in human_takeover state. Do not resume while the user has control. Run handback first.",
                    2,
                )
                return None
            if int(disk.get("round") or 1) != prev_round:
                race_error = (
                    "job_still_running",
                    f"Job '{args.job_id}' round changed concurrently (expected {prev_round}, found {disk.get('round')}).",
                    1,
                )
                return None
            if (disk.get("takeoverPending") or disk.get("takeover") or disk.get("quarantined")
                    or disk.get("mode") != mode or _history_unconfirmed(disk) or disk.get("runId") != m.get("runId")
                    or _checkout(disk) != checkout or disk.get("workDir") != work_dir
                    or disk.get("checkoutRealpath") != m.get("checkoutRealpath")):
                race_error = ("resume_blocked", "Job changed or requires handback before resume.", 2)
                return None
            disk.update(tokenUsage=None, roundTokenUsage=None, roundDiffStat=None, contextWindowFillPct=None,
                        lastInputFillPct=None, compactionCount=0, handoffRecommended=False,
                        resultSchemaVersion=2, committedResultSha256=None, steerReceipts=[],
                        checkoutRealpath=checkout, repoCommonDir=common_dir, branch=branch or None,
                        stopEvidence=None, abandoned=False)
            disk.pop("physicalStopProven", None)
            disk.pop("childPgid", None)
            disk.pop("supervisorPgid", None)
            disk.pop("pgid", None)
            disk["harness"] = HARNESS_NAME
            disk["backend"] = backend
            disk["appServerUrl"] = custom_app_server_url
            disk["disabledPluginIds"] = disabled_plugins
            disk["activeTurnId"] = None
            disk["lastTurnId"] = None
            disk["lastTurnRunId"] = None
            disk["remoteTurnConfirmedTerminal"] = None
            disk["remoteTurnSubmitUncertain"] = False
            disk["preSubmitTurnIds"] = None
            disk["stopPending"] = False
            disk["stopPendingRunId"] = None
            disk["controlSocketPath"] = None
            disk["controlSocketStat"] = None
            disk["round"] = new_round
            disk["runId"] = run_id
            disk["committedResultRunId"] = None
            disk["state"] = "starting"
            disk["phase"] = None
            disk["timings"] = None
            disk["childPid"] = None
            disk["childPidStartTime"] = None
            disk["supervisorPid"] = None
            disk["supervisorPidStartTime"] = None
            disk["launcherPid"] = launcher_pid
            disk["launcherPidStartTime"] = launcher_start_time
            disk["endedAt"] = None
            disk["errorSummary"] = None
            disk["lastTool"] = None
            disk["lastEventAt"] = resume_ts
            disk["model"] = model_res["effectiveModel"]
            disk["effort"] = model_res["effectiveEffort"]
            disk["serviceTier"] = tier_res["effectiveServiceTier"]
            disk["explicitModel"] = model_res["cliModel"]
            disk["explicitEffort"] = model_res["cliEffort"]
            disk["explicitServiceTier"] = tier_res["cliServiceTier"]
            disk["resultPath"] = str(result_file)
            prep_committed = True
            return disk

        with workspace.checkout_flock(delegations_dir, checkout):
            state = workspace.inspect_checkout_state(delegations_dir, checkout)
            if state and state.takeover:
                return _error_json("human_takeover_active", "Run handback before resuming.", exit_code=2)
            if uses_repo_lock:
                acquire_repo_lock(
                    delegations_dir, checkout, args.job_id, round_num=new_round, run_id=run_id,
                    backend=backend, app_server_url=custom_app_server_url, child_thread_id=thread_id,
                    allow_foreign_worktree=m.get("allowForeignWorktree", False),
                )
            prep_res = update_manifest_locked(delegations_dir, args.job_id, _prep_resume)
            if prep_res and prep_committed and not uses_repo_lock:
                _register_reader(delegations_dir, checkout, args.job_id, run_id)
        if prep_res is None:
            _release_occupancy(delegations_dir, checkout, args.job_id, mode, new_round, run_id)
            return _error_json(
                "job_not_found",
                f"Job manifest disappeared during resume preparation: {args.job_id}",
            )
        if race_error is not None or not prep_committed:
            _release_occupancy(delegations_dir, checkout, args.job_id, mode, new_round, run_id)
            if race_error is not None:
                return _error_json(race_error[0], race_error[1], exit_code=race_error[2])
            return _error_json(
                "resume_failed",
                f"Resume preparation did not commit for job '{args.job_id}'.",
            )

        job_dir.mkdir(parents=True, exist_ok=True)
        schema_path = _ensure_schema_in_job_dir(job_dir)
        images = _attachment_paths(args, job_dir, f"round-{new_round}")
        atomic_write_text(prompt_file, _prompt_with_contract(reply_text, backend, "resume"))

        argv: List[str] = []
        if backend == "exec":
            assert codex_bin is not None
            argv = build_codex_resume_cmd(
                codex_bin=codex_bin,
                thread_id=thread_id,
                mode=mode,
                schema_path=schema_path,
                result_path=result_file,
                cli_model=model_res["cliModel"],
                cli_effort=model_res["cliEffort"],
                is_git_repo=is_git,
                images=images,
                cli_service_tier=tier_res["cliServiceTier"],
            )

        atomic_write_json(
            cmd_json_path,
            {
                "roundKind": "resume",
                "baselineTokenUsage": m.get("tokenUsage"),
                "checkoutRealpath": checkout,
                "backend": backend,
                "argv": argv,
                "codexBin": codex_bin,
                "appServerUrl": custom_app_server_url or "stdio://",
                "disabledPluginIds": disabled_plugins,
                "cwd": work_dir,
                "workDir": work_dir,
                "model": model_res["cliModel"],
                "effort": model_res["cliEffort"],
                "serviceTier": tier_res["cliServiceTier"],
                "mode": mode,
                "promptFile": str(prompt_file),
                "resultFile": str(result_file),
                "eventsFile": str(events_file),
                "streamFile": str(stream_file),
                "stderrFile": str(stderr_file),
                "schemaFile": str(schema_path),
                "timingsFile": str(timings_file),
                "images": list(images),
                "resumeThreadId": thread_id,
                "repoCommonDir": common_dir,
                "repoRoot": repo_root,
                "isWorktree": is_worktree,
                "managedWorktree": managed_worktree,
                "isResume": True,
                "round": new_round,
                "runId": run_id,
            },
        )

        pre_sup_disk = read_manifest_locked(delegations_dir, args.job_id)
        if (
            pre_sup_disk is None
            or not _manifest_matches_fence(pre_sup_disk, args.job_id, new_round, run_id)
            or pre_sup_disk.get("state") != "starting"
        ):
            latest = pre_sup_disk or m
            out = dict(latest)
            out["manifestPath"] = str(manifest_path_for(delegations_dir, args.job_id))
            _emit_json(out)
            return 1 if latest.get("state") == "failed" else 0

        sup_pid = _dispatch_supervisor(delegations_dir, args.job_id, new_round, run_id, cmd_json_path)
        spawned = True
    except RepoLockError:
        raise
    except Exception as exc:
        request = _request.get()
        if not spawned and (not request or request.phase == "pre_spawn"):
            if prep_committed:
                fail_ts = now_iso()

                def _rollback_failed_resume(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                    if not _manifest_matches_fence(disk, args.job_id, new_round, run_id):
                        return None
                    if disk.get("state") != "starting":
                        return None
                    if disk.get("state") in PROTECTED_EXTERNAL_STATES:
                        return None
                    if disk.get("supervisorPid") is not None:
                        return None
                    disk["state"] = "failed"
                    disk["phase"] = None
                    disk["activeTurnId"] = None
                    disk["controlSocketPath"] = None
                    disk["controlSocketStat"] = None
                    disk["committedResultRunId"] = None
                    disk["endedAt"] = fail_ts
                    disk["lastEventAt"] = fail_ts
                    disk["errorSummary"] = f"Failed to resume job: {exc}"
                    return disk

                try:
                    update_manifest_locked(delegations_dir, args.job_id, _rollback_failed_resume)
                except Exception:
                    pass
            _release_occupancy(delegations_dir, checkout, args.job_id, mode, new_round, run_id)
        return _error_json("resume_failed", f"Failed to resume job: {exc}", jobId=args.job_id)

    # Post-spawn bookkeeping: NEVER release repo lock or rollback once supervisor spawned
    try:
        sup_start_time = _get_pid_start_time(sup_pid)

        def _set_sup(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            if not _manifest_matches_fence(disk, args.job_id, new_round, run_id):
                return None
            disk["supervisorPid"] = sup_pid
            disk["supervisorPidStartTime"] = sup_start_time
            return disk

        update_manifest_locked(delegations_dir, args.job_id, _set_sup)
        if uses_repo_lock:
            update_repo_lock_pids(
                delegations_dir,
                checkout,
                args.job_id,
                supervisor_pid=sup_pid,
                supervisor_pid_start_time=sup_start_time,
                expected_round=new_round,
                expected_run_id=run_id,
            )
    except Exception:
        pass

    # Wait briefly for supervisor to spawn codex child / start app-server turn
    deadline = time.monotonic() + max(0.5, start_wait_sec)
    latest = read_json_file(manifest_path_for(delegations_dir, args.job_id)) or m
    while time.monotonic() < deadline:
        latest = reconcile_manifest_liveness(delegations_dir, args.job_id) or latest
        if latest.get("state") in TERMINAL_STATES:
            break
        if backend == "app-server":
            if latest.get("activeTurnId"):
                break
        elif latest.get("childPid"):
            break
        time.sleep(0.05)

    out = dict(latest)
    out["manifestPath"] = str(manifest_path_for(delegations_dir, args.job_id))
    _emit_json(out)
    return 1 if latest.get("state") == "failed" else 0


def cmd_steer(args: argparse.Namespace) -> int:
    try:
        validate_job_id(args.job_id)
    except ValueError as exc:
        return _error_json("invalid_job_id", str(exc))

    try:
        timeout_raw = _validate_finite_float(
            "--timeout", args.timeout, min_value=0.0, allow_zero=False
        )
    except ValueError as exc:
        return _error_json("invalid_argument", str(exc), exit_code=2)

    if args.message_file is not None and args.spec is not None:
        return _error_json(
            "conflicting_arguments",
            "Cannot combine --message-file and --spec; pass only one.",
            exit_code=2,
        )

    message_file_arg = args.message_file if args.message_file is not None else args.spec
    msg_chunks: List[str] = []
    if message_file_arg:
        mp = Path(os.path.expanduser(message_file_arg))
        msg_text, msg_err = read_text_file_safe(
            mp, label="Message file", not_found_code="message_file_not_found", frozen=getattr(args, "_frozen_text", None)
        )
        if msg_err is not None or msg_text is None:
            err_code, err_msg = msg_err or (
                "file_read_error",
                f"Could not read message file: {message_file_arg}",
            )
            return _error_json(err_code, err_msg)
        msg_chunks.append(msg_text.strip())
    if args.message:
        msg_chunks.append(args.message.strip())
    steer_text = "\n\n".join(c for c in msg_chunks if c)

    try:
        images = _freeze_images(args)
    except ValueError as exc:
        return _error_json("invalid_argument", str(exc))

    if not steer_text and not images:
        return _error_json(
            "missing_message",
            "Either --message, --message-file, --spec, or --image is required.",
        )

    timeout_sec = max(0.5, timeout_raw)
    delegations_dir = get_delegations_dir()
    m = reconcile_manifest_liveness(delegations_dir, args.job_id)
    if m is None:
        return _error_json("job_not_found", f"Job not found: {args.job_id}")

    state = str(m.get("state") or "")
    if state not in ACTIVE_STATES:
        return _error_json(
            "job_not_active",
            f"Job '{args.job_id}' is not active (state={state}). Use 'resume' for finished jobs.",
            jobId=args.job_id,
            state=state,
        )

    backend = str(m.get("backend") or LEGACY_MANIFEST_BACKEND)
    if backend != "app-server":
        return _error_json(
            "unsupported_backend",
            f"Job '{args.job_id}' uses backend '{backend}'; live 'steer' requires '--backend app-server'.",
            jobId=args.job_id,
            backend=backend,
        )

    sock_path = m.get("controlSocketPath")
    if not isinstance(sock_path, str) or not sock_path.strip():
        return _error_json(
            "control_socket_unavailable",
            f"Job '{args.job_id}' has no active control socket.",
            jobId=args.job_id,
            state=state,
        )

    client_id = f"steer-{uuid.uuid4().hex[:16]}"
    images = _attachment_paths(args, job_dir_for(delegations_dir, args.job_id), client_id)
    ipc_payload: Dict[str, Any] = {
        "clientUserMessageId": client_id,
        "cmd": "steer",
        "message": steer_text,
        "images": images,
        "runId": m.get("runId"),
    }
    active_turn_id = m.get("activeTurnId")
    if isinstance(active_turn_id, str) and active_turn_id.strip():
        ipc_payload["expectedTurnId"] = active_turn_id.strip()

    _dispatched(args.job_id, m.get("round"), m.get("runId"), active_turn_id)
    try:
        resp = app_server_backend.send_control_command(
            sock_path,
            ipc_payload,
            timeout=timeout_sec,
        )
    except app_server_backend.AppServerTransportError as exc:
        return _error_json(
            "control_socket_error",
            str(exc),
            jobId=args.job_id,
            clientUserMessageId=client_id,
            threadId=m.get("childThreadId"),
        )

    delivery = {k: resp[k] for k in ("rpcOutcome", "observationOutcome", "clientId") if k in resp}
    delivery["clientUserMessageId"] = client_id
    if not resp.get("ok"):
        err_msg = str(resp.get("error") or "Steer command failed")
        resp_code = resp.get("code")
        low = err_msg.lower()
        if resp_code == "stale_run_id":
            err_code = "stale_run_id"
        elif resp_code == "stale_turn_id" or "stale" in low or "expectedturnid" in low:
            err_code = "stale_turn_id"
        elif "no active turn" in low:
            err_code = "no_active_turn"
        else:
            err_code = "steer_failed"
        extra: Dict[str, Any] = {
            **delivery,
            "jobId": args.job_id,
            "threadId": m.get("childThreadId"),
        }
        if resp_code is not None:
            extra["rpcCode"] = resp_code
        return _error_json(err_code, err_msg, **extra)

    _emit_json(
        {
            **delivery,
            "ok": True,
            "jobId": args.job_id,
            "threadId": m.get("childThreadId"),
            "turnId": resp.get("turnId") or m.get("activeTurnId"),
            "messageChars": len(steer_text),
        }
    )
    return 0


def _format_token_usage_compact(usage: Any) -> str:
    if not isinstance(usage, dict):
        return ""
    total_obj = usage.get("total")
    if isinstance(total_obj, dict):
        tot = total_obj.get("totalTokens")
        inp = total_obj.get("inputTokens")
        out = total_obj.get("outputTokens")
        parts: List[str] = []
        if tot is not None:
            parts.append(f"total={tot}")
        if inp is not None:
            parts.append(f"in={inp}")
        if out is not None:
            parts.append(f"out={out}")
        if parts:
            return " ".join(parts)
    tot = usage.get("totalTokens") or usage.get("total_tokens")
    if tot is not None:
        return f"total={tot}"
    return _truncate(json.dumps(usage, ensure_ascii=False), 80)


def cmd_watch(args: argparse.Namespace) -> int:
    try:
        validate_job_id(args.job_id)
    except ValueError as exc:
        return _error_json("invalid_job_id", str(exc))

    try:
        timeout_sec = _validate_finite_float("--timeout", args.timeout, min_value=0.0)
        poll_interval_raw = _validate_finite_float(
            "--poll-interval", args.poll_interval, min_value=0.0, allow_zero=False
        )
    except ValueError as exc:
        return _error_json("invalid_argument", str(exc), exit_code=2)

    delegations_dir = get_delegations_dir()
    m = reconcile_manifest_liveness(delegations_dir, args.job_id)
    if m is None:
        return _error_json("job_not_found", f"Job not found: {args.job_id}")

    poll_interval = max(0.05, poll_interval_raw)
    raw_mode = bool(args.raw)

    job_dir = job_dir_for(delegations_dir, args.job_id)
    stream_path = job_dir / "stream.jsonl"
    events_path = job_dir / "events.jsonl"
    backend = str(m.get("backend") or LEGACY_MANIFEST_BACKEND)

    active_tail_path: Optional[Path] = None
    file_offset = 0
    in_text_stream = False
    streamed_item_ids: set = set()

    def _end_text_line() -> None:
        nonlocal in_text_stream
        if in_text_stream:
            sys.stdout.write("\n")
            sys.stdout.flush()
            in_text_stream = False

    def _pick_tail_path(terminal: bool) -> Optional[Path]:
        nonlocal active_tail_path
        if active_tail_path is not None:
            return active_tail_path
        if stream_path.is_file():
            active_tail_path = stream_path
            return active_tail_path
        if backend == "app-server" and not terminal:
            return None
        if events_path.is_file():
            active_tail_path = events_path
            return active_tail_path
        return None

    def _render_formatted_event(ev: Dict[str, Any]) -> None:
        nonlocal in_text_stream
        etype = str(ev.get("type") or "")

        if etype == "agent_message.delta":
            delta = ev.get("delta")
            if isinstance(delta, str) and delta:
                item_id = ev.get("itemId")
                if isinstance(item_id, str) and item_id:
                    streamed_item_ids.add(item_id)
                sys.stdout.write(delta)
                sys.stdout.flush()
                in_text_stream = not delta.endswith("\n")
            return

        if etype == "thread.started":
            _end_text_line()
            tid = ev.get("threadId") or ev.get("thread_id") or ""
            sys.stdout.write(f"[thread] started {tid}\n".rstrip() + "\n")
            sys.stdout.flush()
            return

        if etype == "turn.started":
            _end_text_line()
            tid = ev.get("turnId") or ev.get("turn_id") or ""
            suffix = f" {tid}" if tid else ""
            sys.stdout.write(f"[turn] started{suffix}\n")
            sys.stdout.flush()
            return

        if etype == "item.started":
            _end_text_line()
            label = ev.get("tool") or extract_last_tool_from_event(ev)
            if not label and isinstance(ev.get("item"), dict):
                label = app_server_backend.extract_tool_label_from_v2_item(ev["item"])
            if label:
                sys.stdout.write(f"[tool] start: {label}\n")
                sys.stdout.flush()
            return

        if etype == "item.completed":
            _end_text_line()
            item = ev.get("item")
            if isinstance(item, dict):
                itype = item.get("type")
                item_id = item.get("id")
                if itype in ("agentMessage", "agent_message"):
                    if not (isinstance(item_id, str) and item_id in streamed_item_ids):
                        txt = item.get("text")
                        if isinstance(txt, str) and txt.strip():
                            sys.stdout.write(f"[agent] {_truncate(txt, 200)}\n")
                            sys.stdout.flush()
                    return
                label = (
                    ev.get("tool")
                    or app_server_backend.extract_tool_label_from_v2_item(item)
                    or extract_last_tool_from_event(ev)
                )
                if label:
                    ec = item.get("exitCode")
                    if ec is None:
                        ec = item.get("exit_code")
                    ec_suffix = f" (exit={ec})" if ec is not None else ""
                    sys.stdout.write(f"[tool] done: {label}{ec_suffix}\n")
                    sys.stdout.flush()
            return

        if etype == "turn.plan.updated":
            _end_text_line()
            expl = ev.get("explanation")
            plan = ev.get("plan")
            if isinstance(expl, str) and expl.strip():
                summary = _truncate(expl, 120)
            elif isinstance(plan, list):
                summary = f"{len(plan)} steps"
            else:
                summary = "updated"
            sys.stdout.write(f"[plan] {summary}\n")
            sys.stdout.flush()
            return

        if etype == "turn.diff.updated":
            _end_text_line()
            diff_text = ev.get("diff")
            nlines = len(diff_text.splitlines()) if isinstance(diff_text, str) else 0
            sys.stdout.write(f"[diff] updated ({nlines} lines)\n")
            sys.stdout.flush()
            return

        if etype == "token_usage.updated":
            _end_text_line()
            compact = _format_token_usage_compact(ev.get("tokenUsage"))
            if compact:
                sys.stdout.write(f"[tokens] {compact}\n")
                sys.stdout.flush()
            return

        if etype == "steer":
            _end_text_line()
            if ev.get("ok"):
                msg = _truncate(str(ev.get("message") or ""), 80)
                turn_id = ev.get("turnId") or ""
                sys.stdout.write(f"[steer] sent ({turn_id}): {msg}\n")
            else:
                sys.stdout.write(f"[steer] failed: {ev.get('error') or 'unknown error'}\n")
            sys.stdout.flush()
            return

        if etype == "interrupt":
            _end_text_line()
            status = "sent" if ev.get("ok") else f"failed: {ev.get('error')}"
            sys.stdout.write(f"[interrupt] {status}\n")
            sys.stdout.flush()
            return

        if etype in ("error", "turn.failed"):
            _end_text_line()
            err = ev.get("message") or extract_error_from_event(ev) or "error"
            sys.stdout.write(f"[error] {err}\n")
            sys.stdout.flush()
            return

        if etype == "turn.completed":
            _end_text_line()
            st = ev.get("status") or "completed"
            sys.stdout.write(f"[turn] completed (status={st})\n")
            sys.stdout.flush()
            return

    def _drain_file(terminal: bool) -> None:
        nonlocal file_offset
        target = _pick_tail_path(terminal)
        if target is None or not target.is_file():
            return
        try:
            with target.open("rb") as fh:
                fh.seek(file_offset)
                chunk = fh.read()
        except OSError:
            return
        if not chunk:
            return

        if not terminal:
            last_nl = chunk.rfind(b"\n")
            if last_nl < 0:
                return
            consumable = chunk[: last_nl + 1]
            file_offset += len(consumable)
        else:
            consumable = chunk
            file_offset += len(consumable)

        for raw_line in consumable.splitlines(keepends=True):
            text_line = raw_line.decode("utf-8", errors="replace")
            if raw_mode:
                if text_line.strip():
                    sys.stdout.write(text_line if text_line.endswith("\n") else text_line + "\n")
                    sys.stdout.flush()
                continue
            stripped = text_line.strip()
            if not stripped:
                continue
            try:
                ev = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(ev, dict):
                _render_formatted_event(ev)

    deadline = time.monotonic() + timeout_sec
    while True:
        is_terminal = m.get("state") in TERMINAL_STATES
        _drain_file(terminal=is_terminal)
        if is_terminal:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            _end_text_line()
            sys.stderr.write(
                f"[agy2codex] watch timed out after {timeout_sec:g}s (job={args.job_id} state={m.get('state')})\n"
            )
            sys.stderr.flush()
            return 124
        time.sleep(min(poll_interval, remaining))
        m = reconcile_manifest_liveness(delegations_dir, args.job_id) or m

    final_state = str(m.get("state") or "failed")
    if not raw_mode:
        _end_text_line()
        err_sum = m.get("errorSummary")
        err_suffix = f" error={_truncate(str(err_sum), 120)}" if err_sum else ""
        sys.stdout.write(f"[agy2codex] job={args.job_id} state={final_state}{err_suffix}\n")
        sys.stdout.flush()
    return EXIT_CODE_BY_STATE.get(final_state, 1)


def _interrupt_app_server_if_active(
    manifest: Dict[str, Any],
    *,
    expected_turn_id: Optional[str] = None,
    wait_seconds: float = 2.0,
) -> Dict[str, Any]:
    """Attempt graceful JSON-RPC turn/interrupt over control socket before signal/probe fallback."""
    result: Dict[str, Any] = {
        "attempted": False,
        "ok": False,
        "interrupted": False,
        "terminal": False,
        "turnStatus": None,
        "turnId": None,
        "error": None,
        "code": None,
    }
    if str(manifest.get("backend") or LEGACY_MANIFEST_BACKEND) != "app-server":
        return result
    sock_path = manifest.get("controlSocketPath")
    if not isinstance(sock_path, str) or not sock_path.strip():
        return result
    if not Path(sock_path).exists():
        return result

    result["attempted"] = True
    payload: Dict[str, Any] = {
        "cmd": "interrupt",
        "runId": manifest.get("runId"),
        "requireTerminal": True,
        "waitTimeout": float(wait_seconds),
    }
    eff_turn_id = (
        expected_turn_id
        if isinstance(expected_turn_id, str) and expected_turn_id.strip()
        else _current_run_turn_id(manifest)
    )
    if isinstance(eff_turn_id, str) and eff_turn_id.strip():
        payload["expectedTurnId"] = eff_turn_id.strip()

    try:
        resp = app_server_backend.send_control_command(
            sock_path,
            payload,
            timeout=max(2.5, float(wait_seconds) + 3.0),
        )
    except (app_server_backend.AppServerTransportError, OSError) as exc:
        result["error"] = str(exc)
        return result

    result["ok"] = bool(resp.get("ok"))
    result["interrupted"] = bool(resp.get("interrupted"))
    result["terminal"] = bool(resp.get("terminal"))
    result["turnStatus"] = resp.get("turnStatus")
    result["turnId"] = resp.get("turnId")
    result["error"] = resp.get("error")
    result["code"] = resp.get("code")

    child_pid = manifest.get("childPid")
    child_start = manifest.get("childPidStartTime")
    sup_pid = manifest.get("supervisorPid")
    sup_start = manifest.get("supervisorPidStartTime")
    if isinstance(child_pid, int) and child_pid > 0:
        deadline = time.monotonic() + max(0.1, wait_seconds)
        while (
            time.monotonic() < deadline
            and _inspect_process_identity(child_pid, child_start) == PID_IDENTITY_SAME
        ):
            time.sleep(0.05)
    elif isinstance(sup_pid, int) and sup_pid > 0 and not _is_unix_app_server(
        manifest.get("backend"), manifest.get("appServerUrl")
    ):
        deadline = time.monotonic() + max(0.1, wait_seconds)
        while (
            time.monotonic() < deadline
            and _inspect_process_identity(sup_pid, sup_start) == PID_IDENTITY_SAME
        ):
            time.sleep(0.05)
    return result


def _verify_unix_remote_turn_stopped(
    delegations_dir: Path,
    job_id: str,
    manifest: Dict[str, Any],
    ipc_result: Dict[str, Any],
    *,
    expected_turn_id: Optional[str] = None,
    sup_stopped: bool = True,
    launcher_stopped: bool = True,
) -> Tuple[bool, Optional[str]]:
    """Verify whether a remote unix:// app-server turn is confirmed terminal."""
    app_server_url = manifest.get("appServerUrl")
    sup_pid = manifest.get("supervisorPid")
    sup_start = manifest.get("supervisorPidStartTime")
    expected_run_id = manifest.get("runId")

    # Re-read manifest under lock in case supervisor updated threadId/turnId or finished finalizing
    latest = read_manifest_locked(delegations_dir, job_id) or manifest
    if expected_run_id is not None and latest.get("runId") not in (None, expected_run_id):
        latest = manifest

    thread_id = latest.get("childThreadId") or manifest.get("childThreadId")
    turn_id = (
        _current_run_turn_id(latest, expected_run_id)
        or expected_turn_id
        or _current_run_turn_id(manifest, expected_run_id)
    )
    submit_uncertain = bool(latest.get("remoteTurnSubmitUncertain")) and not bool(turn_id)
    pre_submit_turn_ids = (
        latest.get("preSubmitTurnIds")
        if isinstance(latest.get("preSubmitTurnIds"), list)
        else (
            None
            if "preSubmitTurnIds" in latest
            else (
                manifest.get("preSubmitTurnIds")
                if isinstance(manifest.get("preSubmitTurnIds"), list)
                else None
            )
        )
    )

    ipc_turn_id = ipc_result.get("turnId")
    ipc_turn_matches = (
        not isinstance(ipc_turn_id, str)
        or not ipc_turn_id.strip()
        or turn_id is None
        or ipc_turn_id.strip() == turn_id
    )
    if (
        ipc_result.get("terminal") is True
        and sup_stopped
        and launcher_stopped
        and ipc_turn_matches
        and latest.get("remoteTurnConfirmedTerminal") is not False
        and not submit_uncertain
    ):
        return True, None

    if isinstance(thread_id, str) and thread_id.strip():
        probe = app_server_backend.probe_unix_turn_status(
            str(app_server_url or ""),
            thread_id.strip(),
            turn_id=turn_id.strip() if isinstance(turn_id, str) and turn_id.strip() else None,
            timeout=5.0,
            pre_submit_turn_ids=pre_submit_turn_ids,
            submit_uncertain=submit_uncertain,
        )
        if probe.get("ok") and probe.get("terminal") is True:
            return True, None
        err = probe.get("error") or probe.get("reason") or (
            f"remote turn status={probe.get('turnStatus')!r}, threadStatus={probe.get('threadStatus')!r}"
        )
        return False, str(err)

    # No threadId was ever recorded: safe only if supervisor & launcher are confirmed gone and didn't mark unconfirmed
    latest = read_manifest_locked(delegations_dir, job_id) or latest
    if expected_run_id is not None and latest.get("runId") not in (None, expected_run_id):
        latest = manifest
    if latest.get("remoteTurnConfirmedTerminal") is False or bool(latest.get("remoteTurnSubmitUncertain")):
        return False, "remote turn was marked unconfirmed without threadId"
    if sup_stopped and launcher_stopped and (
        sup_pid is None or _inspect_process_identity(sup_pid, sup_start) == PID_IDENTITY_GONE_OR_REUSED
    ):
        return True, None
    return False, ipc_result.get("error") or "supervisor still alive or identity unknown without confirmed remote turn stop"


def _handoff_snapshot_key(
    manifest: Dict[str, Any], orig_run_id: Optional[str]
) -> Tuple[Any, ...]:
    """Stable identity tuple of all processes/turns registered for a run during start-vs-stop handoff."""
    raw_pre_ids = manifest.get("preSubmitTurnIds")
    pre_ids_key = tuple(raw_pre_ids) if isinstance(raw_pre_ids, list) else None
    return (
        manifest.get("childSpawnPending"), manifest.get("pgid"),
        manifest.get("childPgid"), manifest.get("supervisorPgid"),
        manifest.get("childPid"),
        manifest.get("childPidStartTime"),
        manifest.get("supervisorPid"),
        manifest.get("supervisorPidStartTime"),
        manifest.get("launcherPid"),
        manifest.get("launcherPidStartTime"),
        manifest.get("childThreadId"),
        _current_run_turn_id(manifest, orig_run_id),
        bool(manifest.get("remoteTurnSubmitUncertain")),
        pre_ids_key,
        manifest.get("controlSocketPath"),
    )


def _clear_control_socket_locked(
    delegations_dir: Path,
    job_id: str,
    expected_round: Optional[int],
    expected_run_id: Optional[str],
    *,
    clear_active_turn: bool = True,
    remote_confirmed_terminal: Optional[bool] = None,
    clear_stop_pending: bool = False,
    stop_pending: Optional[bool] = None,
    stop_pending_run_id: Optional[str] = None,
    clear_socket: bool = True,
    unlink_socket: bool = True,
    expected_handoff_key: Optional[Tuple[Any, ...]] = None,
    evidence: Optional[StopEvidence] = None,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Update stop/socket fields under manifest lock; returns (committed, latest_disk)."""
    sock_to_unlink: Optional[Tuple[Optional[str], Any, Optional[str]]] = None
    committed = False
    observed_disk: Optional[Dict[str, Any]] = None

    def _clear(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        nonlocal sock_to_unlink, committed, observed_disk
        observed_disk = dict(disk)
        if expected_round is not None and disk.get("round") != expected_round:
            return None
        if expected_run_id is not None and disk.get("runId") != expected_run_id:
            return None
        if (
            expected_handoff_key is not None
            and _handoff_snapshot_key(disk, expected_run_id) != expected_handoff_key
        ):
            return None
        changed = False
        if clear_socket:
            if disk.get("controlSocketPath") and disk.get("controlSocketStat"):
                sock_to_unlink = (
                    str(disk["controlSocketPath"]),
                    disk["controlSocketStat"],
                    disk.get("runId"),
                )
            if disk.get("controlSocketPath") is not None:
                disk["controlSocketPath"] = None
                changed = True
            if disk.get("controlSocketStat") is not None:
                disk["controlSocketStat"] = None
                changed = True
        if clear_active_turn and disk.get("activeTurnId") is not None:
            disk["activeTurnId"] = None
            changed = True
        if remote_confirmed_terminal is not None:
            if disk.get("remoteTurnConfirmedTerminal") != remote_confirmed_terminal:
                disk["remoteTurnConfirmedTerminal"] = remote_confirmed_terminal
                changed = True
            if remote_confirmed_terminal is True and disk.get("remoteTurnSubmitUncertain"):
                disk["remoteTurnSubmitUncertain"] = False
                changed = True
        if clear_stop_pending or stop_pending is False:
            if disk.get("stopPending") or disk.get("stopPendingRunId") is not None:
                disk["stopPending"] = False
                disk["stopPendingRunId"] = None
                changed = True
        elif stop_pending is True:
            eff_sp_run = (
                stop_pending_run_id if stop_pending_run_id is not None else disk.get("runId")
            )
            if (
                disk.get("stopPending") is not True
                or disk.get("stopPendingRunId") != eff_sp_run
            ):
                disk["stopPending"] = True
                disk["stopPendingRunId"] = eff_sp_run
                changed = True
        if evidence is not None:
            disk["stopEvidence"] = evidence.to_dict()
            if disk.get("abandoned"):
                disk["physicalStopProven"] = workspace.can_release_checkout_writer(evidence)
            changed = True
        committed = True
        observed_disk = dict(disk)
        return disk if changed else None

    try:
        update_manifest_locked(delegations_dir, job_id, _clear)
    except Exception:
        return False, observed_disk
    if committed and unlink_socket and sock_to_unlink is not None:
        _try_unlink_control_socket(
            delegations_dir,
            job_id,
            sock_to_unlink[0],
            sock_to_unlink[1],
            run_id=sock_to_unlink[2],
        )
    return committed, observed_disk


def _stop_job_processes_and_verify(
    delegations_dir: Path,
    job_id: str,
    manifest: Dict[str, Any],
    *,
    is_unix: bool,
    orig_active_turn_id: Optional[str],
    orig_state: Optional[str] = None,
    orig_stop_pending: bool = False,
    child_wait_seconds: float = 1.5,
    include_force_kill_child: bool = False,
    sup_grace_wait: float = 1.0,
    max_handoff_passes: int = 5,
) -> Tuple[bool, bool, Optional[str], bool, Optional[int], bool]:
    """Stop local child/supervisor/launcher (with 3-state identity), converge manifest-locked
    handoff for the same runId, verify remote unix:// stoppage AFTER supervisor stops, and
    atomically commit stop verification under the manifest lock.

    Returns (child_stopped, sup_stopped, probe_err, remote_stopped, latest_child_pid, fenced_out).
    """
    orig_round = manifest.get("round")
    orig_run_id = manifest.get("runId")
    repo_root = _checkout(manifest)
    uses_repo_lock = manifest.get("mode") != "readonly"
    check_launcher = (orig_state == "starting") or bool(orig_stop_pending)

    cur_m: Dict[str, Any] = dict(manifest)
    delivered: Set[int] = set()
    evidence = _stop_evidence(False, is_unix, False, True)
    stopped_child_ids: Set[Tuple[Any, Any]] = set()
    stopped_sup_ids: Set[Tuple[Any, Any]] = set()
    stopped_launcher_ids: Set[Tuple[Any, Any]] = set()

    child_stopped = False
    sup_stopped = True
    remote_stopped = True
    probe_err: Optional[str] = None
    fenced_out = False
    handoff_committed = False

    for _attempt in range(max(1, int(max_handoff_passes))):
        child_pid = cur_m.get("childPid") or cur_m.get("childPgid")
        child_start = cur_m.get("childPidStartTime")
        sup_pid = cur_m.get("supervisorPid") or cur_m.get("supervisorPgid")
        sup_start = cur_m.get("supervisorPidStartTime")
        launcher_pid = cur_m.get("launcherPid")
        launcher_start = cur_m.get("launcherPidStartTime")
        cur_turn_id = _current_run_turn_id(cur_m, orig_run_id) or orig_active_turn_id

        ipc_res = _interrupt_app_server_if_active(
            cur_m, expected_turn_id=cur_turn_id, wait_seconds=2.0
        )

        # 1. Stop local child process (if any)
        child_key = (child_pid, child_start)
        if child_pid is None or child_key in stopped_child_ids:
            local_child_stopped = True
        else:
            local_child_stopped = terminate_pid_gracefully(
                child_pid,
                first_sig=signal.SIGINT,
                wait_seconds=child_wait_seconds,
                fallback_sig=signal.SIGTERM,
                fallback_wait=1.0,
                force_sig=signal.SIGKILL,
                force_wait=0.5,
                delivered_signals=delivered, expected_start_time=child_start,
                started_at=cur_m.get("startedAt"),
            )
            if local_child_stopped:
                stopped_child_ids.add(child_key)

        # 2. Stop supervisor process (if any) BEFORE final remote unix:// probe
        sup_key = (sup_pid, sup_start)
        if sup_pid is None or sup_key in stopped_sup_ids:
            sup_stopped = True
        else:
            if (
                _inspect_process_identity(sup_pid, sup_start) == PID_IDENTITY_SAME
                and (
                    is_unix
                    or include_force_kill_child
                    or str(cur_m.get("backend") or LEGACY_MANIFEST_BACKEND) == "app-server"
                )
            ):
                sup_deadline = time.monotonic() + sup_grace_wait
                while (
                    time.monotonic() < sup_deadline
                    and _inspect_process_identity(sup_pid, sup_start) == PID_IDENTITY_SAME
                ):
                    time.sleep(0.05)
            sup_stopped = terminate_pid_gracefully(
                sup_pid,
                first_sig=signal.SIGTERM,
                wait_seconds=1.0,
                fallback_sig=signal.SIGKILL,
                fallback_wait=0.5,
                delivered_signals=delivered, expected_start_time=sup_start,
                started_at=cur_m.get("startedAt"),
            )
            if sup_stopped:
                stopped_sup_ids.add(sup_key)

        # 3. If still starting without supervisorPid, wait/stop launcherPid before confirming handoff
        launcher_stopped = True
        launcher_key = (launcher_pid, launcher_start)
        if (
            sup_pid is None
            and check_launcher
            and isinstance(launcher_pid, int)
            and launcher_pid > 0
            and launcher_pid != os.getpid()
            and launcher_key not in stopped_launcher_ids
        ):
            l_id = _inspect_process_identity(launcher_pid, launcher_start)
            if l_id == PID_IDENTITY_GONE_OR_REUSED:
                stopped_launcher_ids.add(launcher_key)
            elif l_id == PID_IDENTITY_SAME:
                l_deadline = time.monotonic() + min(1.0, max(0.2, sup_grace_wait))
                while (
                    time.monotonic() < l_deadline
                    and _inspect_process_identity(launcher_pid, launcher_start) == PID_IDENTITY_SAME
                ):
                    peek = read_json_file(manifest_path_for(delegations_dir, job_id))
                    if (
                        peek is not None
                        and peek.get("runId") == orig_run_id
                        and peek.get("supervisorPid") is not None
                    ):
                        break
                    time.sleep(0.05)
                peek = read_json_file(manifest_path_for(delegations_dir, job_id))
                if (
                    peek is not None
                    and peek.get("runId") == orig_run_id
                    and peek.get("supervisorPid") is not None
                ):
                    launcher_stopped = True
                else:
                    launcher_stopped = terminate_pid_gracefully(
                        launcher_pid,
                        first_sig=signal.SIGTERM,
                        wait_seconds=1.0,
                        fallback_sig=signal.SIGKILL,
                        fallback_wait=0.5,
                        delivered_signals=delivered, expected_start_time=launcher_start, private_group=False,
                    )
                    if launcher_stopped:
                        stopped_launcher_ids.add(launcher_key)
            else:
                launcher_stopped = False

        # 4. RE-READ manifest under manifest lock for the SAME orig_run_id!
        latest_m = read_manifest_locked(delegations_dir, job_id)
        if latest_m is None or (
            (orig_round is not None and latest_m.get("round") != orig_round)
            or (orig_run_id is not None and latest_m.get("runId") != orig_run_id)
        ):
            fenced_out = True
            child_stopped = False
            break

        new_child_key = (latest_m.get("childPid"), latest_m.get("childPidStartTime"))
        new_sup_key = (latest_m.get("supervisorPid"), latest_m.get("supervisorPidStartTime"))
        new_launcher_key = (latest_m.get("launcherPid"), latest_m.get("launcherPidStartTime"))

        new_child_appeared = (
            latest_m.get("childPid") is not None
            and new_child_key != child_key
            and new_child_key not in stopped_child_ids
        )
        new_sup_appeared = (
            latest_m.get("supervisorPid") is not None
            and new_sup_key != sup_key
            and new_sup_key not in stopped_sup_ids
        )
        new_launcher_appeared = (
            latest_m.get("supervisorPid") is None
            and check_launcher
            and isinstance(latest_m.get("launcherPid"), int)
            and latest_m.get("launcherPid") > 0
            and latest_m.get("launcherPid") != os.getpid()
            and new_launcher_key != launcher_key
            and new_launcher_key not in stopped_launcher_ids
        )
        if new_child_appeared or new_sup_appeared or new_launcher_appeared:
            cur_m = latest_m
            continue

        # 5. For unix:// app-server, verify remote turn AFTER supervisor & launcher stopped
        #    using the freshly re-read manifest (catching any late threadId / lastTurnId!).
        probe_err = None
        remote_stopped = True
        if is_unix:
            latest_turn_id = _current_run_turn_id(latest_m, orig_run_id) or orig_active_turn_id
            remote_stopped, probe_err = _verify_unix_remote_turn_stopped(
                delegations_dir,
                job_id,
                latest_m,
                ipc_res,
                expected_turn_id=latest_turn_id,
                sup_stopped=sup_stopped,
                launcher_stopped=launcher_stopped,
            )

        if (
            not local_child_stopped
            and sup_stopped
            and child_pid is not None
            and _inspect_process_identity(child_pid, child_start) == PID_IDENTITY_GONE_OR_REUSED
        ):
            local_child_stopped = True
            stopped_child_ids.add(child_key)

        all_local_stopped = bool(local_child_stopped and sup_stopped and launcher_stopped
                                 and not workspace.process_group_live(latest_m))
        evidence = _stop_evidence(all_local_stopped, is_unix, remote_stopped,
                                  killed=signal.SIGKILL in delivered)
        child_stopped = workspace.can_release_checkout_writer(evidence)
        cur_m = latest_m

        if not child_stopped:
            # Check once if a newer PID/turn appeared while we were probing; otherwise stop retrying.
            after_m = read_manifest_locked(delegations_dir, job_id)
            if (
                after_m is not None
                and (orig_round is None or after_m.get("round") == orig_round)
                and (orig_run_id is None or after_m.get("runId") == orig_run_id)
                and _handoff_snapshot_key(after_m, orig_run_id)
                != _handoff_snapshot_key(latest_m, orig_run_id)
            ):
                cur_m = after_m
                continue
            break

        # 6. Atomically commit stop verification under manifest lock ONLY IF snapshot is unchanged!
        verified_key = _handoff_snapshot_key(latest_m, orig_run_id)
        committed, disk_after = _clear_control_socket_locked(
            delegations_dir,
            job_id,
            orig_round,
            orig_run_id,
            clear_active_turn=True,
            remote_confirmed_terminal=(True if is_unix else None),
            clear_stop_pending=True,
            clear_socket=True,
            unlink_socket=sup_stopped,
            expected_handoff_key=verified_key, evidence=evidence,
        )
        if committed:
            handoff_committed = True
            if disk_after is not None:
                cur_m = disk_after
            break

        if disk_after is None or (
            (orig_round is not None and disk_after.get("round") != orig_round)
            or (orig_run_id is not None and disk_after.get("runId") != orig_run_id)
        ):
            fenced_out = True
            child_stopped = False
            break

        # Snapshot mutated under lock (late childPid / supervisorPid / turnId registered) -> loop!
        cur_m = disk_after
        child_stopped = False

    if handoff_committed and not fenced_out:
        if not manifest.get("takeoverPending") and workspace.can_release_checkout_writer(evidence):
            _release_occupancy(delegations_dir, _checkout(cur_m), job_id, manifest.get("mode"),
                               orig_round, orig_run_id)
    else:
        child_stopped = False
        if not fenced_out:
            if probe_err is None and is_unix and not remote_stopped:
                probe_err = "remote turn handoff not confirmed stopped"
            _clear_control_socket_locked(
                delegations_dir,
                job_id,
                orig_round,
                orig_run_id,
                clear_active_turn=False,
                remote_confirmed_terminal=(remote_stopped if is_unix else None),
                stop_pending=True,
                stop_pending_run_id=orig_run_id, evidence=evidence,
                clear_socket=sup_stopped,
                unlink_socket=sup_stopped,
            )
            if uses_repo_lock and isinstance(repo_root, str) and repo_root:
                latest_m = read_manifest_locked(delegations_dir, job_id) or cur_m
                cur_turn = _current_run_turn_id(latest_m, orig_run_id) or orig_active_turn_id
                update_repo_lock_pids(
                    delegations_dir,
                    repo_root,
                    job_id,
                    supervisor_pid=latest_m.get("supervisorPid"),
                    supervisor_pid_start_time=latest_m.get("supervisorPidStartTime"),
                    child_pid=latest_m.get("childPid"),
                    child_pid_start_time=latest_m.get("childPidStartTime"),
                    expected_round=orig_round,
                    expected_run_id=orig_run_id,
                    child_thread_id=latest_m.get("childThreadId"),
                    active_turn_id=cur_turn,
                    last_turn_id=cur_turn,
                    last_turn_run_id=(orig_run_id if cur_turn else None),
                    remote_turn_confirmed_terminal=(False if is_unix else None),
                    remote_turn_submit_uncertain=(
                        bool(latest_m.get("remoteTurnSubmitUncertain")) if is_unix else None
                    ),
                    pre_submit_turn_ids=(
                        latest_m.get("preSubmitTurnIds")
                        if (is_unix and isinstance(latest_m.get("preSubmitTurnIds"), list))
                        else None
                    ),
                    stop_pending=True,
                    stop_pending_run_id=orig_run_id,
                )

    return child_stopped, sup_stopped, probe_err, remote_stopped, cur_m.get("childPid"), fenced_out


def cmd_cancel(args: argparse.Namespace) -> int:
    try:
        validate_job_id(args.job_id)
    except ValueError as exc:
        return _error_json("invalid_job_id", str(exc))
    delegations_dir = get_delegations_dir()
    if not manifest_path_for(delegations_dir, args.job_id).is_file():
        return _error_json("job_not_found", f"Job not found: {args.job_id}")

    cancel_ts = now_iso()
    cancel_snapshot = _job_snapshot(delegations_dir, args.job_id)
    if _checkout(cancel_snapshot):
        workspace.inspect_checkout_state(delegations_dir, _checkout(cancel_snapshot), locked=True)
    already_human_takeover = False
    already_terminal = False
    orig_state: Optional[str] = None
    orig_active_turn_id: Optional[str] = None
    orig_remote_unconfirmed = False
    orig_stop_pending = False

    def _mark_cancelled(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        nonlocal already_human_takeover, already_terminal, orig_state, orig_active_turn_id, orig_remote_unconfirmed, orig_stop_pending
        orig_state = disk.get("state")
        orig_active_turn_id = _current_run_turn_id(disk)
        orig_remote_unconfirmed = (disk.get("remoteTurnConfirmedTerminal") is False
                                   or bool(disk.get("remoteTurnSubmitUncertain"))
                                   or bool(orig_active_turn_id and disk.get("remoteTurnConfirmedTerminal") is not True))
        orig_stop_pending = _has_pending_stop(disk)

        if orig_state == "human_takeover":
            already_human_takeover = True
            return None
        if orig_state in TERMINAL_STATES:
            already_terminal = True
            return None

        is_unix_disk = _is_unix_app_server(disk.get("backend"), disk.get("appServerUrl"))
        disk["state"] = "cancelled"
        disk["phase"] = None
        disk["committedResultRunId"] = None
        disk["stopPending"] = True
        disk["stopPendingRunId"] = disk.get("runId")
        if orig_active_turn_id:
            disk["lastTurnId"] = orig_active_turn_id
            disk["lastTurnRunId"] = disk.get("runId")
        if not is_unix_disk:
            if "activeTurnId" in disk:
                disk["activeTurnId"] = None
        disk["endedAt"] = cancel_ts
        disk["lastEventAt"] = cancel_ts
        return disk

    updated = update_manifest_locked(delegations_dir, args.job_id, _mark_cancelled)
    if updated is None:
        return _error_json("job_not_found", f"Job not found: {args.job_id}")

    if already_human_takeover:
        is_unix_ht = _is_unix_app_server(updated.get("backend"), updated.get("appServerUrl"))
        ht_thread_id = updated.get("childThreadId")
        needs_ht_reprobe = is_unix_ht and (
            orig_remote_unconfirmed
            or bool(updated.get("remoteTurnSubmitUncertain"))
            or (
                orig_stop_pending
                and isinstance(ht_thread_id, str)
                and bool(ht_thread_id.strip())
            )
        )
        if needs_ht_reprobe:
            # Keep refusing cancellation (state stays human_takeover, NEVER signal local PIDs,
            # still exit non-zero with error="already_human_takeover"), but perform a read-only
            # remote re-probe so an earlier unconfirmed takeover can confirm terminal & release lock!
            ht_round = updated.get("round")
            ht_run_id = updated.get("runId")
            ht_turn_id = _current_run_turn_id(updated, ht_run_id) or orig_active_turn_id
            ht_submit_uncertain = bool(updated.get("remoteTurnSubmitUncertain")) and not bool(ht_turn_id)
            ht_pre_ids = (
                updated.get("preSubmitTurnIds")
                if isinstance(updated.get("preSubmitTurnIds"), list)
                else None
            )
            ht_url = updated.get("appServerUrl")
            ht_repo_root = _checkout(updated)
            ht_handoff_key = _handoff_snapshot_key(updated, ht_run_id)

            def _no_unconfirmed_local_pids(m_snap: Dict[str, Any]) -> bool:
                if _is_pid_alive_or_unknown(m_snap.get("childPid"), m_snap.get("childPidStartTime")):
                    return False
                if _is_pid_alive_or_unknown(
                    m_snap.get("supervisorPid"), m_snap.get("supervisorPidStartTime")
                ):
                    return False
                l_pid = m_snap.get("launcherPid")
                if (
                    m_snap.get("supervisorPid") is None
                    and isinstance(l_pid, int)
                    and l_pid > 0
                    and l_pid != os.getpid()
                    and _is_pid_alive_or_unknown(l_pid, m_snap.get("launcherPidStartTime"))
                ):
                    return False
                return True

            probe_confirmed = False
            if isinstance(ht_thread_id, str) and ht_thread_id.strip():
                probe = app_server_backend.probe_unix_turn_status(
                    str(ht_url or ""),
                    ht_thread_id.strip(),
                    turn_id=(
                        ht_turn_id.strip()
                        if isinstance(ht_turn_id, str) and ht_turn_id.strip()
                        else None
                    ),
                    timeout=5.0,
                    pre_submit_turn_ids=ht_pre_ids,
                    submit_uncertain=ht_submit_uncertain,
                )
                if probe.get("ok") and probe.get("terminal") is True:
                    probe_confirmed = True

            committed_reprobe = False
            local_clear = False
            if probe_confirmed:
                def _commit_ht_reprobe(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                    nonlocal committed_reprobe, local_clear
                    if disk.get("state") != "human_takeover":
                        return None
                    if ht_round is not None and disk.get("round") != ht_round:
                        return None
                    if ht_run_id is not None and disk.get("runId") != ht_run_id:
                        return None
                    if _handoff_snapshot_key(disk, ht_run_id) != ht_handoff_key:
                        return None
                    local_clear = _no_unconfirmed_local_pids(disk) and not workspace.process_group_live(disk)
                    disk["remoteTurnConfirmedTerminal"] = True
                    disk["remoteTurnSubmitUncertain"] = False
                    if disk.get("activeTurnId") is not None:
                        disk["activeTurnId"] = None
                    if local_clear and (
                        disk.get("stopPending") or disk.get("stopPendingRunId") is not None
                    ):
                        disk["stopPending"] = False
                        disk["stopPendingRunId"] = None
                    committed_reprobe = True
                    return disk

                update_manifest_locked(delegations_dir, args.job_id, _commit_ht_reprobe)
                if (
                    committed_reprobe
                    and local_clear
                    and not updated.get("takeoverPending")
                    and isinstance(ht_repo_root, str)
                    and ht_repo_root
                ):
                    _release_occupancy(delegations_dir, ht_repo_root, args.job_id, updated.get("mode"),
                                       ht_round, ht_run_id)

            return _error_json(
                "already_human_takeover",
                f"Job '{args.job_id}' is already in human_takeover state; refusing to cancel.",
                exit_code=1,
                jobId=args.job_id,
                state="human_takeover",
                remoteTurnConfirmedTerminal=bool(committed_reprobe),
                childStopped=bool(committed_reprobe and local_clear),
                probeConfirmed=bool(committed_reprobe),
                manifestPath=str(manifest_path_for(delegations_dir, args.job_id)),
            )

        return _error_json(
            "already_human_takeover",
            f"Job '{args.job_id}' is already in human_takeover state; refusing to cancel.",
            exit_code=1,
            jobId=args.job_id,
            state="human_takeover",
            manifestPath=str(manifest_path_for(delegations_dir, args.job_id)),
        )

    is_unix = _is_unix_app_server(updated.get("backend"), updated.get("appServerUrl"))
    repo_root = updated.get("repoRoot")
    is_worktree = bool(updated.get("isWorktree"))
    cancel_round = updated.get("round")
    cancel_run_id = updated.get("runId")
    child_pid = updated.get("childPid")

    if already_terminal:
        # Never signal stale PIDs for normal historical terminal jobs.
        # However, if an earlier cancel/takeover left stopPending for this runId
        # OR ANY terminal unix:// job still has remoteTurnConfirmedTerminal=False
        # (e.g., state='failed' after Unix disconnect), MUST re-probe/re-verify!
        needs_reverify = orig_stop_pending or workspace.process_group_live(updated) or (is_unix and orig_remote_unconfirmed)
        if not needs_reverify:
            out = dict(updated)
            out["ok"] = True
            out["alreadyTerminal"] = True
            out["childStopped"] = True
            out["supervisorStopped"] = True
            out["manifestPath"] = str(manifest_path_for(delegations_dir, args.job_id))
            _emit_json(out)
            return 0

        (
            child_stopped,
            sup_stopped,
            probe_err,
            remote_stopped,
            child_pid,
            _fenced_out,
        ) = _stop_job_processes_and_verify(
            delegations_dir,
            args.job_id,
            updated,
            is_unix=is_unix,
            orig_active_turn_id=orig_active_turn_id,
            orig_state=orig_state,
            orig_stop_pending=orig_stop_pending,
            child_wait_seconds=1.5,
            include_force_kill_child=False,
            sup_grace_wait=1.0,
        )

        final_m = read_json_file(manifest_path_for(delegations_dir, args.job_id)) or updated
        out = dict(final_m)
        out["ok"] = bool(child_stopped)
        out["alreadyTerminal"] = True
        out["childStopped"] = bool(child_stopped)
        out["supervisorStopped"] = bool(sup_stopped and (not updated.get("abandoned") or child_stopped))
        out["manifestPath"] = str(manifest_path_for(delegations_dir, args.job_id))
        if not child_stopped:
            if is_unix and not remote_stopped:
                out["error"] = "remote_turn_not_confirmed_stopped"
                out["message"] = (
                    f"Job '{args.job_id}' remote unix:// turn is still not confirmed stopped"
                    + (f": {probe_err}" if probe_err else ".")
                )
            else:
                out["error"] = "child_still_alive"
                out["message"] = (
                    f"Job '{args.job_id}' original process (childPid={child_pid}) could not be confirmed stopped."
                )
            _emit_json(out)
            return 1
        _emit_json(out)
        return 0

    (
        child_stopped,
        sup_stopped,
        probe_err,
        remote_stopped,
        child_pid,
        _fenced_out,
    ) = _stop_job_processes_and_verify(
        delegations_dir,
        args.job_id,
        updated,
        is_unix=is_unix,
        orig_active_turn_id=orig_active_turn_id,
        orig_state=orig_state,
        orig_stop_pending=orig_stop_pending,
        child_wait_seconds=1.5,
        include_force_kill_child=False,
        sup_grace_wait=1.0,
    )

    final_m = read_json_file(manifest_path_for(delegations_dir, args.job_id)) or updated
    out = dict(final_m)
    out["ok"] = bool(child_stopped)
    out["childStopped"] = child_stopped
    out["supervisorStopped"] = sup_stopped
    out["manifestPath"] = str(manifest_path_for(delegations_dir, args.job_id))
    if not child_stopped:
        if is_unix and not remote_stopped:
            out["error"] = "remote_turn_not_confirmed_stopped"
            out["message"] = (
                f"Job '{args.job_id}' was marked cancelled, but remote unix:// turn could not be confirmed stopped"
                + (f": {probe_err}" if probe_err else ".")
            )
        else:
            out["error"] = "child_still_alive"
            out["message"] = (
                f"Job '{args.job_id}' was marked cancelled, but child process PID {child_pid} is still alive."
            )
        _emit_json(out)
        return 1
    _emit_json(out)
    return 0


def cmd_takeover(args: argparse.Namespace) -> int:
    try:
        validate_job_id(args.job_id)
    except ValueError as exc:
        return _error_json("invalid_job_id", str(exc))
    delegations_dir = get_delegations_dir()
    mpath = manifest_path_for(delegations_dir, args.job_id)
    if not mpath.is_file():
        return _error_json("job_not_found", f"Job not found: {args.job_id}")

    # Validate managed worktree integrity BEFORE takeover/chdir/exec
    pre_m = read_json_file(mpath)
    if pre_m is None:
        return _error_json("job_not_found", f"Job not found: {args.job_id}")
    if getattr(args, "print_only", False):
        _emit_json({"ok": True, "printOnly": True, "jobId": args.job_id,
                    "state": pre_m.get("state"), "workDir": pre_m.get("workDir"),
                    "childThreadId": pre_m.get("childThreadId"), "takeover": pre_m.get("takeover"),
                    "takeoverCommand": build_takeover_command(pre_m.get("childThreadId"))})
        return 0
    pre_m = sync_session_workdir(delegations_dir, args.job_id, pre_m)
    checkout = _checkout(pre_m)
    if not checkout:
        return _error_json("invalid_repo", "Missing takeover checkout")
    if pre_m.get("managedWorktree"):
        wt_ok, wt_reason = app_server_backend.validate_managed_worktree_path(
            str(pre_m.get("repoRoot") or ""),
            delegations_dir,
            args.job_id,
            str(pre_m.get("workDir") or ""), repo_common_dir=pre_m.get("repoCommonDir"),
        )
        if not wt_ok:
            return _error_json(
                "invalid_managed_worktree",
                f"Managed worktree validation failed for job '{args.job_id}': {wt_reason}",
                exit_code=1,
                jobId=args.job_id,
                workDir=pre_m.get("workDir"),
                repoRoot=pre_m.get("repoRoot"),
                reason=wt_reason,
            )

    if workspace.manual_takeover(pre_m):
        return _error_json("human_takeover_active", "Run handback first.", exit_code=2)
    if args.exec_interactive:
        previous_dir = os.getcwd()
        thread = pre_m.get("childThreadId")
        if not isinstance(thread, str) or not thread.strip() or "\0" in thread:
            return _error_json("missing_thread_id", "Missing thread to resume.")
        codex_bin = resolve_codex_bin()
        if not codex_bin:
            return _error_json("codex_not_found", "Could not find codex binary for interactive takeover.")
        if not os.path.isdir(pre_m.get("workDir") or ""):
            return _error_json("invalid_repo", "Missing interactive checkout.")
        child_env = build_child_codex_env()

    # STEP 1: Atomically mark state = human_takeover FIRST before signaling child!
    takeover_ts = now_iso()
    was_already_terminal = False
    orig_state: Optional[str] = None
    orig_active_turn_id: Optional[str] = None
    orig_remote_unconfirmed = False
    orig_stop_pending = False

    def _mark_takeover(disk: Dict[str, Any]) -> Dict[str, Any]:
        nonlocal was_already_terminal, orig_state, orig_active_turn_id, orig_remote_unconfirmed, orig_stop_pending
        if (disk.get("runId") != pre_m.get("runId") or disk.get("round") != pre_m.get("round")
                or _checkout(disk) != checkout):
            raise workspace.CheckoutStateError("Job changed during takeover")
        if workspace.manual_takeover(disk) or (args.exec_interactive and (
                disk.get("childThreadId") != thread or disk.get("workDir") != pre_m["workDir"])):
            raise workspace.CheckoutStateError("Takeover preconditions changed")
        disk["takeoverPending"] = True
        orig_state = disk.get("state")
        was_already_terminal = orig_state in TERMINAL_STATES
        orig_active_turn_id = _current_run_turn_id(disk)
        orig_remote_unconfirmed = (disk.get("remoteTurnConfirmedTerminal") is False
                                   or bool(disk.get("remoteTurnSubmitUncertain"))
                                   or bool(orig_active_turn_id and disk.get("remoteTurnConfirmedTerminal") is not True))
        orig_stop_pending = _has_pending_stop(disk)
        is_unix_disk = _is_unix_app_server(disk.get("backend"), disk.get("appServerUrl"))

        disk["state"] = "human_takeover"
        disk["phase"] = None
        disk["committedResultRunId"] = None
        if not was_already_terminal or orig_stop_pending or (is_unix_disk and orig_remote_unconfirmed):
            disk["stopPending"] = True
            disk["stopPendingRunId"] = disk.get("runId")
        if orig_active_turn_id:
            disk["lastTurnId"] = orig_active_turn_id
            disk["lastTurnRunId"] = disk.get("runId")
        if not is_unix_disk:
            if "activeTurnId" in disk:
                disk["activeTurnId"] = None
        if not was_already_terminal or not disk.get("endedAt"):
            disk["endedAt"] = takeover_ts
        disk["lastEventAt"] = takeover_ts
        disk["errorSummary"] = None
        if disk.get("childThreadId") and not disk.get("takeoverCommand"):
            disk["takeoverCommand"] = build_takeover_command(disk["childThreadId"])
        return disk

    with workspace.checkout_flock(delegations_dir, checkout):
        workspace.check_manual_takeover(delegations_dir, checkout)
        state = workspace.inspect_checkout_state(delegations_dir, checkout)
        if state and (state.takeover or state.quarantine or state.delete_reservation):
            return _error_json("checkout_busy", "Checkout unavailable for takeover.", exit_code=2)
        if (state and state.writer and state.writer.job_id != args.job_id
                and _holder_checker(delegations_dir)(state.writer) != "dead"):
            return _error_json("repo_locked", "Another job owns the checkout.", exit_code=2)
        updated = update_manifest_locked(delegations_dir, args.job_id, _mark_takeover)
    if updated is None:
        return _error_json("job_not_found", f"Job not found: {args.job_id}")

    # Read PIDs & metadata from the locked post-update snapshot to avoid racing _mark_spawned
    is_unix = _is_unix_app_server(updated.get("backend"), updated.get("appServerUrl"))
    child_pid = updated.get("childPid")

    probe_err: Optional[str] = None
    remote_stopped = True
    needs_stop_verification = (
        (not was_already_terminal)
        or orig_stop_pending
        or workspace.process_group_live(updated)
        or (is_unix and orig_remote_unconfirmed)
    )
    if not needs_stop_verification:
        # Normal historical terminal takeover: NEVER signal any stale PID!
        child_stopped = True
    else:
        # STEP 2 & 3: Attempt graceful JSON-RPC turn/interrupt + 3-state PID stop + manifest-locked
        # handoff convergence + post-supervisor remote unix:// verify + fenced repo-lock release.
        (
            child_stopped,
            _sup_stopped,
            probe_err,
            remote_stopped,
            child_pid,
            _fenced_out,
        ) = _stop_job_processes_and_verify(
            delegations_dir,
            args.job_id,
            updated,
            is_unix=is_unix,
            orig_active_turn_id=orig_active_turn_id,
            orig_state=orig_state,
            orig_stop_pending=orig_stop_pending,
            child_wait_seconds=2.0,
            include_force_kill_child=True,
            sup_grace_wait=1.5,
        )

    final_m = read_json_file(manifest_path_for(delegations_dir, args.job_id)) or updated
    final_m = sync_session_workdir(delegations_dir, args.job_id, final_m)
    work_dir = final_m.get("workDir")
    thread_id = final_m.get("childThreadId")
    takeover_cmd = build_takeover_command(thread_id if isinstance(thread_id, str) else None)

    evidence = _stop_evidence(child_stopped, is_unix, remote_stopped, _has_pending_stop(final_m),
                              killed=bool((final_m.get("stopEvidence") or {}).get("killDelivered")))
    child_stopped = workspace.can_launch_takeover_exec(evidence)
    if child_stopped:
        epoch = "tk-" + uuid.uuid4().hex
        pid = os.getpid() if args.exec_interactive else None

        def transition(disk: Dict[str, Any]) -> Dict[str, Any]:
            if disk.get("state") != "human_takeover" or not disk.get("takeoverPending"):
                raise workspace.CheckoutStateError("Takeover request superseded")
            if args.exec_interactive and (disk.get("workDir") != pre_m["workDir"]
                                          or disk.get("childThreadId") != thread):
                raise workspace.CheckoutStateError("Interactive checkout or thread changed")
            state = workspace.transition_writer_to_takeover(
                delegations_dir, checkout, job_id=args.job_id, epoch=epoch,
                kind="exec" if args.exec_interactive else "manual", pid=pid,
                pid_start_time=_get_pid_start_time(pid) if pid else None,
                expected_round=disk.get("round"), expected_run_id=disk.get("runId"),
                liveness_checker=_holder_checker(delegations_dir),
            )
            if disk.get("mode") == "readonly":
                workspace.unregister_checkout_reader(delegations_dir, checkout, args.job_id,
                                                     expected_run_id=disk.get("runId"))
            disk.update(takeover=state.takeover.to_dict(), takeoverPending=False,
                        stopEvidence=evidence.to_dict(), physicalStopProven=True)
            return disk

        final_m = _checkout_update(delegations_dir, updated, transition)

    if args.exec_interactive:
        if not child_stopped:
            if is_unix and not remote_stopped:
                return _error_json(
                    "remote_turn_not_confirmed_stopped",
                    (
                        f"Refusing to exec interactive codex resume: remote unix:// turn for job '{args.job_id}' could not be confirmed stopped"
                        + (f": {probe_err}" if probe_err else ".")
                    ),
                    exit_code=1,
                    jobId=args.job_id,
                    state=final_m.get("state"),
                    childPid=child_pid,
                    childStopped=False,
                    takeoverCommand=takeover_cmd,
                )
            return _error_json(
                "child_still_alive",
                f"Refusing to exec interactive codex resume: old child process PID {child_pid} for job '{args.job_id}' is still alive.",
                exit_code=1,
                jobId=args.job_id,
                state=final_m.get("state"),
                childPid=child_pid,
                childStopped=False,
                takeoverCommand=takeover_cmd,
            )
        try:
            os.chdir(pre_m["workDir"])
            os.execvpe(codex_bin, [codex_bin, "resume", "--all", "--include-non-interactive", thread],
                       child_env)
        except OSError as exc:
            def rollback(disk: Dict[str, Any]) -> Dict[str, Any]:
                if (disk.get("takeover") or {}).get("epoch") != epoch:
                    raise workspace.CheckoutStateError("Takeover epoch changed")
                # This process still owns the failed exec. Only retire this exact epoch.
                workspace.handback_takeover(delegations_dir, checkout, job_id=args.job_id,
                                             epoch=epoch, liveness_checker=lambda _: "dead")
                if pre_m.get("state") in TERMINAL_STATES and not pre_m.get("takeoverPending"):
                    return pre_m
                disk.update(takeover=None, takeoverPending=False, state="cancelled")
                return disk

            _checkout_update(delegations_dir, final_m, rollback)
            return _error_json("exec_failed", str(exc))
        finally:
            os.chdir(previous_dir)

    payload: Dict[str, Any] = {
        "ok": bool(child_stopped),
        "jobId": args.job_id,
        "state": final_m.get("state"),
        "childThreadId": thread_id,
        "takeover": final_m.get("takeover"),
        "epoch": (final_m.get("takeover") or {}).get("epoch"),
        "stopEvidence": evidence.to_dict(),
        "childStopped": child_stopped,
        "workDir": work_dir,
        "takeoverCommand": takeover_cmd,
        "manifestPath": str(manifest_path_for(delegations_dir, args.job_id)),
    }
    if not child_stopped:
        if is_unix and not remote_stopped:
            payload["error"] = "remote_turn_not_confirmed_stopped"
            payload["message"] = (
                f"Job '{args.job_id}' was marked human_takeover, but remote unix:// turn could not be confirmed stopped"
                + (f": {probe_err}" if probe_err else ".")
            )
        else:
            payload["error"] = "child_still_alive"
            payload["message"] = (
                f"Job '{args.job_id}' was marked human_takeover, but child process PID {child_pid} is still alive."
            )
        _emit_json(payload)
        return 1
    _emit_json(payload)
    return 0


def _job_snapshot(root: Path, job: str) -> Dict[str, Any]:
    result = read_json_typed(manifest_path_for(root, job))
    if result.status == "missing":
        raise context.JobNotFoundError(job)
    m = result.data
    if not m or m.get("jobId") != job or m.get("state") not in TERMINAL_STATES | ACTIVE_STATES:
        raise context.ManifestReadError(f"Cannot verify manifest for {job}")
    return m


def _checkout_update(root: Path, snapshot: Dict[str, Any], mutate: Callable) -> Dict[str, Any]:
    """Recheck checkout and run under both locks before changing either object."""
    path = _checkout(snapshot)
    if not path:
        raise ValueError("Missing checkout path")

    def fenced(disk: Dict[str, Any]) -> Dict[str, Any]:
        if (disk.get("runId") != snapshot.get("runId") or disk.get("round") != snapshot.get("round")
                or _checkout(disk) != path or disk.get("jobId") != snapshot["jobId"]):
            raise workspace.CheckoutStateError("Checkout or run changed concurrently")
        return mutate(disk)

    with workspace.checkout_flock(root, path):
        updated = update_manifest_locked(root, snapshot["jobId"], fenced)
        if updated is None:
            raise context.JobNotFoundError(snapshot["jobId"])
        return updated


def cmd_handback(args: argparse.Namespace) -> int:
    root = get_delegations_dir()
    m = _job_snapshot(root, args.job_id)

    def apply(disk: Dict[str, Any]) -> Dict[str, Any]:
        recorded = disk.get("takeover") or {}
        if not isinstance(recorded, dict):
            raise workspace.CheckoutStateError("Invalid takeover record")
        if args.epoch is not None and recorded and recorded.get("epoch") != args.epoch:
            raise workspace.CheckoutStateError("Takeover epoch mismatch")
        if not workspace.handback_takeover(root, _checkout(disk), job_id=args.job_id,
                                           epoch=args.epoch, clear_stale=args.clear_stale):
            # The previous attempt may have retired the holder before writing the manifest.
            if (not workspace.manual_takeover(disk) or disk.get("takeoverPending")
                    or (args.epoch is not None and not recorded.get("epoch"))
                    or (args.clear_stale and recorded.get("kind") != "exec")):
                raise workspace.CheckoutStateError("No matching takeover to hand back")
            if args.clear_stale:
                pid = recorded.get("pid")
                if (type(pid) is not int or not 0 < pid <= 2**31 - 1
                        or _inspect_process_identity(pid, recorded.get("pidStartTime")) != PID_IDENTITY_GONE_OR_REUSED):
                    raise workspace.CheckoutStateError("Cannot confirm exec takeover process has exited")
        disk.update(takeover=None, takeoverPending=False, handedBackAt=now_iso(), state="cancelled")
        return disk

    updated = _checkout_update(root, m, apply)
    _emit_json(dict(updated, ok=True))
    return 0


def cmd_abandon(args: argparse.Namespace) -> int:
    root = get_delegations_dir()
    m = _job_snapshot(root, args.job_id)
    reason = args.reason or "Physical stop unconfirmed"

    def apply(disk: Dict[str, Any]) -> Dict[str, Any]:
        if workspace.manual_takeover(disk):
            raise workspace.CheckoutStateError("Hand back takeover before abandoning")
        record = workspace.set_checkout_quarantine(
            root, _checkout(disk), job_id=args.job_id, reason=reason,
            expected_round=disk.get("round"), expected_run_id=disk.get("runId"),
            remote_thread_id=disk.get("childThreadId"), physical_stop_proven=False,
        )
        if disk.get("mode") == "readonly":
            workspace.unregister_checkout_reader(root, _checkout(disk), args.job_id,
                                                 expected_run_id=disk.get("runId"))
        disk.update(state="cancelled", phase=None, committedResultRunId=None, abandoned=True,
                    stopPending=True, stopPendingRunId=disk.get("runId"),
                    physicalStopProven=False, quarantine=record.quarantine.to_dict(), quarantined=True,
                    takeoverPending=False, endedAt=now_iso(), lastEventAt=now_iso())
        return disk

    updated = _checkout_update(root, m, apply)
    _emit_json(dict(updated, ok=True, warning="Physical stop unproven. Verify before clearing quarantine."))
    return 0


def _clear_quarantine(root: Path, target: str, dry: bool) -> int:
    job = target if JOB_ID_RE.fullmatch(target) and (root / f"{target}.json").is_file() else None
    path = _checkout(_job_snapshot(root, job)) if job else detect_git_info(os.path.realpath(os.path.expanduser(target)))[1]
    if not path:
        raise ValueError("Missing quarantine checkout")
    state = workspace.inspect_checkout_state(root, path, locked=not dry)
    if not state or not state.quarantine or (job and state.quarantine.job_id != job):
        return _error_json("missing_quarantine", "No matching quarantine")
    holder = state.quarantine.job_id

    def clear(disk: Dict[str, Any]) -> Dict[str, Any]:
        if _checkout(disk) != path or disk.get("state") not in TERMINAL_STATES:
            raise workspace.CheckoutStateError("Quarantine checkout mismatch or job active")
        evidence = _terminal_stop_evidence(disk)
        if (not workspace.can_release_checkout_writer(evidence)
                or (not disk.get("supervisorPid") and
                    _is_pid_alive_or_unknown(disk.get("launcherPid"), disk.get("launcherPidStartTime")))):
            raise workspace.CheckoutStateError("Physical stop not confirmed")
        if dry:
            return disk
        if not workspace.clear_checkout_quarantine(root, path, job_id=holder):
            raise workspace.CheckoutStateError("Quarantine changed")
        disk.update(quarantined=False, quarantine=None, quarantineClearedAt=now_iso(),
                    physicalStopProven=True, stopPending=False, stopPendingRunId=None,
                    stopEvidence=evidence.to_dict())
        if _is_unix_app_server(disk.get("backend"), disk.get("appServerUrl")):
            disk.update(remoteTurnConfirmedTerminal=True, remoteTurnSubmitUncertain=False)
        return disk

    m = _job_snapshot(root, holder)
    if dry:
        clear(m)
    else:
        _checkout_update(root, m, clear)
    _emit_json({"ok": True, "jobId": holder, "dryRun": dry, "cleared": not dry})
    return 0


def _deletion_blocker(root: Path, path: str) -> Optional[str]:
    state = workspace.inspect_checkout_state(root, path, locked=False)
    if not state:
        return None
    check = _holder_checker(root)
    if state.quarantine:
        return "quarantined"
    if state.delete_reservation:
        return "delete_reserved"
    if state.takeover and check(state.takeover) != "dead":
        return "active_takeover"
    if state.writer and check(state.writer) != "dead":
        return "active_writer"
    if any(check(r) != "dead" for r in state.readers.values()):
        return "active_readers"
    return None


@contextmanager
def _cleanup_guard(root: Path, job: str, worktree: Optional[str],
                   checkout: Optional[str] = None) -> Iterator[Optional[str]]:
    if not worktree:
        with _spawn_guard(root, checkout, job):
            yield None
        return
    with workspace.checkout_flock(root, worktree):
        try:
            workspace.reserve_checkout_deletion(root, worktree, job_id=job,
                                                liveness_checker=_holder_checker(root))
        except workspace.CheckoutBusyError as exc:
            yield exc.reason
            return
        try:
            with file_flock(manifest_lock_path_for(root, job)):
                yield None
        finally:
            workspace.release_checkout_deletion(root, worktree, job_id=job)


def _inspect_managed_worktree_dry_run(
    repo_root: str,
    delegations_dir: Path,
    job_id: str,
    worktree_path: str,
    *,
    force: bool = False,
    repo_common_dir: Optional[str] = None,
) -> Tuple[bool, str]:
    """Strictly read-only check sharing inspect_managed_worktree_for_cleanup with actual cleanup."""
    return app_server_backend.inspect_managed_worktree_for_cleanup(
        repo_root,
        delegations_dir,
        job_id,
        worktree_path,
        force=force,
        repo_common_dir=repo_common_dir,
    )


def _has_any_recorded_pid(manifest: Dict[str, Any]) -> bool:
    for key in ("supervisorPid", "childPid", "launcherPid"):
        val = manifest.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return True
    return False


def _is_managed_worktree_already_absent(
    repo_root: Optional[str],
    repo_common_dir: Optional[str],
    delegations_dir: Path,
    job_id: str,
    worktree_path: str,
) -> bool:
    """Return True iff the validated managed worktree path does not exist on disk
    (not even as a symlink) AND is not registered in its parent Git repository.
    """
    expected_wt, shape_err = app_server_backend._validate_worktree_path_shape(
        delegations_dir, job_id, worktree_path
    )
    if expected_wt is None or shape_err is not None:
        return False
    if os.path.islink(app_server_backend._strip_trailing_sep(expected_wt)):
        return False
    if expected_wt.exists():
        return False

    prune_target = app_server_backend.resolve_worktree_prune_target(
        repo_root, None, repo_common_dir=repo_common_dir
    )
    if prune_target is not None:
        git_target, is_git_dir = prune_target
        if is_git_dir:
            reg, _ = app_server_backend._list_registered_worktrees(
                git_target, timeout=10.0, is_git_dir=True
            )
        else:
            reg, _ = app_server_backend._list_registered_worktrees(
                git_target, timeout=10.0
            )
        if reg is None or expected_wt in reg:
            return False
    return True


def cmd_cleanup(args: argparse.Namespace) -> int:
    try:
        max_age_hours = _validate_finite_float(
            "--max-age-hours", args.max_age_hours, min_value=0.0
        )
    except ValueError as exc:
        return _error_json("invalid_argument", str(exc), exit_code=2)

    raw_target_jobs = getattr(args, "job", None) or []
    target_jobs: List[str] = []
    seen_target_jobs: Set[str] = set()
    for raw_jid in raw_target_jobs:
        try:
            safe_jid = validate_job_id(str(raw_jid))
        except ValueError as exc:
            return _error_json("invalid_job_id", str(exc))
        if safe_jid not in seen_target_jobs:
            seen_target_jobs.add(safe_jid)
            target_jobs.append(safe_jid)

    targeted_mode = len(target_jobs) > 0
    worktree_only = bool(getattr(args, "worktree_only", False))
    force_worktree = bool(getattr(args, "force_worktree", False))

    delegations_dir = get_delegations_dir()
    max_age_sec = max_age_hours * 3600.0
    dry_run = bool(args.dry_run)
    prune = bool(getattr(args, "prune_git", False))
    if getattr(args, "repair_corrupt_lock", None):
        report = workspace.repair_corrupt_checkout_lock(
            delegations_dir, args.repair_corrupt_lock, dry_run=dry_run,
        )
        _emit_json(report)
        return 0 if report["ok"] else 1
    if getattr(args, "clear_quarantine", None):
        return _clear_quarantine(delegations_dir, args.clear_quarantine, dry_run)
    partial_failures = []
    scan_cutoff = parse_iso(now_iso())
    protected = set()
    for entry in delegations_dir.glob("*.json"):
        snapshot = read_json_file(entry)
        if not snapshot or _protected(snapshot):
            protected.add(entry.stem)
    locks = delegations_dir / "locks"
    checkout_paths = {}
    for entry in sorted([*locks.glob("*.json"), *locks.glob("*.lock")]):
        result = read_json_typed(entry)
        if result.status == "missing":
            continue
        valid, state, detail = parse_checkout_state_record(result.data)
        if not valid or not state:
            raise workspace.CorruptCheckoutLockError(entry, "unknown", result.status, detail or "invalid lock")
        if entry.stem != workspace.checkout_lock_paths(delegations_dir, state.checkout_realpath)[0].stem:
            raise workspace.CorruptCheckoutLockError(entry, state.checkout_realpath, "path_mismatch", "wrong key")
        checkout_paths[state.checkout_realpath] = entry.name
        for holder in [state.writer, state.takeover, state.quarantine, *state.readers.values()]:
            if holder and (holder in (state.takeover, state.quarantine)
                           or _holder_checker(delegations_dir)(holder) != "dead"):
                protected.add(holder.job_id)

    not_found_jobs: List[str] = []
    removed_jobs: List[str] = []
    removed_worktrees: List[str] = []
    orphan_worktrees: List[str] = []
    preserved_worktrees: List[Dict[str, str]] = []
    skipped_jobs: List[Dict[str, str]] = []
    kept_jobs = 0
    removed_locks: List[str] = []
    repos_to_prune: Set[Tuple[str, bool]] = set()

    if not targeted_mode and not worktree_only:
        check = _holder_checker(delegations_dir)
        for checkout, name in checkout_paths.items():
            with workspace.checkout_flock(delegations_dir, checkout) if not dry_run else nullcontext():
                state = workspace.inspect_checkout_state(delegations_dir, checkout, locked=False)
                if not state:
                    continue
                if state.writer and check(state.writer) == "dead":
                    if not dry_run:
                        release_repo_lock(delegations_dir, checkout, state.writer.job_id,
                                          state.writer.round, state.writer.run_id)
                    removed_locks.append(name)
                for reader in state.readers.values():
                    if not dry_run and check(reader) == "dead":
                        workspace.unregister_checkout_reader(delegations_dir, checkout, reader.job_id,
                                                             expected_run_id=reader.run_id)

    def _record_blocked_job(
        cur_m: Dict[str, Any], jid: str, reason: str, *, always_report: bool = False
    ) -> None:
        if always_report or targeted_mode or worktree_only or force_worktree:
            skipped_jobs.append({"jobId": jid, "reason": reason})
            if cur_m.get("managedWorktree"):
                preserved_worktrees.append(
                    {
                        "jobId": jid,
                        "workDir": str(cur_m.get("workDir") or ""),
                        "reason": reason,
                    }
                )

    candidates: List[Tuple[str, Path]] = []
    if targeted_mode:
        for jid in target_jobs:
            entry = manifest_path_for(delegations_dir, jid)
            if not entry.is_file():
                not_found_jobs.append(jid)
                continue
            candidates.append((jid, entry))
    elif delegations_dir.is_dir():
        for entry in sorted(delegations_dir.glob("*.json")):
            jid = entry.stem
            try:
                validate_job_id(jid)
            except ValueError:
                continue
            candidates.append((jid, entry))

    for job_id, entry in candidates:
        if dry_run:
            # Strictly read-only: NEVER call mutating reconcile_manifest_liveness
            # and NEVER create/touch flock files, manifests, locks, or worktrees!
            cur = read_json_file(entry)
            if cur is None:
                if targeted_mode:
                    not_found_jobs.append(job_id)
                continue
            if (cur.get("state") == "human_takeover" or cur.get("takeoverPending")
                    or cur.get("takeover") or cur.get("quarantined")):
                kept_jobs += 1
                _record_blocked_job(cur, job_id, "checkout_protected", always_report=True)
                continue
            now = now_utc()
            is_unix_cur = _is_unix_app_server(cur.get("backend"), cur.get("appServerUrl"))
            if cur.get("state") in ACTIVE_STATES:
                if _is_manifest_process_alive(cur) or not _has_any_recorded_pid(cur):
                    kept_jobs += 1
                    _record_blocked_job(cur, job_id, "job_active")
                    continue
                if cur.get("state") == "starting" and cur.get("supervisorPid") is None:
                    start_ref = parse_iso(cur.get("lastEventAt")) or parse_iso(cur.get("startedAt"))
                    if start_ref and (now - start_ref).total_seconds() < 2.0:
                        kept_jobs += 1
                        _record_blocked_job(cur, job_id, "job_active")
                        continue
                # Dead-supervisor active job: would be reconciled to failed at `now`
                if is_unix_cur and (
                    cur.get("childThreadId")
                    or cur.get("remoteTurnConfirmedTerminal") is False
                    or bool(cur.get("remoteTurnSubmitUncertain"))
                ):
                    cur_turn_id = _current_run_turn_id(cur)
                    if _is_unix_turn_still_active_or_unknown(
                        cur.get("appServerUrl"),
                        cur.get("childThreadId"),
                        cur_turn_id,
                        pre_submit_turn_ids=cur.get("preSubmitTurnIds"),
                        submit_uncertain=(
                            bool(cur.get("remoteTurnSubmitUncertain")) and cur_turn_id is None
                        ),
                    ):
                        kept_jobs += 1
                        _record_blocked_job(
                            cur,
                            job_id,
                            "remote_turn_not_confirmed_stopped",
                            always_report=True,
                        )
                        continue
                age_sec = 0.0
            else:
                if cur.get("state") not in TERMINAL_STATES:
                    kept_jobs += 1
                    _record_blocked_job(cur, job_id, "job_not_terminal")
                    continue
                evidence = _terminal_stop_evidence(cur)
                if not workspace.can_release_checkout_writer(evidence):
                    kept_jobs += 1
                    remote = evidence.tree_verdict == "gone"
                    reason = "remote_turn_not_confirmed_stopped" if remote else "process_alive"
                    _record_blocked_job(cur, job_id, reason, always_report=remote)
                    continue
                ref_dt = parse_iso(cur.get("endedAt")) or parse_iso(cur.get("lastEventAt"))
                if ref_dt is None:
                    try:
                        ref_dt = datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc)
                    except OSError:
                        ref_dt = now
                age_sec = (now - ref_dt).total_seconds()

            if (not targeted_mode) and age_sec < max_age_sec:
                kept_jobs += 1
                continue

            if worktree_only and not cur.get("managedWorktree"):
                kept_jobs += 1
                if targeted_mode:
                    skipped_jobs.append({"jobId": job_id, "reason": "not_managed_worktree"})
                continue

            if cur.get("managedWorktree"):
                wt_dir = cur.get("workDir")
                wt_repo = cur.get("repoRoot")
                wt_common = cur.get("repoCommonDir")
                wt_repo_str = wt_repo if isinstance(wt_repo, str) else ""
                wt_common_str = wt_common if isinstance(wt_common, str) and wt_common else None
                if not (isinstance(wt_dir, str) and wt_dir and (wt_repo_str or wt_common_str)):
                    reason = "invalid_worktree_metadata"
                    preserved_worktrees.append(
                        {
                            "jobId": job_id,
                            "workDir": str(wt_dir or ""),
                            "reason": reason,
                        }
                    )
                    skipped_jobs.append({"jobId": job_id, "reason": reason})
                    kept_jobs += 1
                    continue

                already_cleaned = bool(
                    isinstance(cur.get("worktreeCleanedAt"), str)
                    and cur["worktreeCleanedAt"].strip()
                    and _is_managed_worktree_already_absent(
                        wt_repo_str, wt_common_str, delegations_dir, job_id, wt_dir
                    )
                )
                if already_cleaned:
                    if worktree_only:
                        kept_jobs += 1
                        if targeted_mode:
                            skipped_jobs.append(
                                {"jobId": job_id, "reason": "worktree_already_cleaned"}
                            )
                        continue
                    removed_jobs.append(job_id)
                    continue

                reason = _deletion_blocker(delegations_dir, wt_dir)
                if reason:
                    kept_jobs += 1
                    _record_blocked_job(cur, job_id, reason, always_report=True)
                    continue
                ok_wt, reason = app_server_backend.inspect_managed_worktree_for_cleanup(
                    wt_repo_str,
                    delegations_dir,
                    job_id,
                    wt_dir,
                    force=force_worktree,
                    repo_common_dir=wt_common_str,
                )
                if not ok_wt:
                    if force_worktree and _is_managed_worktree_already_absent(
                        wt_repo_str, wt_common_str, delegations_dir, job_id, wt_dir
                    ):
                        if worktree_only:
                            kept_jobs += 1
                            skipped_jobs.append(
                                {"jobId": job_id, "reason": "worktree_already_missing"}
                            )
                            continue
                        removed_jobs.append(job_id)
                        continue
                    preserved_worktrees.append(
                        {
                            "jobId": job_id,
                            "workDir": str(wt_dir),
                            "reason": reason,
                        }
                    )
                    skipped_jobs.append({"jobId": job_id, "reason": reason})
                    kept_jobs += 1
                    continue
                removed_worktrees.append(str(Path(wt_dir).resolve()))

            if worktree_only:
                kept_jobs += 1
            else:
                removed_jobs.append(job_id)
            continue

        # Real (non-dry-run) cleanup path
        raw_pre = read_json_file(entry)
        if raw_pre is None:
            if targeted_mode:
                not_found_jobs.append(job_id)
            continue
        # Never reconcile/clean an active manifest that has no recorded PIDs at all
        if raw_pre.get("state") in ACTIVE_STATES and not _has_any_recorded_pid(raw_pre):
            kept_jobs += 1
            _record_blocked_job(raw_pre, job_id, "job_active")
            continue

        m = reconcile_manifest_liveness(delegations_dir, job_id)
        if m is None:
            if targeted_mode:
                not_found_jobs.append(job_id)
            continue
        if m.get("state") in ACTIVE_STATES:
            kept_jobs += 1
            _record_blocked_job(m, job_id, "job_active")
            continue
        observed_round = m.get("round")
        observed_run_id = m.get("runId")

        wt_path = m.get("workDir") if m.get("managedWorktree") else None
        checkout = _checkout(m)
        with _cleanup_guard(delegations_dir, job_id, wt_path, checkout) as blocker:
            if blocker:
                kept_jobs += 1
                _record_blocked_job(m, job_id, blocker, always_report=True)
                continue
            cur = read_json_file(entry)
            if cur is None:
                continue
            if (cur.get("state") == "human_takeover" or cur.get("takeoverPending")
                    or cur.get("takeover") or cur.get("quarantined")
                    or (cur.get("managedWorktree") and cur.get("workDir") != wt_path)):
                kept_jobs += 1
                _record_blocked_job(cur, job_id, "checkout_protected", always_report=True)
                continue
            if cur.get("state") not in TERMINAL_STATES:
                kept_jobs += 1
                _record_blocked_job(cur, job_id, "job_active")
                continue
            if (cur.get("round") != observed_round or cur.get("runId") != observed_run_id
                    or _checkout(cur) != checkout):
                kept_jobs += 1
                _record_blocked_job(cur, job_id, "job_changed_concurrently")
                continue
            evidence = _terminal_stop_evidence(cur)
            if not workspace.can_release_checkout_writer(evidence):
                kept_jobs += 1
                remote = evidence.tree_verdict == "gone"
                reason = "remote_turn_not_confirmed_stopped" if remote else "process_alive"
                _record_blocked_job(cur, job_id, reason, always_report=remote)
                continue
            now = now_utc()
            ref_dt = parse_iso(cur.get("endedAt")) or parse_iso(cur.get("lastEventAt"))
            if ref_dt is None:
                try:
                    ref_dt = datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc)
                except OSError:
                    ref_dt = now
            age_sec = (now - ref_dt).total_seconds()
            if (not targeted_mode) and age_sec < max_age_sec:
                kept_jobs += 1
                continue

            if worktree_only and not cur.get("managedWorktree"):
                kept_jobs += 1
                if targeted_mode:
                    skipped_jobs.append({"jobId": job_id, "reason": "not_managed_worktree"})
                continue

            if cur.get("managedWorktree"):
                wt_dir = cur.get("workDir")
                wt_repo = cur.get("repoRoot")
                wt_common = cur.get("repoCommonDir")
                wt_repo_str = wt_repo if isinstance(wt_repo, str) else ""
                wt_common_str = wt_common if isinstance(wt_common, str) and wt_common else None
                if not (isinstance(wt_dir, str) and wt_dir and (wt_repo_str or wt_common_str)):
                    reason = "invalid_worktree_metadata"
                    preserved_worktrees.append(
                        {
                            "jobId": job_id,
                            "workDir": str(wt_dir or ""),
                            "reason": reason,
                        }
                    )
                    skipped_jobs.append({"jobId": job_id, "reason": reason})
                    kept_jobs += 1
                    continue

                already_cleaned = bool(
                    isinstance(cur.get("worktreeCleanedAt"), str)
                    and cur["worktreeCleanedAt"].strip()
                    and _is_managed_worktree_already_absent(
                        wt_repo_str, wt_common_str, delegations_dir, job_id, wt_dir
                    )
                )
                if already_cleaned:
                    if worktree_only:
                        kept_jobs += 1
                        if targeted_mode:
                            skipped_jobs.append(
                                {"jobId": job_id, "reason": "worktree_already_cleaned"}
                            )
                        continue
                else:
                    ok_wt, reason = app_server_backend.remove_managed_worktree(
                        wt_repo_str,
                        delegations_dir,
                        job_id,
                        wt_dir,
                        force=force_worktree,
                        prune_repo=prune,
                        repo_common_dir=wt_common_str,
                    )
                    if not ok_wt:
                        if force_worktree and _is_managed_worktree_already_absent(
                            wt_repo_str, wt_common_str, delegations_dir, job_id, wt_dir
                        ):
                            if worktree_only:
                                if not cur.get("worktreeCleanedAt"):
                                    cur["worktreeCleanedAt"] = now_iso()
                                    atomic_write_json(entry, cur)
                                kept_jobs += 1
                                skipped_jobs.append(
                                    {"jobId": job_id, "reason": "worktree_already_missing"}
                                )
                                continue
                        else:
                            # PRESERVE BOTH worktree directory AND job manifest/job_dir!
                            preserved_worktrees.append(
                                {
                                    "jobId": job_id,
                                    "workDir": str(wt_dir),
                                    "reason": reason,
                                }
                            )
                            skipped_jobs.append({"jobId": job_id, "reason": reason})
                            kept_jobs += 1
                            continue
                    else:
                        removed_worktrees.append(str(Path(wt_dir).resolve()))

                if worktree_only:
                    cur["worktreeCleanedAt"] = now_iso()
                    atomic_write_json(entry, cur)
                    kept_jobs += 1
                    continue

            if cur.get("controlSocketPath") and cur.get("controlSocketStat"):
                _try_unlink_control_socket(
                    delegations_dir,
                    job_id,
                    str(cur["controlSocketPath"]),
                    cur["controlSocketStat"],
                    run_id=cur.get("runId"),
                )

            if checkout and not wt_path:
                state = workspace.inspect_checkout_state(delegations_dir, checkout)
                reader = state.readers.get(job_id) if state else None
                if reader:
                    if (not observed_run_id or reader.run_id != observed_run_id
                            or _holder_checker(delegations_dir)(reader) != "dead"):
                        kept_jobs += 1
                        _record_blocked_job(cur, job_id, "active_readers", always_report=True)
                        continue
                    workspace.unregister_checkout_reader(delegations_dir, checkout, job_id,
                                                         expected_run_id=observed_run_id)
            report = workspace.delete_job_manifest_then_dir(entry, job_dir_for(delegations_dir, job_id))
            partial_failures.extend(report["partialFailures"])
            if report["manifestDeleted"]:
                removed_jobs.append(job_id)
            else:
                kept_jobs += 1

    # Full-cleanup orphan worktree discovery (and removal under --force-worktree)
    if (not targeted_mode) and delegations_dir.is_dir():
        worktrees_root = delegations_dir / "worktrees"
        if (
            worktrees_root.exists()
            and not os.path.islink(app_server_backend._strip_trailing_sep(worktrees_root))
            and worktrees_root.is_dir()
        ):
            known_manifest_ids: Set[str] = set()
            known_manifest_workdirs: Set[str] = set()
            for mf in delegations_dir.glob("*.json"):
                known_manifest_ids.add(mf.stem)
                md = read_json_file(mf)
                if isinstance(md, dict):
                    wd = md.get("workDir")
                    if isinstance(wd, str) and wd.strip():
                        try:
                            known_manifest_workdirs.add(str(Path(wd).resolve()))
                        except OSError:
                            pass

            active_lock_job_ids = protected
            for wt_entry in sorted(worktrees_root.iterdir()):
                wt_name = wt_entry.name
                try:
                    validate_job_id(wt_name)
                except ValueError:
                    continue
                if wt_name in known_manifest_ids or wt_name in active_lock_job_ids:
                    continue
                if os.path.islink(app_server_backend._strip_trailing_sep(wt_entry)):
                    if dry_run or force_worktree:
                        preserved_worktrees.append(
                            {
                                "jobId": wt_name,
                                "workDir": str(wt_entry),
                                "reason": "symlink_rejected",
                            }
                        )
                    continue
                if not wt_entry.is_dir():
                    continue
                wt_resolved = wt_entry.resolve()
                if str(wt_resolved) in known_manifest_workdirs:
                    continue

                if dry_run:
                    reason = _deletion_blocker(delegations_dir, str(wt_resolved))
                    if reason:
                        preserved_worktrees.append({"jobId": wt_name, "workDir": str(wt_resolved),
                                                    "reason": reason})
                        continue
                    dot_kind, _gd, _cd = app_server_backend._discover_worktree_dotgit_info(
                        wt_resolved
                    )
                    if dot_kind == "symlink":
                        preserved_worktrees.append(
                            {
                                "jobId": wt_name,
                                "workDir": str(wt_resolved),
                                "reason": "symlink_rejected",
                            }
                        )
                        continue
                    if dot_kind == "standalone_repo":
                        preserved_worktrees.append(
                            {
                                "jobId": wt_name,
                                "workDir": str(wt_resolved),
                                "reason": "standalone_repo_rejected",
                            }
                        )
                        continue
                    orphan_worktrees.append(str(wt_resolved))
                    if force_worktree:
                        removed_worktrees.append(str(wt_resolved))
                elif force_worktree:
                    with _cleanup_guard(delegations_dir, wt_name, str(wt_resolved)) as blocker:
                        if blocker:
                            preserved_worktrees.append({"jobId": wt_name, "workDir": str(wt_resolved),
                                                        "reason": blocker})
                            continue
                        if manifest_path_for(delegations_dir, wt_name).exists():
                            continue
                        if not wt_entry.exists() and not os.path.islink(
                            app_server_backend._strip_trailing_sep(wt_entry)
                        ):
                            continue
                        ok_o, reason_o, common_o = (
                            app_server_backend.remove_orphan_worktree_dir(
                                delegations_dir, wt_name, prune_repo=prune
                            )
                        )
                        if ok_o:
                            orphan_worktrees.append(str(wt_resolved))
                            removed_worktrees.append(str(wt_resolved))
                            if common_o is not None:
                                repos_to_prune.add((str(common_o), True))
                        else:
                            preserved_worktrees.append(
                                {
                                    "jobId": wt_name,
                                    "workDir": str(wt_resolved),
                                    "reason": reason_o,
                                }
                            )
                            skipped_jobs.append({"jobId": wt_name, "reason": reason_o})

    if not dry_run and prune and repos_to_prune:
        for repo_target_str, is_git_dir_flag in sorted(repos_to_prune):
            app_server_backend.prune_repo_worktrees(
                repo_target_str, is_git_dir=is_git_dir_flag
            )

    if not targeted_mode and not worktree_only:
        receipts = ReceiptStore(delegations_dir).prune_expired_receipts(
            max_age_sec, protected, dry_run=dry_run, scan_cutoff=scan_cutoff,
            is_protected=_is_manifest_process_alive,
        )
    else:
        receipts = dict(removed=[], preserved=[], corrupt=[], errors=[], dryRun=dry_run)

    _emit_json(
        {
            "ok": not partial_failures,
            "partialFailures": partial_failures,
            "receipts": receipts,
            "prunedReceipts": receipts["removed"],
            "dryRun": dry_run,
            "maxAgeHours": max_age_hours,
            "worktreeOnly": worktree_only,
            "forceWorktree": force_worktree,
            "targetJobs": target_jobs,
            "notFoundJobs": not_found_jobs,
            "removedJobs": removed_jobs,
            "removedWorktrees": removed_worktrees,
            "orphanWorktrees": orphan_worktrees,
            "preservedWorktrees": preserved_worktrees,
            "skipped": skipped_jobs,
            "removedLocks": removed_locks,
            "keptJobs": kept_jobs,
        }
    )
    return 1 if partial_failures else 0


def cmd_supervise(args: argparse.Namespace) -> int:
    try:
        validate_job_id(args.job_id)
    except ValueError:
        return 1
    return run_supervisor(
        delegations_dir=Path(args.delegations_dir),
        job_id=args.job_id,
        round_num=args.round,
        cmd_json_path=Path(args.cmd_json),
        expected_run_id=getattr(args, "run_id", None),
    )


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy2codex",
        description=(
            "Delegate scoped coding tasks from Antigravity (agy) to OpenAI Codex CLI.\n"
            "wait exit codes: 0=done|need_parent_input|human_takeover, 1=failed|integrity error, "
            "2=blocked, 3=cancelled, 124=timeout."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_models = sub.add_parser(
        "models",
        help="Show agy2codex default model, config.toml settings, visible Codex models, efforts, and aliases",
    )
    p_models.add_argument("--json", action="store_true", help="Output JSON")
    p_models.set_defaults(func=cmd_models)

    launch = argparse.ArgumentParser(add_help=False)
    launch.add_argument("--title", help="Short human-readable job title")
    launch.add_argument(
        "--model",
        help=(
            f"Model slug, short alias (sol/astra/terra/luna), or 'config'/'inherit' for ~/.codex/config.toml. "
            f"Omit to use agy2codex default ({DEFAULT_DELEGATE_MODEL}, overridable via AGY2CODEX_DEFAULT_MODEL)."
        ),
    )
    launch.add_argument(
        "--effort",
        help=(
            "Reasoning effort (low/medium/high/xhigh/max/ultra/persistent, or 'config'/'inherit'). "
            "Omit to use AGY2CODEX_DEFAULT_EFFORT (if set) or inherit ~/.codex/config.toml."
        ),
    )
    launch.add_argument(
        "--fast",
        action="store_true",
        help="Enable Codex Fast mode (service_tier='priority'). Fast mode is OFF by default.",
    )
    launch.add_argument(
        "--no-fast",
        action="store_true",
        help="Explicitly force Fast mode off (service_tier='default'), overriding env or ~/.codex/config.toml.",
    )
    launch.add_argument(
        "--service-tier",
        metavar="TIER",
        help=(
            "Codex service tier (fast/priority, flex, standard/default/off/none, or 'config'/'inherit' for "
            f"~/.codex/config.toml). Omit to use agy2codex default ({DEFAULT_DELEGATE_SERVICE_TIER}, "
            "overridable via AGY2CODEX_DEFAULT_SERVICE_TIER)."
        ),
    )
    launch.add_argument(
        "--app-server-url",
        metavar="URL",
        help=(
            "Optional Codex app-server transport URL ('stdio://' default or "
            "'unix:///path/to/socket')"
        ),
    )
    launch.add_argument(
        "--disable-plugin",
        action="append",
        default=None,
        metavar="PLUGIN_ID",
        help="Record a disabled plugin preference for app-server turns (repeatable; app-server only; does not guarantee capability isolation)",
    )
    launch.add_argument(
        "--worktree",
        action="store_true",
        help="Run in a separate Git worktree",
    )
    launch.add_argument(
        "--image",
        action="append",
        default=[],
        help="Attach image file (repeatable)",
    )
    launch.add_argument(
        "--parent",
        help="Parent AGY conversation ID (auto-read from ANTIGRAVITY_CONVERSATION_ID if omitted)",
    )
    launch.add_argument(
        "--root-parent",
        help="Root AGY conversation ID (auto-read from ANTIGRAVITY_ROOT_CONVERSATION_ID if omitted)",
    )
    launch.add_argument(
        "--max-rounds",
        type=int,
        default=3,
        help="Escalation round cap metadata (default: 3)",
    )
    launch.add_argument(
        "--start-wait",
        type=float,
        default=10.0,
        help="Max seconds to wait for thread.started before returning (default: 10.0)",
    )
    launch.add_argument("--allow-foreign-worktree", action="store_true",
                        help="Allow targeting a different job's managed checkout")
    launch.add_argument("--request-id", help="Idempotency key for this command")
    p_start = sub.add_parser("start", parents=[launch], help="Start a detached Codex delegation job")
    p_start.add_argument("--repo", required=True, help="Target repository/working directory")
    p_start.add_argument("--spec", help="Path to Markdown spec file")
    p_start.add_argument("--prompt", help="Inline prompt text")
    p_start.add_argument("--mode", choices=SUPPORTED_MODES, default="yolo", help="Default yolo")
    p_start.set_defaults(func=cmd_start)

    handoff = sub.add_parser("handoff", parents=[launch], help="Transfer verified rounds to a fresh thread")
    fork = sub.add_parser("fork", parents=[launch], help="Fork an app-server thread at a completed turn")
    for command in (handoff, fork):
        command.add_argument("source_job_id")
        inputs = command.add_mutually_exclusive_group(required=True)
        for name in ("--message", "--message-file", "--spec"):
            inputs.add_argument(name)
        command.add_argument("--repo", help="Target checkout (defaults to source workDir)")
        command.add_argument("--mode", choices=SUPPORTED_MODES, help="Defaults to source mode")
        command.set_defaults(func=cmd_derive)
    for command in (p_start, handoff):
        command.add_argument("--backend", help="app-server or exec")
        command.add_argument("--include-pitfalls", default="off", metavar="off|job:ID|same-lineage")
    fork.add_argument("--at-turn", help="Completed turn ID (default latest completed)")
    handoff.add_argument("--from-round", type=int, help="Include history through this round")
    handoff.add_argument("--max-handoff-tokens", type=int, default=16000)
    handoff.add_argument("--max-handoff-bytes", type=int, default=64000)
    handoff.add_argument("--cmd-tail", type=int, default=2000)
    handoff.add_argument("--dry-run", action="store_true", help="Preview the exact bundle without dispatch")

    read = sub.add_parser("read", help="Read scoped history without changing job state")
    read.add_argument("job_id")
    read.add_argument("--round", type=int)
    read.add_argument("--from-round", type=int, help="Upper inclusive round bound")
    read.add_argument("--view", choices=("summary", "items", "commands", "diff", "result"), default="summary")
    read.add_argument("--item", help="Item ID or scoped pointer")
    read.add_argument("--cmd-tail", type=int, default=2000)
    read.add_argument("--max-bytes", type=int)
    read.add_argument("--json", action="store_true")
    read.set_defaults(func=cmd_read)

    p_status = sub.add_parser("status", help="Show job manifest JSON")
    p_status.add_argument("job_id", help="Delegation job ID")
    p_status.set_defaults(func=cmd_status)

    p_list = sub.add_parser("list", help="List delegation jobs")
    p_list.add_argument("--active", action="store_true", help="Show only active jobs")
    p_list.add_argument("--parent", help="Filter by parent/root conversation ID")
    p_list.set_defaults(func=cmd_list)

    p_wait = sub.add_parser(
        "wait",
        help="Wait until job enters terminal state and print manifest + result + gitDiffStat JSON",
    )
    p_wait.add_argument("job_id", help="Delegation job ID")
    p_wait.add_argument(
        "--timeout", type=float, default=600.0, help="Timeout in seconds (default: 600)"
    )
    p_wait.add_argument(
        "--poll-interval",
        type=float,
        default=0.25,
        help="Manifest poll interval in seconds (default: 0.25)",
    )
    p_wait.add_argument(
        "--heartbeat",
        type=float,
        default=0.0,
        help="Emit periodic compact progress lines to stderr every N seconds (default: 0 = disabled)",
    )
    p_wait.set_defaults(func=cmd_wait)

    p_resume = sub.add_parser(
        "resume", help="Resume an existing Codex delegation thread for another round"
    )
    p_resume.add_argument("job_id", help="Delegation job ID")
    p_resume.add_argument("--message", help="Inline reply message to Codex")
    p_resume.add_argument("--message-file", help="Path to file containing reply message")
    p_resume.add_argument(
        "--spec",
        help="Alias for --message-file (path to file containing reply/follow-up spec)",
    )
    p_resume.add_argument(
        "--model",
        help="Override model slug, alias, or 'config'/'inherit' for this round",
    )
    p_resume.add_argument("--effort", help="Override reasoning effort for this round")
    p_resume.add_argument(
        "--fast",
        action="store_true",
        help="Enable Codex Fast mode (service_tier='priority') for this round",
    )
    p_resume.add_argument(
        "--no-fast",
        action="store_true",
        help="Disable Codex Fast mode (service_tier='default') for this round",
    )
    p_resume.add_argument(
        "--service-tier",
        metavar="TIER",
        help=(
            "Override service tier (fast/priority, flex, standard/default/off/none, or 'config'/'inherit') "
            "for this round. Omit to preserve the previous round's setting."
        ),
    )
    p_resume.add_argument(
        "--image", action="append", default=[], help="Attach image file (repeatable)"
    )
    p_resume.add_argument(
        "--app-server-url",
        metavar="URL",
        help="Override Codex app-server transport URL for this round ('stdio://' or 'unix:///path/to/socket')",
    )
    p_resume.add_argument(
        "--disable-plugin",
        action="append",
        default=None,
        metavar="PLUGIN_ID",
        help="Replace disabled plugin preference for this app-server round (repeatable; app-server only; omit to preserve previous round; does not guarantee capability isolation)",
    )
    p_resume.add_argument(
        "--clear-disabled-plugins",
        action="store_true",
        help="Explicitly clear carried-over disabledPluginIds (sends []) for this app-server round",
    )
    p_resume.add_argument(
        "--force",
        action="store_true",
        help="Allow legacy human_takeover recovery. Active holders require handback.",
    )
    p_resume.add_argument(
        "--start-wait",
        type=float,
        default=10.0,
        help="Max seconds to wait for child spawn (default: 10.0)",
    )
    p_resume.set_defaults(func=cmd_resume)

    p_steer = sub.add_parser(
        "steer",
        help="Inject a live mid-turn steering message into an active app-server job",
    )
    p_steer.add_argument("job_id", help="Delegation job ID")
    p_steer.add_argument("--message", help="Inline steering message")
    p_steer.add_argument("--message-file", help="Path to file containing steering message")
    p_steer.add_argument(
        "--spec",
        help="Alias for --message-file (path to file containing steering message)",
    )
    p_steer.add_argument(
        "--image", action="append", default=[], help="Attach image file (repeatable)"
    )
    p_steer.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="Control IPC timeout in seconds (default: 10.0)",
    )
    p_steer.set_defaults(func=cmd_steer)

    p_watch = sub.add_parser(
        "watch",
        help="Stream live progress from stream.jsonl / events.jsonl until job finishes",
    )
    p_watch.add_argument("job_id", help="Delegation job ID")
    p_watch.add_argument(
        "--timeout", type=float, default=600.0, help="Timeout in seconds (default: 600)"
    )
    p_watch.add_argument(
        "--poll-interval",
        type=float,
        default=0.25,
        help="Polling interval in seconds (default: 0.25)",
    )
    p_watch.add_argument(
        "--raw",
        action="store_true",
        help="Emit raw JSONL event lines verbatim instead of formatted progress",
    )
    p_watch.set_defaults(func=cmd_watch)

    p_cancel = sub.add_parser("cancel", help="Cancel a job and release its repo lock")
    p_cancel.add_argument("job_id", help="Delegation job ID")
    p_cancel.set_defaults(func=cmd_cancel)

    p_takeover = sub.add_parser(
        "takeover",
        help="Atomically mark human_takeover, stop child safely, and emit/exec codex resume",
    )
    p_takeover.add_argument("job_id", help="Delegation job ID")
    p_takeover.add_argument(
        "--exec",
        dest="exec_interactive",
        action="store_true",
        help="Replace current process with interactive `codex resume`",
    )
    p_takeover.add_argument("--print-only", action="store_true", help="Preview without stopping or locking")
    p_takeover.set_defaults(func=cmd_takeover)
    for command in (p_resume, p_steer):
        command.add_argument("--request-id", help="Idempotency key for this command")
    handback = sub.add_parser("handback", help="Explicitly return a takeover checkout")
    handback.add_argument("job_id")
    handback.add_argument("--epoch")
    handback.add_argument("--clear-stale", action="store_true", help="Only release a proven-dead exec holder")
    handback.set_defaults(func=cmd_handback)
    abandon = sub.add_parser("abandon", help="Cancel logically and quarantine an unverified checkout")
    abandon.add_argument("job_id")
    abandon.add_argument("--reason")
    abandon.set_defaults(func=cmd_abandon)

    p_cleanup = sub.add_parser(
        "cleanup", help="Prune old finished job manifests, artifacts, worktrees, and stale locks"
    )
    p_cleanup.add_argument(
        "--max-age-hours",
        type=float,
        default=24.0,
        help="Remove finished jobs older than N hours (default: 24; bypassed when --job is set)",
    )
    p_cleanup.add_argument(
        "--job",
        action="append",
        default=None,
        metavar="JOB_ID",
        help="Target specific finished job ID(s) immediately, bypassing --max-age-hours (repeatable)",
    )
    p_cleanup.add_argument(
        "--worktree-only",
        action="store_true",
        help="Remove managed worktrees while keeping job artifacts and history",
    )
    p_cleanup.add_argument(
        "--force-worktree",
        action="store_true",
        help="Allow removal of dirty/detached-unreferenced managed worktrees (and orphan worktree dirs on full cleanup); never touches active jobs",
    )
    p_cleanup.add_argument(
        "--dry-run", action="store_true", help="Report what would be removed without deleting"
    )
    p_cleanup.add_argument("--prune-git", action="store_true", help="Also prune repository-wide Git worktree metadata")
    repair = p_cleanup.add_mutually_exclusive_group()
    repair.add_argument("--repair-corrupt-lock", metavar="REPO")
    repair.add_argument("--clear-quarantine", metavar="REPO_OR_JOB")
    p_cleanup.set_defaults(func=cmd_cleanup)

    # Internal detached supervisor subcommand
    p_sup = sub.add_parser("_supervise", help=argparse.SUPPRESS)
    p_sup.add_argument("--delegations-dir", required=True)
    p_sup.add_argument("--job-id", required=True)
    p_sup.add_argument("--round", type=int, required=True)
    p_sup.add_argument("--cmd-json", required=True)
    p_sup.add_argument("--run-id", default=None)
    p_sup.set_defaults(func=cmd_supervise)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(_invoke(args))
    except RepoLockError as exc:
        return _error_json("repo_locked", str(exc), exit_code=2,
                           blockingJobId=exc.blocking_job_id, repoRoot=exc.repo_root)
    except workspace.CorruptCheckoutLockError as exc:
        return _error_json("corrupt_checkout_lock", str(exc), lockPath=str(exc.lock_path))
    except workspace.CheckoutStateError as exc:
        return _error_json(getattr(exc, "reason", "checkout_error"), str(exc), exit_code=2)
    except context.JobNotFoundError as exc:
        return _error_json("job_not_found", f"Job not found: {exc}")
    except context.ManifestReadError as exc:
        return _error_json("invalid_manifest", str(exc))
    except context.HandoffBudgetExceededError as exc:
        return _error_json("handoff_budget_exceeded", str(exc), diagnostics=exc.diagnostics)
    except (ValueError, OSError, ReceiptError) as exc:
        return _error_json("invalid_argument", str(exc))


if __name__ == "__main__":
    sys.exit(main())
