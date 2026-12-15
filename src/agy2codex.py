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
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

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
RESULT_SCHEMA_SOURCE = SUPPORT_DIR / "result.schema.json"

TERMINAL_STATES = frozenset(
    {"done", "need_parent_input", "blocked", "failed", "human_takeover", "cancelled"}
)
ACTIVE_STATES = frozenset({"starting", "running"})
PROTECTED_EXTERNAL_STATES = frozenset({"human_takeover", "cancelled"})
VALID_RESULT_STATUSES = frozenset({"done", "need_parent_input", "blocked", "failed"})
KNOWN_ALIAS_FAMILIES = ("sol", "astra", "terra", "luna")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
GIT_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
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
WORKDIR_DISCOVERY_MIN_INTERVAL = 0.5
WORKDIR_DISCOVERY_MAX_ATTEMPTS = 12

EXIT_CODE_BY_STATE = {
    "done": 0,
    "need_parent_input": 0,
    "human_takeover": 0,
    "failed": 1,
    "blocked": 2,
    "cancelled": 3,
}

PROTOCOL_FOOTER_START = """
---
DELEGATION CONTRACT (PARENT: AGY -> WORKER: CODEX):
- You are executing a scoped task delegated by a parent orchestrator agent (`agy`).
- NEVER ask the end user directly. If you need clarification, missing context, or a design decision, finish this turn with `status: "need_parent_input"` and put your concise question in `question_for_parent` (with concrete choices in `options`).
- If you hit an unrecoverable external blocker, finish with `status: "blocked"` and set `blocker_reason`.
- Run the requested verification commands and record each in `verification`.
- Your final response MUST strictly match the provided JSON output schema.
""".strip()

PROTOCOL_FOOTER_RESUME = """
---
PARENT FOLLOW-UP CONTRACT:
- Continue from the existing session using the parent's reply above.
- If you still need parent input, return `status: "need_parent_input"` with `question_for_parent`.
- Your final response MUST strictly match the provided JSON output schema.
""".strip()


# ---------------------------------------------------------------------------
# Time, atomic I/O, and process helpers
# ---------------------------------------------------------------------------


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return now_utc().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts or not isinstance(ts, str):
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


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


def atomic_write_json(path: Path, data: Any) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, payload)


