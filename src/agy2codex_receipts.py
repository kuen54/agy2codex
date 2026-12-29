"""Idempotency receipts. Call before lifecycle checks, outside all job/checkout locks."""

from __future__ import annotations

import fcntl
import json
import math
import os
import stat
import unicodedata
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, Literal, Mapping, Optional, Sequence, Tuple, Union

import agy2codex_common as common


_RUNTIME_KEYS = {
    "baseCommit", "base_commit", "head", "headCommit", "head_commit", "round",
    "round_num", "runId", "run_id", "requestId", "request_id", "timestamp",
    "createdAt", "updatedAt", "dryRun", "dry_run", "timeout",
}
_ALIASES = {
    "repoRoot": "repo_root", "specText": "spec_text", "specFile": "spec_file",
    "messageFile": "message_file", "promptText": "prompt_text",
    "serviceTier": "service_tier", "disabledPluginIds": "disabled_plugin_ids",
    "jobId": "job_id", "sourceJobId": "source_job_id", "fromRound": "from_round",
    "lastTurnId": "last_turn_id", "appServerUrl": "app_server_url",
}
_TIERS = {
    "fast": "priority", "priority": "priority", "standard": "default",
    "default": "default", "off": "default", "none": "default",
    "flex": "flex", "config": "config", "inherit": "config",
}


def _nonblank(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _command(command: str) -> str:
    if not _nonblank(command):
        raise ValueError("command must be a non-empty string")
    return command.strip().lower()


def compute_request_payload_hash(command: str, normalized_params: Mapping[str, Any]) -> str:
    """Hash intent only. Read files here, never while holding the receipt lock."""
    params: Dict[str, Any] = {}
    for key, value in normalized_params.items():
        if key in _RUNTIME_KEYS:
            continue
        key = _ALIASES.get(key, key)
        if value is not None:
            if key in ("repo", "repo_root", "cwd"):
                value = os.path.realpath(os.path.expanduser(str(value)))
            elif key in ("spec_text", "message", "prompt_text", "reason"):
                if not isinstance(value, str):
                    raise ValueError(f"{key} must be text")
                value = common.compute_bytes_sha256(value.encode("utf-8"))
            elif key in ("images", "disabled_plugin_ids"):
                if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
                    raise ValueError(f"{key} must be a sequence")
                if key == "images":
                    if any(not isinstance(p, (str, os.PathLike, bytes)) for p in value):
                        raise ValueError("images must contain file paths")
                    value = [common.compute_bytes_sha256(p) if isinstance(p, bytes)
                             else common.compute_file_sha256(Path(p).expanduser()) for p in value]
                else:
                    if not all(_nonblank(plugin) for plugin in value):
                        raise ValueError("Expected non-blank plugin IDs")
                    value = [plugin.strip() for plugin in value]
            elif key in ("model", "effort", "service_tier") and isinstance(value, str):
                value = value.strip().lower()
                if key == "service_tier":
                    value = _TIERS.get(value, value)
        if key in params and params[key] != value:
            raise ValueError(f"Conflicting aliases for {key}")
        params[key] = value
    for file_key, text_key in (("spec_file", "spec_text"), ("message_file", "message")):
        path = params.pop(file_key, None)
        if path is not None and params.get(text_key) is None:
            params[text_key] = (common.compute_bytes_sha256(path) if isinstance(path, bytes)
                                else common.compute_file_sha256(Path(path).expanduser()))
    raw = json.dumps(
        {"command": _command(command), "params": params},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    )
    return common.compute_bytes_sha256(raw.encode("utf-8"))


class ReceiptError(RuntimeError):
    """An invalid receipt or transition prevented a safe update."""


@dataclass(frozen=True)
class ReceiptDecision:
    kind: Literal["execute_new", "replay_completed", "payload_mismatch",
                  "in_progress_or_unknown", "corrupt_receipt"]
    request_id: str
    command: str
    payload_hash: str
    exit_code: Optional[int] = None
    response: Optional[Dict[str, Any]] = None
    phase: Optional[str] = None
    job_id: Optional[str] = None
    round_num: Optional[int] = None
    run_id: Optional[str] = None
    turn_id: Optional[str] = None
    receipt: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


_ReadResult = Tuple[Literal["missing", "valid", "corrupt", "io_error"],
                    Optional[Dict[str, Any]], Optional[str]]
_FIELDS = {
    "schemaVersion", "requestId", "command", "payloadHash", "state", "phase",
    "jobId", "round", "runId", "turnId", "exitCode", "response",
    "createdAt", "updatedAt", "completedAt",
}


def _valid_request_id(value: Any) -> bool:
    return (
        _nonblank(value) and len(value) <= 256 and value.strip() == value
        and not any(unicodedata.category(c) in ("Cc", "Cs") for c in value)
    )


def _validate(data: Dict[str, Any]) -> None:
    if not _FIELDS.issubset(data):
        raise ReceiptError(f"Missing receipt fields: {sorted(_FIELDS.difference(data))}")
    if type(data["schemaVersion"]) is not int or data["schemaVersion"] != 1:
        raise ReceiptError("Invalid receipt schemaVersion")
    if not _valid_request_id(data["requestId"]):
        raise ReceiptError("Invalid receipt requestId")
    for key in ("command", "payloadHash"):
        if not _nonblank(data[key]):
            raise ReceiptError(f"Invalid receipt {key}")
    for key in ("jobId", "runId", "turnId"):
        if data[key] is not None and not _nonblank(data[key]):
            raise ReceiptError(f"Invalid receipt {key}")
    if data["round"] is not None and (type(data["round"]) is not int or data["round"] < 0):
        raise ReceiptError("Invalid receipt round")
    for key in ("createdAt", "updatedAt"):
        if common.parse_iso(data[key]) is None:
            raise ReceiptError(f"Invalid receipt {key}")
    if data["state"] == "pending":
        if (data["phase"] not in ("pre_spawn", "dispatched_uncertain")
                or (data["phase"] == "pre_spawn" and any(
                    data[k] is not None for k in ("jobId", "round", "runId", "turnId")
                ))
                or (data["phase"] == "dispatched_uncertain" and data["jobId"] is None)
                or any(data[k] is not None for k in ("exitCode", "response", "completedAt"))):
            raise ReceiptError("Invalid pending receipt")
    elif data["state"] == "completed":
        if (isinstance(data["response"], dict) and "jobId" in data["response"]
                and (not data["jobId"] or data["jobId"] != data["response"]["jobId"])):
            raise ReceiptError("Inconsistent completed receipt jobId")
        if (data["phase"] != "completed" or type(data["exitCode"]) is not int
                or not isinstance(data["response"], dict)
                or common.parse_iso(data["completedAt"]) is None):
            raise ReceiptError("Invalid completed receipt")
    else:
        raise ReceiptError("Invalid receipt state")


class ReceiptStore:
    def __init__(self, delegations_dir: Union[str, Path]) -> None:
        self.directory = Path(delegations_dir) / "receipts"

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.directory / ".receipts.flock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield  # Closing the file releases the lock including on exceptions.

    def receipt_path(self, request_id: str) -> Path:
        if not _valid_request_id(request_id):
            raise ValueError("request_id must be 1-256 trimmed characters without controls")
        digest = common.compute_bytes_sha256(request_id.encode("utf-8"))
        return self.directory / f"{digest[:24]}.json"

    def _read(self, path: Path, request_id: Optional[str] = None) -> _ReadResult:
        # Avoid following dangling links (which would look missing) or blocking on FIFOs.
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            pass
        except OSError as exc:
            return "io_error", None, str(exc)
        else:
            if not stat.S_ISREG(mode) and not stat.S_ISDIR(mode):
                return "corrupt", None, "Expected regular receipt file"
        result = common.read_json_typed(path)
        if result.status != "valid":
            return result.status, None, result.error
        data = result.data
        if not isinstance(data, dict):
            return "corrupt", None, "Expected receipt object"
        try:
            _validate(data)
        except ReceiptError as exc:
            return "corrupt", None, str(exc)
        if ((request_id is not None and data["requestId"] != request_id)
                or self.receipt_path(data["requestId"]) != path):
            return "corrupt", None, "Receipt requestId mismatch"
        return "valid", data, None

    def get_receipt(self, request_id: str) -> _ReadResult:
        path = self.receipt_path(request_id)
        try:
            with self._locked():
                return self._read(path, request_id)
        except OSError as exc:
            return "io_error", None, str(exc)

    def _write(self, data: Dict[str, Any]) -> Dict[str, Any]:
        _validate(data)
        common.atomic_write_json(self.receipt_path(data["requestId"]), data, mode=0o600)
        return data

    def begin_or_replay(self, request_id: str, command: str, payload_hash: str) -> ReceiptDecision:
        path = self.receipt_path(request_id)
        command = _command(command)
        if not _nonblank(payload_hash):
            raise ValueError("payload_hash must be a non-empty string")
        args = (request_id, command, payload_hash)
        try:
            with self._locked():
                status, data, error = self._read(path, request_id)
                if status == "missing":
                    stamp = common.now_iso()
                    data = self._write({
                        "schemaVersion": 1, "requestId": request_id, "command": command,
                        "payloadHash": payload_hash, "state": "pending", "phase": "pre_spawn",
                        "creatorPid": os.getpid(),
                        "jobId": None, "round": None, "runId": None, "turnId": None,
                        "exitCode": None, "response": None, "createdAt": stamp,
                        "updatedAt": stamp, "completedAt": None,
                    })
                    return ReceiptDecision("execute_new", *args, phase="pre_spawn", receipt=data)
                if data is None:
                    return ReceiptDecision("corrupt_receipt", *args, error=error or status)
        except OSError as exc:
            return ReceiptDecision("corrupt_receipt", *args, error=str(exc))

        if data["command"] != command or data["payloadHash"] != payload_hash:
            return ReceiptDecision("payload_mismatch", *args, receipt=data,
                                   error="Request ID already used with a different command or payload")
        completed = data["state"] == "completed"
        return ReceiptDecision(
            "replay_completed" if completed else "in_progress_or_unknown", *args,
            exit_code=data["exitCode"], response=data["response"], phase=data["phase"],
            job_id=data["jobId"], round_num=data["round"], run_id=data["runId"],
            turn_id=data["turnId"], receipt=data,
            error=None if completed else "Request in progress or outcome unknown. Check job status.",
        )

    def _existing(self, request_id: str) -> Dict[str, Any]:
        status, data, error = self._read(self.receipt_path(request_id), request_id)
        if data is None:
            raise ReceiptError(f"Cannot update {status} receipt: {error}")
        return data

    def mark_dispatched(
        self, request_id: str, *, job_id: str, round_num: Optional[int] = None,
        run_id: Optional[str] = None, turn_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._locked():
            data = self._existing(request_id)
            if data["state"] != "pending":
                raise ReceiptError("Cannot dispatch a completed receipt")
            data.update(phase="dispatched_uncertain", jobId=job_id, round=round_num,
                        runId=run_id, turnId=turn_id, updatedAt=common.now_iso())
            return self._write(data)

    def complete_receipt(
        self, request_id: str, *, exit_code: int, response: Dict[str, Any],
        job_id: Optional[str] = None, round_num: Optional[int] = None,
        run_id: Optional[str] = None, turn_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if isinstance(exit_code, bool) or not isinstance(response, dict):
            raise ValueError("Expected integer exit_code and dict response")
        code, payload = int(exit_code), dict(response)
        with self._locked():
            data = self._existing(request_id)
            updates = {"jobId": job_id or data["jobId"] or payload.get("jobId"), "round": round_num, "runId": run_id,
                       "turnId": turn_id, "exitCode": code, "response": payload}
            updates = {k: v for k, v in updates.items() if v is not None}
            if data["state"] == "completed":
                if any(data[k] is not None and data[k] != v for k, v in updates.items()):
                    raise ReceiptError("Conflicting completion for an existing receipt")
                if all(data[k] == v for k, v in updates.items()):
                    return data
            stamp = common.now_iso()
            data.update(updates, state="completed", phase="completed",
                        updatedAt=stamp, completedAt=data["completedAt"] or stamp)
            return self._write(data)

    def abort_pre_spawn(self, request_id: str) -> bool:
        path = self.receipt_path(request_id)
        with self._locked():
            _, data, _ = self._read(path, request_id)
            if data is None or data["state"] != "pending" or data["phase"] != "pre_spawn":
                return False
            path.unlink()
            return True

    def prune_expired_receipts(
        self, max_age_seconds: float, protected_job_ids: Iterable[str], *,
        dry_run: bool = False, now: Optional[datetime] = None,
        scan_cutoff: Optional[datetime] = None,
        is_protected: Optional[Callable[[Dict[str, Any]], bool]] = None,
    ) -> Dict[str, Any]:
        """Report request IDs for valid receipts and paths for unreadable files."""
        if not math.isfinite(max_age_seconds) or max_age_seconds < 0:
            raise ValueError("max_age_seconds must be finite and nonnegative")
        protected = set(protected_job_ids)
        summary: Dict[str, Any] = {
            "removed": [], "preserved": [], "corrupt": [], "errors": [], "dryRun": bool(dry_run),
        }
        if dry_run and not self.directory.is_dir():
            return summary
        with nullcontext() if dry_run else self._locked():
            current = now or common.now_utc()
            if current.tzinfo is None:
                current = current.replace(tzinfo=timezone.utc)
            for path in sorted(self.directory.iterdir()):
                if path.suffix != ".json" or path.name.startswith(".") or path.name.endswith(".tmp.json"):
                    continue
                _, data, error = self._read(path)
                if data is None:
                    summary["corrupt"].append({"path": str(path), "error": error})
                    continue
                stamp = common.parse_iso(data["completedAt"] or data["updatedAt"] or data["createdAt"])
                assert stamp is not None  # Already validated by _read.
                # While launching there is no job ID for the cleanup snapshot to protect.
                # A zero-age sweep must not allow a second copy of a live request.
                pid = data.get("creatorPid")
                if scan_cutoff and (max(common.parse_iso(data[k]) for k in ("createdAt", "updatedAt"))
                                    >= scan_cutoff or stamp >= scan_cutoff):
                    summary["preserved"].append(data["requestId"])
                    continue
                job = data["jobId"]
                if job:
                    snapshot = common.read_json_typed(self.directory.parent / f"{job}.json")
                    if snapshot.status != "missing" and (
                        not snapshot.data or snapshot.data.get("jobId") != job
                        or common.manifest_protected(snapshot.data)
                        or (is_protected and is_protected(snapshot.data))
                    ):
                        summary["preserved"].append(data["requestId"])
                        continue
                if type(pid) is int and pid > 0:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        pass
                    except (OSError, OverflowError):
                        summary["preserved"].append(data["requestId"])
                        continue
                    else:
                        summary["preserved"].append(data["requestId"])
                        continue
                if data["jobId"] in protected or (current - stamp).total_seconds() < max_age_seconds:
                    summary["preserved"].append(data["requestId"])
                    continue
                try:
                    if not dry_run:
                        path.unlink()
                except OSError as exc:
                    summary["errors"].append({"path": str(path), "error": str(exc)})
                else:
                    summary["removed"].append(data["requestId"])
        return summary