def read_json_file(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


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


def terminate_pid_gracefully(
    pid: Optional[int],
    first_sig: int = signal.SIGINT,
    wait_seconds: float = 2.0,
    fallback_sig: Optional[int] = signal.SIGTERM,
    fallback_wait: float = 1.0,
    force_sig: Optional[int] = signal.SIGKILL,
    force_wait: float = 0.5,
) -> bool:
    """Escalate signals gracefully: first_sig -> fallback_sig -> force_sig.

    Returns True if process is dead (or already dead), False if still alive.
    """
    if not is_pid_alive(pid) or pid is None or pid == os.getpid():
        return True

    stages: List[Tuple[Optional[int], float]] = [
        (first_sig, wait_seconds),
        (fallback_sig, fallback_wait),
        (force_sig, force_wait),
    ]
    for sig, wait_s in stages:
        if sig is None:
            continue
        if not is_pid_alive(pid):
            return True
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return True
        except OSError:
            return not is_pid_alive(pid)

        deadline = time.monotonic() + max(0.0, wait_s)
        while time.monotonic() < deadline:
            if not is_pid_alive(pid):
                return True
            time.sleep(0.05)

    return not is_pid_alive(pid)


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


def build_child_codex_env(base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    src = os.environ if base_env is None else base_env
    return {k: v for k, v in src.items() if k not in SCRUBBED_CHILD_ENV_VARS}


def manifest_path_for(delegations_dir: Path, job_id: str) -> Path:
    safe_id = validate_job_id(job_id)
    return delegations_dir / f"{safe_id}.json"


def job_dir_for(delegations_dir: Path, job_id: str) -> Path:
    safe_id = validate_job_id(job_id)
    return delegations_dir / "jobs" / safe_id


def manifest_lock_path_for(delegations_dir: Path, job_id: str) -> Path:
    return job_dir_for(delegations_dir, job_id) / "manifest.lock"


def repo_lock_paths(delegations_dir: Path, repo_root: str) -> Tuple[Path, Path]:
    canonical = os.path.realpath(repo_root)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    locks_dir = delegations_dir / "locks"
    return locks_dir / f"{digest}.lock", locks_dir / f"{digest}.lock.flock"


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
    default_effort = (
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
        "defaultModel": default_model,
        "codexConfigModel": codex_config_model,
        "defaultEffort": default_effort,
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
    """Resolve model & effort using agy2codex default model and config.toml effort inheritance.

    Default model is DEFAULT_DELEGATE_MODEL ("gpt-6.3-astra"), overridable via
    AGY2CODEX_DEFAULT_MODEL (fallback: DELEGATE_CODEX_DEFAULT_MODEL; set to
    "config" or "inherit" to inherit ~/.codex/config.toml).
    Passing requested_model="config" or "inherit" also inherits ~/.codex/config.toml's model.
    Reasoning effort inherits ~/.codex/config.toml when omitted and clamps gracefully if the
    resolved non-inherited model does not support that level.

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
    default_effort: Optional[str] = info["defaultEffort"]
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
        if supported_efforts and req_effort not in supported_efforts:
            if clamp_effort_if_unsupported:
                fallback_effort = (
                    supported_efforts[-1]
                    if req_effort in ("persistent", "ultra", "max", "xhigh")
                    else (model_meta.get("defaultReasoningLevel") or supported_efforts[0])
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
    else:
        effective_effort = default_effort
        inherited_effort = True
        # If the resolved non-inherited model (default or explicit) doesn't support config.toml's
        # default effort (e.g. config has 'ultra' while gpt-6-luna only supports up to 'max'), clamp cleanly.
        if (
            not inherited_model
            and effective_effort
            and supported_efforts
            and effective_effort not in supported_efforts
        ):
            fallback_effort = (
                supported_efforts[-1]
                if effective_effort in ("persistent", "ultra", "max", "xhigh")
                else (model_meta.get("defaultReasoningLevel") or supported_efforts[0])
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
            ["git", "-C", repo_dir, *args],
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
    rc_root, root_out = run_git(work_dir, ["rev-parse", "--show-toplevel"])
    if rc_root != 0 or not root_out:
        return False, os.path.realpath(work_dir), None
    rc_head, head_out = run_git(work_dir, ["rev-parse", "HEAD"])
    base_commit = head_out if rc_head == 0 and head_out else None
    return True, os.path.realpath(root_out), base_commit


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


def _is_lock_holder_alive(
    delegations_dir: Path, lock_data: Dict[str, Any]
) -> bool:
    blocking_job_id = lock_data.get("jobId")
    if isinstance(blocking_job_id, str) and blocking_job_id:
        try:
            m = read_json_file(manifest_path_for(delegations_dir, blocking_job_id))
        except ValueError:
            m = None
        if m is not None and m.get("state") in TERMINAL_STATES:
            return False
        if m is not None:
            for pid_key in ("supervisorPid", "childPid"):
                if is_pid_alive(m.get(pid_key)):
                    return True

    for pid_key in ("supervisorPid", "childPid", "ownerPid"):
        if is_pid_alive(lock_data.get(pid_key)):
            return True
    return False


def acquire_repo_lock(
    delegations_dir: Path,
    repo_root: str,
    job_id: str,
    owner_pid: Optional[int] = None,
) -> Dict[str, Any]:
    lock_path, flock_path = repo_lock_paths(delegations_dir, repo_root)
    recovered_stale_from: Optional[str] = None

    with file_flock(flock_path):
        if lock_path.exists():
            existing = read_json_file(lock_path) or {}
            existing_job = str(existing.get("jobId") or "unknown")
            if existing_job != job_id and _is_lock_holder_alive(delegations_dir, existing):
                raise RepoLockError(existing_job, repo_root, existing)
            if existing_job != job_id:
                recovered_stale_from = existing_job

        payload: Dict[str, Any] = {
            "jobId": job_id,
            "repoRoot": os.path.realpath(repo_root),
            "ownerPid": owner_pid if owner_pid is not None else os.getpid(),
            "supervisorPid": None,
            "childPid": None,
            "acquiredAt": now_iso(),
            "recoveredStaleFrom": recovered_stale_from,
        }
        atomic_write_json(lock_path, payload)
        return payload


def update_repo_lock_pids(
    delegations_dir: Path,
    repo_root: str,
    job_id: str,
    supervisor_pid: Optional[int] = None,
    child_pid: Optional[int] = None,
) -> None:
    lock_path, flock_path = repo_lock_paths(delegations_dir, repo_root)
    with file_flock(flock_path):
        existing = read_json_file(lock_path)
        if not existing or existing.get("jobId") != job_id:
            return
        if supervisor_pid is not None:
            existing["supervisorPid"] = supervisor_pid
            existing["ownerPid"] = supervisor_pid
        if child_pid is not None:
            existing["childPid"] = child_pid
        existing["updatedAt"] = now_iso()
        atomic_write_json(lock_path, existing)


def release_repo_lock(delegations_dir: Path, repo_root: str, job_id: str) -> bool:
    lock_path, flock_path = repo_lock_paths(delegations_dir, repo_root)
    with file_flock(flock_path):
        existing = read_json_file(lock_path)
        if not existing:
            return False
        if existing.get("jobId") != job_id:
            return False
        try:
            lock_path.unlink()
            return True
        except OSError:
            return False


# ---------------------------------------------------------------------------
# Manifest management (atomic + race-safe)
# ---------------------------------------------------------------------------


def build_takeover_command(thread_id: Optional[str]) -> Optional[str]:
    if not thread_id:
        return None
    return f"codex resume --all --include-non-interactive {thread_id}"


def update_manifest_locked(
    delegations_dir: Path,
    job_id: str,
    mutator: Any,
) -> Optional[Dict[str, Any]]:
    """Atomically read-modify-write a job manifest under per-job flock."""
    mpath = manifest_path_for(delegations_dir, job_id)
    lpath = manifest_lock_path_for(delegations_dir, job_id)
    with file_flock(lpath):
        current = read_json_file(mpath)
        if current is None:
            return None
        updated = mutator(current)
        if updated is None:
            return current
        atomic_write_json(mpath, updated)
        return updated


def reconcile_manifest_liveness(
    delegations_dir: Path, job_id: str, startup_grace_seconds: float = 2.0
) -> Optional[Dict[str, Any]]:
    """Verify live PIDs for active manifests; cleanly fail crashed supervisors."""
    mpath = manifest_path_for(delegations_dir, job_id)
    current = read_json_file(mpath)
    if current is None:
        return None
    if current.get("state") not in ACTIVE_STATES:
        return current

    sup_pid = current.get("supervisorPid")
    child_pid = current.get("childPid")
    if is_pid_alive(sup_pid) or is_pid_alive(child_pid):
        return current

    # Give a brand-new or resuming 'starting' job without supervisorPid a tiny grace window
    if current.get("state") == "starting" and sup_pid is None:
        ref_dt = parse_iso(current.get("lastEventAt")) or parse_iso(current.get("startedAt"))
        if ref_dt and (now_utc() - ref_dt).total_seconds() < startup_grace_seconds:
            return current

    def _mark_crashed(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if disk.get("state") not in ACTIVE_STATES:
            return None
        if is_pid_alive(disk.get("supervisorPid")) or is_pid_alive(disk.get("childPid")):
            return None
        if disk.get("state") == "starting" and disk.get("supervisorPid") is None:
            disk_ref = parse_iso(disk.get("lastEventAt")) or parse_iso(disk.get("startedAt"))
            if disk_ref and (now_utc() - disk_ref).total_seconds() < startup_grace_seconds:
                return None
        disk["state"] = "failed"
        disk["endedAt"] = now_iso()
        disk["lastEventAt"] = disk["endedAt"]
        if not disk.get("errorSummary"):
            disk["errorSummary"] = (
                "Supervisor and child Codex process are no longer running"
            )
        return disk

    updated = update_manifest_locked(delegations_dir, job_id, _mark_crashed)
    if updated and updated.get("state") == "failed" and not updated.get("isWorktree"):
        repo_root = updated.get("repoRoot")
        if isinstance(repo_root, str) and repo_root:
            release_repo_lock(delegations_dir, repo_root, job_id)
    return updated


# ---------------------------------------------------------------------------
# JSONL event parsing & result contract validation
# ---------------------------------------------------------------------------


def _truncate(text: str, max_len: int = 64) -> str:
    collapsed = re.sub(r"\s+", " ", text).strip()
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 1].rstrip() + "…"


def _unwrap_shell_command(cmd: str) -> str:
    s = cmd.strip()
    # Unwrap `/bin/zsh -lc "..."` or `/bin/bash -c '...'`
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
    """Ensure manifest.workDir reflects Codex's actual rollout cwd (e.g. managed worktree)."""
    tid = manifest.get("childThreadId")
    if not isinstance(tid, str) or not tid.strip():
        return manifest
    discovered = discover_codex_session_cwd(tid, allow_full_scan=allow_full_scan)
    if not discovered:
        return manifest
    current_wd = manifest.get("workDir")
    if isinstance(current_wd, str) and os.path.realpath(current_wd) == discovered:
        return manifest

    def _set_wd(disk: Dict[str, Any]) -> Dict[str, Any]:
        disk["workDir"] = discovered
        return disk

    updated = update_manifest_locked(delegations_dir, job_id, _set_wd)
    return updated or manifest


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


def validate_result_payload(data: Any) -> Tuple[bool, Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(data, dict):
        return False, None, "Result is not a JSON object"
    status = data.get("status")
    if status not in VALID_RESULT_STATUSES:
        return False, None, f"Invalid status '{status}'; expected one of {sorted(VALID_RESULT_STATUSES)}"
    if not isinstance(data.get("summary"), str):
        return False, None, "Missing or non-string 'summary'"
    if not isinstance(data.get("files_changed"), list):
        return False, None, "Missing or non-list 'files_changed'"
    if not isinstance(data.get("verification"), list):
        return False, None, "Missing or non-list 'verification'"
    q = data.get("question_for_parent")
    if q is not None and not isinstance(q, str):
        return False, None, "'question_for_parent' must be string or null"
    if not isinstance(data.get("options"), list):
        return False, None, "Missing or non-list 'options'"
    b = data.get("blocker_reason")
    if b is not None and not isinstance(b, str):
        return False, None, "'blocker_reason' must be string or null"
    return True, data, None


def load_and_validate_result_file(path: Path) -> Tuple[bool, Optional[Dict[str, Any]], Optional[str]]:
    if not path.is_file():
        return False, None, f"Result file missing: {path}"
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return False, None, f"Could not read result file: {exc}"
    if not raw:
        return False, None, "Result file is empty"
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        return False, None, f"Invalid JSON in result file: {exc}"
    return validate_result_payload(parsed)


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


def run_supervisor(
    delegations_dir: Path,
    job_id: str,
    round_num: int,
    cmd_json_path: Path,
) -> int:
    job_dir = job_dir_for(delegations_dir, job_id)
    cmd_spec = read_json_file(cmd_json_path)
    if not cmd_spec:
        return 1

    argv: List[str] = cmd_spec["argv"]
    cwd: str = cmd_spec["cwd"]
    prompt_file = Path(cmd_spec["promptFile"])
    result_file = Path(cmd_spec["resultFile"])
    latest_result_file = job_dir / "result.json"
    events_file = Path(cmd_spec["eventsFile"])
    master_events_file = job_dir / "events.jsonl"
    stderr_file = Path(cmd_spec["stderrFile"])
    repo_root: str = cmd_spec["repoRoot"]
    is_worktree: bool = bool(cmd_spec.get("isWorktree"))

    child_proc: Optional[subprocess.Popen[str]] = None

    def _handle_sigterm(signum: int, _frame: Any) -> None:
        if child_proc is not None and child_proc.poll() is None:
            try:
                child_proc.send_signal(signal.SIGTERM)
            except OSError:
                pass

    signal.signal(signal.SIGTERM, _handle_sigterm)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    # Check whether manifest was already cancelled/taken over before we even spawn
    initial_manifest = read_json_file(manifest_path_for(delegations_dir, job_id))
    if initial_manifest and initial_manifest.get("state") in PROTECTED_EXTERNAL_STATES:
        if not is_worktree:
            release_repo_lock(delegations_dir, repo_root, job_id)
        return 0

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
            if disk.get("state") in PROTECTED_EXTERNAL_STATES:
                return None
            disk["state"] = "failed"
            disk["endedAt"] = now_iso()
            disk["lastEventAt"] = disk["endedAt"]
            disk["errorSummary"] = f"Supervisor failed to open I/O files: {exc}"
            return disk

        update_manifest_locked(delegations_dir, job_id, _fail_open)
        if not is_worktree:
            release_repo_lock(delegations_dir, repo_root, job_id)
        return 1

    try:
        child_proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=build_child_codex_env(),
            stdin=prompt_fh,
            stdout=subprocess.PIPE,
            stderr=stderr_fh,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except OSError as exc:
        prompt_fh.close()
        stderr_fh.close()

        def _fail_spawn(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            if disk.get("state") in PROTECTED_EXTERNAL_STATES:
                return None
            disk["state"] = "failed"
            disk["endedAt"] = now_iso()
            disk["lastEventAt"] = disk["endedAt"]
            disk["errorSummary"] = f"Failed to spawn codex: {exc}"
            return disk

        update_manifest_locked(delegations_dir, job_id, _fail_spawn)
        if not is_worktree:
            release_repo_lock(delegations_dir, repo_root, job_id)
        return 1

    # Child owns inherited FDs now
    prompt_fh.close()

    sup_pid = os.getpid()
    c_pid = child_proc.pid
    finalized = False

    try:
        def _mark_spawned(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            disk["supervisorPid"] = sup_pid
            disk["childPid"] = c_pid
            if disk.get("state") not in PROTECTED_EXTERNAL_STATES:
                disk["state"] = "running"
                disk["lastEventAt"] = now_iso()
            return disk

        update_manifest_locked(delegations_dir, job_id, _mark_spawned)
        if not is_worktree:
            update_repo_lock_pids(
                delegations_dir, repo_root, job_id, supervisor_pid=sup_pid, child_pid=c_pid
            )

        last_flush_monotonic = 0.0
        last_discover_monotonic = 0.0
        discover_attempts = 0
        allow_full_workdir_scan = round_num > 1
        last_tool: Optional[str] = None
        seen_thread_id: Optional[str] = None
        discovered_work_dir: Optional[str] = None
        stream_error: Optional[str] = None
        last_agent_message_text: Optional[str] = None
        dirty_tool = False

        def _maybe_discover_workdir(force: bool = False) -> bool:
            nonlocal discovered_work_dir, last_discover_monotonic, discover_attempts
            if discovered_work_dir is not None or not seen_thread_id:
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

            def _apply(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                changed = False
                if tid_snap and not disk.get("childThreadId"):
                    disk["childThreadId"] = tid_snap
                    disk["takeoverCommand"] = build_takeover_command(tid_snap)
                    changed = True
                if wd_snap and disk.get("workDir") != wd_snap:
                    disk["workDir"] = wd_snap
                    changed = True
                if disk.get("state") in PROTECTED_EXTERNAL_STATES:
                    # Preserve external human_takeover / cancelled state unconditionally
                    return disk if changed else None
                if tool_snap is not None:
                    disk["lastTool"] = tool_snap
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

                if event.get("type") == "item.completed":
                    item = event.get("item")
                    if isinstance(item, dict) and item.get("type") == "agent_message":
                        txt = item.get("text")
                        if isinstance(txt, str) and txt.strip():
                            last_agent_message_text = txt.strip()

                if immediate:
                    _flush_progress(force=True)
                elif dirty_tool:
                    _flush_progress(force=False)

        exit_code = child_proc.wait()
        stderr_fh.close()

        # Validate result.json (or fallback to last agent_message JSON if -o wasn't flushed)
        valid_result, parsed_result, result_err = load_and_validate_result_file(result_file)
        if not valid_result and last_agent_message_text:
            try:
                candidate = json.loads(last_agent_message_text)
                ok_cand, parsed_cand, _ = validate_result_payload(candidate)
                if ok_cand and parsed_cand is not None:
                    atomic_write_json(result_file, parsed_cand)
                    valid_result, parsed_result, result_err = True, parsed_cand, None
            except ValueError:
                pass

        if valid_result and parsed_result is not None:
            atomic_write_json(latest_result_file, parsed_result)

        _maybe_discover_workdir(force=True)
        final_ts = now_iso()

        def _finalize(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            if seen_thread_id and not disk.get("childThreadId"):
                disk["childThreadId"] = seen_thread_id
                disk["takeoverCommand"] = build_takeover_command(seen_thread_id)
            if discovered_work_dir and disk.get("workDir") != discovered_work_dir:
                disk["workDir"] = discovered_work_dir
            if last_tool is not None:
                disk["lastTool"] = last_tool

            # CRITICAL RACE GUARD: NEVER overwrite human_takeover or cancelled!
            if disk.get("state") in PROTECTED_EXTERNAL_STATES:
                if not disk.get("endedAt"):
                    disk["endedAt"] = final_ts
                return disk

            if valid_result and parsed_result is not None and exit_code >= 0:
                r_status = parsed_result["status"]
                disk["state"] = r_status
                disk["resultPath"] = str(result_file)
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
                if exit_code < 0:
                    sig_num = -exit_code
                    disk["errorSummary"] = (
                        stream_error
                        or f"Codex terminated by signal {sig_num}"
                    )
                else:
                    tail_err = _read_tail_error(stderr_file)
                    disk["errorSummary"] = (
                        stream_error
                        or tail_err
                        or result_err
                        or f"Codex exited with code {exit_code} without valid result.json"
                    )

            disk["endedAt"] = final_ts
            disk["lastEventAt"] = final_ts
            return disk

        update_manifest_locked(delegations_dir, job_id, _finalize)
        finalized = True
        return 0
    except Exception as exc:
        if child_proc is not None and child_proc.poll() is None:
            terminate_pid_gracefully(
                child_proc.pid,
                first_sig=signal.SIGTERM,
                wait_seconds=1.0,
                fallback_sig=signal.SIGKILL,
                fallback_wait=0.5,
            )
            try:
                child_proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        if not finalized:
            err_msg = _truncate(f"Supervisor unexpected error: {exc}", 240)

            def _fail_unexpected(disk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                if disk.get("state") in PROTECTED_EXTERNAL_STATES:
                    if not disk.get("endedAt"):
                        disk["endedAt"] = now_iso()
                    return disk
                disk["state"] = "failed"
                disk["endedAt"] = now_iso()
                disk["lastEventAt"] = disk["endedAt"]
                if not disk.get("errorSummary"):
                    disk["errorSummary"] = err_msg
                return disk

            try:
                update_manifest_locked(delegations_dir, job_id, _fail_unexpected)
            except Exception:
                pass
        return 1
    finally:
        if child_proc is not None and child_proc.poll() is None:
            terminate_pid_gracefully(
                child_proc.pid,
                first_sig=signal.SIGTERM,
                wait_seconds=1.0,
                fallback_sig=signal.SIGKILL,
                fallback_wait=0.5,
            )
            try:
                child_proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        if child_proc is not None and child_proc.stdout is not None:
            try:
                child_proc.stdout.close()
            except OSError:
                pass
        try:
            stderr_fh.close()
        except OSError:
            pass
        if not is_worktree:
            try:
                release_repo_lock(delegations_dir, repo_root, job_id)
            except Exception:
                pass


def spawn_detached_supervisor(
    delegations_dir: Path,
    job_id: str,
    round_num: int,
    cmd_json_path: Path,
) -> int:
    job_dir = job_dir_for(delegations_dir, job_id)
    sup_log = job_dir / "supervisor.log"
    sup_argv = [
        sys.executable,
        str(Path(__file__).resolve()),
        "_supervise",
        "--delegations-dir",
        str(delegations_dir),
        "--job-id",
        job_id,
        "--round",
        str(round_num),
        "--cmd-json",
        str(cmd_json_path),
    ]
    with sup_log.open("ab") as log_fh:
        proc = subprocess.Popen(
            sup_argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log_fh,
            start_new_session=True,
            close_fds=True,
        )
    return proc.pid


# ---------------------------------------------------------------------------
# Helpers for CLI commands
# ---------------------------------------------------------------------------


def _emit_json(data: Any, stream: Any = None) -> None:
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
        shutil.copyfile(str(RESULT_SCHEMA_SOURCE), str(target))
    else:
        # Embedded fallback in case invoked from an isolated path
        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "status",
                "summary",
                "files_changed",
                "verification",
                "question_for_parent",
                "options",
                "blocker_reason",
            ],
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["done", "need_parent_input", "blocked", "failed"],
                },
                "summary": {"type": "string"},
                "files_changed": {"type": "array", "items": {"type": "string"}},
                "verification": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["command", "passed", "output_excerpt"],
                        "properties": {
                            "command": {"type": "string"},
                            "passed": {"type": "boolean"},
                            "output_excerpt": {"type": "string"},
                        },
                    },
                },
                "question_for_parent": {"type": ["string", "null"]},
                "options": {"type": "array", "items": {"type": "string"}},
                "blocker_reason": {"type": ["string", "null"]},
            },
        }
        atomic_write_json(target, schema)
    return target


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
            "defaultModel": info["defaultModel"],
            "codexConfigModel": info["codexConfigModel"],
            "defaultEffort": info["defaultEffort"],
            "defaultServiceTier": info["defaultServiceTier"],
            "codexConfigServiceTier": info["codexConfigServiceTier"],
            "aliases": info["aliases"],
            "models": info["visibleModels"],
        }
        _emit_json(payload)
        return 0

    print(f"Codex binary        : {info['codexBin'] or '(not found)'}")
    print(f"Default model       : {info['defaultModel'] or '(unset)'}")
    print(f"Codex config model  : {info['codexConfigModel'] or '(unset)'}")
    print(f"Default effort      : {info['defaultEffort'] or '(unset)'}")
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


def cmd_start(args: argparse.Namespace) -> int:
    codex_bin = resolve_codex_bin()
    if not codex_bin:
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
        sp = Path(os.path.expanduser(args.spec)).resolve()
        if not sp.is_file():
            return _error_json("spec_not_found", f"Spec file does not exist: {args.spec}")
        spec_chunks.append(sp.read_text(encoding="utf-8").strip())
    if args.prompt:
        spec_chunks.append(args.prompt.strip())
    if not spec_chunks:
        return _error_json("missing_prompt", "Either --spec or --prompt is required.")
    user_prompt = "\n\n".join(c for c in spec_chunks if c)

    try:
        images = _validate_images(args.image)
        model_res = resolve_model_and_effort(args.model, args.effort)
        tier_res = resolve_service_tier(
            args.service_tier,
            fast=bool(args.fast),
            no_fast=bool(args.no_fast),
        )
    except ValueError as exc:
        return _error_json("invalid_argument", str(exc))

    is_git, repo_root, base_commit = detect_git_info(work_dir)
    if args.worktree and not is_git:
        return _error_json(
            "worktree_requires_git",
            f"--worktree requires a Git repository, but '{work_dir}' is not in a Git repo.",
        )

    delegations_dir = get_delegations_dir()
    delegations_dir.mkdir(parents=True, exist_ok=True)
    parent_id, root_id = resolve_parent_lineage(args.parent, args.root_parent)

    ts_slug = now_utc().strftime("%Y%m%d-%H%M%S")
    job_id = f"cdx-{ts_slug}-{uuid.uuid4().hex[:6]}"
    job_dir = job_dir_for(delegations_dir, job_id)
    mpath = manifest_path_for(delegations_dir, job_id)

    # Acquire repo-scoped single-writer lock unless --worktree
    if not args.worktree:
        try:
            acquire_repo_lock(delegations_dir, repo_root, job_id)
        except RepoLockError as exc:
            return _error_json(
                "repo_locked",
                str(exc),
                exit_code=2,
                blockingJobId=exc.blocking_job_id,
                repoRoot=exc.repo_root,
            )

    try:
        job_dir.mkdir(parents=True, exist_ok=True)
        schema_path = _ensure_schema_in_job_dir(job_dir)
        round_num = 1
        prompt_file = job_dir / f"round-{round_num}-prompt.md"
        result_file = job_dir / f"round-{round_num}-result.json"
        events_file = job_dir / f"round-{round_num}-events.jsonl"
        stderr_file = job_dir / f"round-{round_num}-stderr.log"
        cmd_json_path = job_dir / f"round-{round_num}-cmd.json"

        full_prompt = f"{user_prompt}\n\n{PROTOCOL_FOOTER_START}\n"
        atomic_write_text(prompt_file, full_prompt)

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
                "argv": argv,
                "cwd": work_dir,
                "promptFile": str(prompt_file),
                "resultFile": str(result_file),
                "eventsFile": str(events_file),
                "stderrFile": str(stderr_file),
                "repoRoot": repo_root,
                "isWorktree": bool(args.worktree),
                "isResume": False,
            },
        )

        started_iso = now_iso()
        manifest: Dict[str, Any] = {
            "schemaVersion": SCHEMA_VERSION,
            "harness": HARNESS_NAME,
            "jobId": job_id,
            "parentConversationId": parent_id,
            "rootConversationId": root_id,
            "parentAppDataDir": str(get_app_data_dir()),
            "parentSource": "antigravity",
            "childSource": "codex",
            "childThreadId": None,
            "childPid": None,
            "supervisorPid": None,
            "repoRoot": repo_root,
            "workDir": work_dir,
            "isWorktree": bool(args.worktree),
            "baseCommit": base_commit,
            "title": _derive_title(args.title, user_prompt),
            "model": model_res["effectiveModel"],
            "effort": model_res["effectiveEffort"],
            "serviceTier": tier_res["effectiveServiceTier"],
            "explicitModel": model_res["cliModel"],
            "explicitEffort": model_res["cliEffort"],
            "explicitServiceTier": tier_res["cliServiceTier"],
            "mode": args.mode,
            "round": round_num,
            "maxRounds": args.max_rounds,
            "state": "starting",
            "lastTool": None,
            "lastEventAt": started_iso,
            "startedAt": started_iso,
            "endedAt": None,
            "errorSummary": None,
            "takeoverCommand": None,
            "jobDir": str(job_dir),
            "resultPath": str(result_file),
        }
        atomic_write_json(mpath, manifest)

        sup_pid = spawn_detached_supervisor(delegations_dir, job_id, round_num, cmd_json_path)

        def _set_sup(disk: Dict[str, Any]) -> Dict[str, Any]:
            disk["supervisorPid"] = sup_pid
            return disk

        update_manifest_locked(delegations_dir, job_id, _set_sup)
        if not args.worktree:
            update_repo_lock_pids(delegations_dir, repo_root, job_id, supervisor_pid=sup_pid)
    except Exception as exc:
        if not args.worktree:
            release_repo_lock(delegations_dir, repo_root, job_id)
        return _error_json("start_failed", f"Failed to initialize job: {exc}")

    # Wait briefly (~5-10s max) for thread.started / childPid (and worktree cwd if --worktree)
    deadline = time.monotonic() + max(0.5, float(args.start_wait))
    latest = read_json_file(mpath) or manifest
    tid_seen_at: Optional[float] = None
    while time.monotonic() < deadline:
        latest = reconcile_manifest_liveness(delegations_dir, job_id) or latest
        if latest.get("state") in TERMINAL_STATES:
            break
        if latest.get("childThreadId"):
            if not args.worktree:
                break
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
        "state": latest["state"],
        "childThreadId": latest.get("childThreadId"),
        "childPid": latest.get("childPid"),
        "supervisorPid": latest.get("supervisorPid"),
        "repoRoot": latest.get("repoRoot"),
        "workDir": latest.get("workDir"),
        "isWorktree": latest.get("isWorktree"),
        "model": latest.get("model"),
        "effort": latest.get("effort"),
        "serviceTier": latest.get("serviceTier"),
        "mode": latest.get("mode"),
        "round": latest.get("round"),
        "manifestPath": str(mpath),
        "jobDir": str(job_dir),
        "takeoverCommand": latest.get("takeoverCommand"),
        "errorSummary": latest.get("errorSummary"),
    }
    _emit_json(out)
    return 1 if latest.get("state") == "failed" else 0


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
    payload["alive"] = bool(
        is_pid_alive(m.get("supervisorPid")) or is_pid_alive(m.get("childPid"))
    )
    payload["manifestPath"] = str(manifest_path_for(delegations_dir, args.job_id))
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
            item["alive"] = bool(
                is_pid_alive(m.get("supervisorPid")) or is_pid_alive(m.get("childPid"))
            )
            jobs.append(item)

    jobs.sort(key=lambda x: str(x.get("startedAt") or ""), reverse=True)
    _emit_json({"count": len(jobs), "jobs": jobs})
    return 0


def cmd_wait(args: argparse.Namespace) -> int:
    try:
        validate_job_id(args.job_id)
    except ValueError as exc:
        return _error_json("invalid_job_id", str(exc))
    delegations_dir = get_delegations_dir()
    m = reconcile_manifest_liveness(delegations_dir, args.job_id)
    if m is None:
        return _error_json("job_not_found", f"Job not found: {args.job_id}")

    timeout_sec = max(0.0, float(args.timeout))
    poll_interval = max(0.05, float(args.poll_interval))
    deadline = time.monotonic() + timeout_sec

    while m.get("state") not in TERMINAL_STATES:
        if time.monotonic() >= deadline:
            _emit_json(
                {
                    "ok": False,
                    "timedOut": True,
                    "jobId": args.job_id,
                    "state": m.get("state"),
                    "manifest": m,
                }
            )
            return 124
        time.sleep(poll_interval)
        m = reconcile_manifest_liveness(delegations_dir, args.job_id) or m

    m = sync_session_workdir(delegations_dir, args.job_id, m)
    state = str(m.get("state"))
    result_data: Optional[Dict[str, Any]] = None
    rpath_str = m.get("resultPath")
    if isinstance(rpath_str, str) and rpath_str:
        ok, parsed, _ = load_and_validate_result_file(Path(rpath_str))
        if ok:
            result_data = parsed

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

    _emit_json(
        {
            "jobId": args.job_id,
            "state": state,
            "actionRequired": action_map.get(state, "none"),
            "manifest": m,
            "result": result_data,
            "gitDiffStat": diff_stat,
            "gitStatus": git_status,
        }
    )
    return EXIT_CODE_BY_STATE.get(state, 1)


def cmd_resume(args: argparse.Namespace) -> int:
    try:
        validate_job_id(args.job_id)
    except ValueError as exc:
        return _error_json("invalid_job_id", str(exc))
    codex_bin = resolve_codex_bin()
    if not codex_bin:
        return _error_json(
            "codex_not_found",
            "Could not find codex binary via $CODEX_BIN, PATH, or ChatGPT.app fallback.",
        )

    delegations_dir = get_delegations_dir()
    m = reconcile_manifest_liveness(delegations_dir, args.job_id)
    if m is None:
        return _error_json("job_not_found", f"Job not found: {args.job_id}")

    if m.get("state") in ACTIVE_STATES:
        return _error_json(
            "job_still_running",
            f"Job '{args.job_id}' is still active (state={m.get('state')}). Wait or cancel first.",
        )

    if m.get("state") == "human_takeover" and not args.force:
        return _error_json(
            "human_takeover_active",
            f"Job '{args.job_id}' is in human_takeover state. Do not resume while the user has control (pass --force only after explicit handback).",
            exit_code=2,
        )

    thread_id = m.get("childThreadId")
    if not isinstance(thread_id, str) or not thread_id.strip():
        return _error_json(
            "missing_thread_id",
            f"Job '{args.job_id}' has no childThreadId to resume.",
        )

    msg_chunks: List[str] = []
    if args.message_file:
        mp = Path(os.path.expanduser(args.message_file)).resolve()
        if not mp.is_file():
            return _error_json("message_file_not_found", f"Message file not found: {args.message_file}")
        msg_chunks.append(mp.read_text(encoding="utf-8").strip())
    if args.message:
        msg_chunks.append(args.message.strip())
    if not msg_chunks:
        return _error_json("missing_message", "Either --message or --message-file is required.")
    reply_text = "\n\n".join(c for c in msg_chunks if c)

    try:
        images = _validate_images(args.image)
        model_switched = args.model is not None
        effort_explicit = args.effort is not None
        req_model = args.model if model_switched else (m.get("explicitModel") or m.get("model"))
        req_effort = args.effort if effort_explicit else m.get("explicitEffort")
        model_res = resolve_model_and_effort(
            req_model,
            req_effort,
            clamp_effort_if_unsupported=(model_switched and not effort_explicit),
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

    m = sync_session_workdir(delegations_dir, args.job_id, m)
    work_dir = str(m.get("workDir") or "")
    repo_root = str(m.get("repoRoot") or work_dir)
    is_worktree = bool(m.get("isWorktree"))
    mode = str(m.get("mode") or "yolo")
    is_git, _, _ = detect_git_info(work_dir)

    if not is_worktree:
        try:
            acquire_repo_lock(delegations_dir, repo_root, args.job_id)
        except RepoLockError as exc:
            return _error_json(
                "repo_locked",
                str(exc),
                exit_code=2,
                blockingJobId=exc.blocking_job_id,
                repoRoot=exc.repo_root,
            )

    try:
        job_dir = job_dir_for(delegations_dir, args.job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        schema_path = _ensure_schema_in_job_dir(job_dir)
        new_round = int(m.get("round") or 1) + 1

        prompt_file = job_dir / f"round-{new_round}-prompt.md"
        result_file = job_dir / f"round-{new_round}-result.json"
        events_file = job_dir / f"round-{new_round}-events.jsonl"
        stderr_file = job_dir / f"round-{new_round}-stderr.log"
        cmd_json_path = job_dir / f"round-{new_round}-cmd.json"

        atomic_write_text(prompt_file, f"{reply_text}\n\n{PROTOCOL_FOOTER_RESUME}\n")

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
                "argv": argv,
                "cwd": work_dir,
                "promptFile": str(prompt_file),
                "resultFile": str(result_file),
                "eventsFile": str(events_file),
                "stderrFile": str(stderr_file),
                "repoRoot": repo_root,
                "isWorktree": is_worktree,
                "isResume": True,
            },
        )

        resume_ts = now_iso()

        def _prep_resume(disk: Dict[str, Any]) -> Dict[str, Any]:
            disk["harness"] = HARNESS_NAME
            disk["round"] = new_round
            disk["state"] = "starting"
            disk["childPid"] = None
            disk["supervisorPid"] = None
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
            return disk

        update_manifest_locked(delegations_dir, args.job_id, _prep_resume)

        sup_pid = spawn_detached_supervisor(
            delegations_dir, args.job_id, new_round, cmd_json_path
        )

        def _set_sup(disk: Dict[str, Any]) -> Dict[str, Any]:
            disk["supervisorPid"] = sup_pid
            return disk

        update_manifest_locked(delegations_dir, args.job_id, _set_sup)
        if not is_worktree:
            update_repo_lock_pids(delegations_dir, repo_root, args.job_id, supervisor_pid=sup_pid)
    except Exception as exc:
        if not is_worktree:
            release_repo_lock(delegations_dir, repo_root, args.job_id)
        return _error_json("resume_failed", f"Failed to resume job: {exc}")

    # Wait briefly for supervisor to spawn codex child
    deadline = time.monotonic() + max(0.5, float(args.start_wait))
    latest = read_json_file(manifest_path_for(delegations_dir, args.job_id)) or m
    while time.monotonic() < deadline:
        latest = reconcile_manifest_liveness(delegations_dir, args.job_id) or latest
        if latest.get("childPid") or latest.get("state") in TERMINAL_STATES:
            break
        time.sleep(0.05)

    out = dict(latest)
    out["manifestPath"] = str(manifest_path_for(delegations_dir, args.job_id))
    _emit_json(out)
    return 1 if latest.get("state") == "failed" else 0


def cmd_cancel(args: argparse.Namespace) -> int:
    try:
        validate_job_id(args.job_id)
    except ValueError as exc:
        return _error_json("invalid_job_id", str(exc))
    delegations_dir = get_delegations_dir()
    if not manifest_path_for(delegations_dir, args.job_id).is_file():
        return _error_json("job_not_found", f"Job not found: {args.job_id}")

    cancel_ts = now_iso()

    def _mark_cancelled(disk: Dict[str, Any]) -> Dict[str, Any]:
        disk["state"] = "cancelled"
        disk["endedAt"] = cancel_ts
        disk["lastEventAt"] = cancel_ts
        return disk

    updated = update_manifest_locked(delegations_dir, args.job_id, _mark_cancelled)
    if updated is None:
        return _error_json("job_not_found", f"Job not found: {args.job_id}")

    child_pid = updated.get("childPid")
    sup_pid = updated.get("supervisorPid")
    repo_root = updated.get("repoRoot")
    is_worktree = bool(updated.get("isWorktree"))

    terminate_pid_gracefully(
        child_pid, first_sig=signal.SIGINT, wait_seconds=1.5, fallback_sig=signal.SIGTERM, fallback_wait=1.0
    )
    terminate_pid_gracefully(
        sup_pid, first_sig=signal.SIGTERM, wait_seconds=1.0, fallback_sig=signal.SIGKILL, fallback_wait=0.5
    )

    if not is_worktree and isinstance(repo_root, str) and repo_root:
        release_repo_lock(delegations_dir, repo_root, args.job_id)

    final_m = read_json_file(manifest_path_for(delegations_dir, args.job_id)) or updated
    out = dict(final_m)
    out["ok"] = True
    out["manifestPath"] = str(manifest_path_for(delegations_dir, args.job_id))
    _emit_json(out)
    return 0


def cmd_takeover(args: argparse.Namespace) -> int:
    try:
        validate_job_id(args.job_id)
    except ValueError as exc:
        return _error_json("invalid_job_id", str(exc))
    delegations_dir = get_delegations_dir()
    if not manifest_path_for(delegations_dir, args.job_id).is_file():
        return _error_json("job_not_found", f"Job not found: {args.job_id}")

    # STEP 1: Atomically mark state = human_takeover FIRST before signaling child!
    takeover_ts = now_iso()

    def _mark_takeover(disk: Dict[str, Any]) -> Dict[str, Any]:
        disk["state"] = "human_takeover"
        disk["endedAt"] = takeover_ts
        disk["lastEventAt"] = takeover_ts
        disk["errorSummary"] = None
        if disk.get("childThreadId") and not disk.get("takeoverCommand"):
            disk["takeoverCommand"] = build_takeover_command(disk["childThreadId"])
        return disk

    updated = update_manifest_locked(delegations_dir, args.job_id, _mark_takeover)
    if updated is None:
        return _error_json("job_not_found", f"Job not found: {args.job_id}")

    # Read PIDs from the locked post-update snapshot to avoid racing _mark_spawned
    child_pid = updated.get("childPid")
    sup_pid = updated.get("supervisorPid")
    repo_root = updated.get("repoRoot")
    is_worktree = bool(updated.get("isWorktree"))

    # STEP 2: Gracefully stop Codex child (SIGINT 2s -> SIGTERM 1s -> SIGKILL 0.5s)
    child_stopped = terminate_pid_gracefully(
        child_pid,
        first_sig=signal.SIGINT,
        wait_seconds=2.0,
        fallback_sig=signal.SIGTERM,
        fallback_wait=1.0,
        force_sig=signal.SIGKILL,
        force_wait=0.5,
    )
    # Wait briefly for supervisor to finish cleanup naturally, then SIGTERM if stuck
    if is_pid_alive(sup_pid):
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and is_pid_alive(sup_pid):
            time.sleep(0.05)
        if is_pid_alive(sup_pid):
            terminate_pid_gracefully(
                sup_pid,
                first_sig=signal.SIGTERM,
                wait_seconds=1.0,
                fallback_sig=signal.SIGKILL,
                fallback_wait=0.5,
            )

    # STEP 3: Release repo lock AFTER marking human_takeover and stopping child
    if not is_worktree and isinstance(repo_root, str) and repo_root:
        release_repo_lock(delegations_dir, repo_root, args.job_id)

    final_m = read_json_file(manifest_path_for(delegations_dir, args.job_id)) or updated
    final_m = sync_session_workdir(delegations_dir, args.job_id, final_m)
    work_dir = final_m.get("workDir")
    thread_id = final_m.get("childThreadId")
    takeover_cmd = build_takeover_command(thread_id if isinstance(thread_id, str) else None)

    if args.exec_interactive:
        if not thread_id or not isinstance(thread_id, str):
            return _error_json(
                "missing_thread_id",
                f"Job '{args.job_id}' was stopped and marked human_takeover, but has no childThreadId to resume.",
            )
        codex_bin = resolve_codex_bin()
        if not codex_bin:
            return _error_json(
                "codex_not_found",
                "Could not find codex binary for interactive takeover.",
            )
        if isinstance(work_dir, str) and os.path.isdir(work_dir):
            os.chdir(work_dir)
        os.execvpe(
            codex_bin,
            [codex_bin, "resume", "--all", "--include-non-interactive", thread_id],
            build_child_codex_env(),
        )

    _emit_json(
        {
            "ok": True,
            "jobId": args.job_id,
            "state": final_m.get("state"),
            "childThreadId": thread_id,
            "childStopped": child_stopped,
            "workDir": work_dir,
            "takeoverCommand": takeover_cmd,
            "manifestPath": str(manifest_path_for(delegations_dir, args.job_id)),
        }
    )
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    delegations_dir = get_delegations_dir()
    max_age_sec = max(0.0, float(args.max_age_hours)) * 3600.0
    now = now_utc()

    removed_jobs: List[str] = []
    kept_jobs = 0
    removed_locks: List[str] = []

    if delegations_dir.is_dir():
        for entry in sorted(delegations_dir.glob("*.json")):
            job_id = entry.stem
            try:
                validate_job_id(job_id)
            except ValueError:
                continue
            m = reconcile_manifest_liveness(delegations_dir, job_id)
            if m is None:
                continue
            if m.get("state") in ACTIVE_STATES:
                kept_jobs += 1
                continue
            ref_dt = parse_iso(m.get("endedAt")) or parse_iso(m.get("lastEventAt"))
            if ref_dt is None:
                try:
                    ref_dt = datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc)
                except OSError:
                    ref_dt = now
            age_sec = (now - ref_dt).total_seconds()
            if age_sec >= max_age_sec:
                removed_jobs.append(job_id)
                if not args.dry_run:
                    try:
                        entry.unlink()
                    except OSError:
                        pass
                    jdir = job_dir_for(delegations_dir, job_id)
                    if jdir.is_dir():
                        shutil.rmtree(str(jdir), ignore_errors=True)
            else:
                kept_jobs += 1

        locks_dir = delegations_dir / "locks"
        if locks_dir.is_dir():
            for lock_file in sorted(locks_dir.glob("*.lock")):
                data = read_json_file(lock_file) or {}
                if not _is_lock_holder_alive(delegations_dir, data):
                    removed_locks.append(lock_file.name)
                    if not args.dry_run:
                        try:
                            lock_file.unlink()
                        except OSError:
                            pass
            for flock_file in sorted(locks_dir.glob("*.lock.flock")):
                companion = locks_dir / flock_file.name[:-len(".flock")]
                if not companion.exists() and not args.dry_run:
                    try:
                        flock_file.unlink()
                    except OSError:
                        pass

    _emit_json(
        {
            "ok": True,
            "dryRun": bool(args.dry_run),
            "maxAgeHours": args.max_age_hours,
            "removedJobs": removed_jobs,
            "removedLocks": removed_locks,
            "keptJobs": kept_jobs,
        }
    )
    return 0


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
    )


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy2codex",
        description=(
            "Delegate scoped coding tasks from Antigravity (agy) to OpenAI Codex CLI.\n"
            "wait exit codes: 0=done|need_parent_input|human_takeover, 1=failed, "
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

    p_start = sub.add_parser("start", help="Start a detached Codex delegation job")
    p_start.add_argument("--repo", required=True, help="Target repository/working directory")
    p_start.add_argument("--spec", help="Path to Markdown spec file")
    p_start.add_argument("--prompt", help="Inline prompt text")
    p_start.add_argument("--title", help="Short human-readable job title")
    p_start.add_argument(
        "--model",
        help=(
            f"Model slug, short alias (sol/astra/terra/luna), or 'config'/'inherit' for ~/.codex/config.toml. "
            f"Omit to use agy2codex default ({DEFAULT_DELEGATE_MODEL}, overridable via AGY2CODEX_DEFAULT_MODEL)."
        ),
    )
    p_start.add_argument(
        "--effort",
        help="Reasoning effort (low/medium/high/xhigh/max/ultra/persistent). Omit to inherit ~/.codex/config.toml.",
    )
    p_start.add_argument(
        "--fast",
        action="store_true",
        help="Enable Codex Fast mode (service_tier='priority'). Fast mode is OFF by default.",
    )
    p_start.add_argument(
        "--no-fast",
        action="store_true",
        help="Explicitly force Fast mode off (service_tier='default'), overriding env or ~/.codex/config.toml.",
    )
    p_start.add_argument(
        "--service-tier",
        metavar="TIER",
        help=(
            "Codex service tier (fast/priority, flex, standard/default/off/none, or 'config'/'inherit' for "
            f"~/.codex/config.toml). Omit to use agy2codex default ({DEFAULT_DELEGATE_SERVICE_TIER}, "
            "overridable via AGY2CODEX_DEFAULT_SERVICE_TIER)."
        ),
    )
    p_start.add_argument(
        "--mode",
        choices=("yolo", "workspace"),
        default="yolo",
        help="yolo (--dangerously-bypass-approvals-and-sandbox, default) or workspace (workspace-write)",
    )
    p_start.add_argument(
        "--worktree",
        action="store_true",
        help="Run Codex in a managed Git worktree (bypasses repo single-writer lock)",
    )
    p_start.add_argument(
        "--image",
        action="append",
        default=[],
        help="Attach image file (repeatable)",
    )
    p_start.add_argument(
        "--parent",
        help="Parent AGY conversation ID (auto-read from ANTIGRAVITY_CONVERSATION_ID if omitted)",
    )
    p_start.add_argument(
        "--root-parent",
        help="Root AGY conversation ID (auto-read from ANTIGRAVITY_ROOT_CONVERSATION_ID if omitted)",
    )
    p_start.add_argument(
        "--max-rounds",
        type=int,
        default=3,
        help="Escalation round cap metadata (default: 3)",
    )
    p_start.add_argument(
        "--start-wait",
        type=float,
        default=10.0,
        help="Max seconds to wait for thread.started before returning (default: 10.0)",
    )
    p_start.set_defaults(func=cmd_start)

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
    p_wait.set_defaults(func=cmd_wait)

    p_resume = sub.add_parser(
        "resume", help="Resume an existing Codex delegation thread for another round"
    )
    p_resume.add_argument("job_id", help="Delegation job ID")
    p_resume.add_argument("--message", help="Inline reply message to Codex")
    p_resume.add_argument("--message-file", help="Path to file containing reply message")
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
        "--force",
        action="store_true",
        help="Allow resuming a job previously marked human_takeover",
    )
    p_resume.add_argument(
        "--start-wait",
        type=float,
        default=10.0,
        help="Max seconds to wait for child spawn (default: 10.0)",
    )
    p_resume.set_defaults(func=cmd_resume)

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
    p_takeover.set_defaults(func=cmd_takeover)

    p_cleanup = sub.add_parser(
        "cleanup", help="Prune old finished job manifests, artifacts, and stale locks"
    )
    p_cleanup.add_argument(
        "--max-age-hours",
        type=float,
        default=24.0,
        help="Remove finished jobs older than N hours (default: 24)",
    )
    p_cleanup.add_argument(
        "--dry-run", action="store_true", help="Report what would be removed without deleting"
    )
    p_cleanup.set_defaults(func=cmd_cleanup)

    # Internal detached supervisor subcommand
    p_sup = sub.add_parser("_supervise", help=argparse.SUPPRESS)
    p_sup.add_argument("--delegations-dir", required=True)
    p_sup.add_argument("--job-id", required=True)
    p_sup.add_argument("--round", type=int, required=True)
    p_sup.add_argument("--cmd-json", required=True)
    p_sup.set_defaults(func=cmd_supervise)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
