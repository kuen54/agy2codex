"""Checkout occupancy, stop evidence and cleanup primitives for agy2codex.

Checkout changes hold both generations of the checkout flock across read,
validation and commit. Callers must not already hold a manifest flock.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import stat
import subprocess
import threading
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    Any, Callable, Dict, Iterable, Iterator, List, Literal, Mapping, Optional,
    Sequence, Tuple, Union,
)

from agy2codex_common import (
    TERMINAL_STATES, CheckoutState, DeleteReservation, QuarantineRecord,
    ReaderHolder, StopEvidence, TakeoverHolder, WriterHolder, atomic_write_json,
    now_iso, parse_iso, parse_checkout_state_record, read_json_typed,
)

PathArg = Union[str, Path]
LivenessChecker = Optional[Callable[[Any], str]]
LIVENESS_ALIVE = "alive"
LIVENESS_DEAD = "dead"
LIVENESS_UNKNOWN = "unknown"


class CheckoutStateError(RuntimeError):
    """A checkout transition could not be performed safely."""


class CorruptCheckoutLockError(CheckoutStateError):
    def __init__(self, lock_path: Path, checkout_realpath: str, status: str, detail: str):
        self.lock_path = lock_path
        self.checkout_realpath = checkout_realpath
        self.status = status
        self.detail = detail
        super().__init__(f"{status} checkout lock {lock_path} for {checkout_realpath}: {detail}")


class CheckoutBusyError(CheckoutStateError):
    def __init__(
        self, checkout_realpath: str, reason: str, blocking_job_id: Optional[str],
        state: Optional[CheckoutState], details: Optional[Dict[str, Any]] = None,
    ):
        self.checkout_realpath = checkout_realpath
        self.reason = reason
        self.blocking_job_id = blocking_job_id
        self.state = state
        self.details = details or {}
        super().__init__(f"{checkout_realpath}: {reason} (job {blocking_job_id})")


class ForeignManagedWorktreeError(CheckoutBusyError):
    def __init__(self, owner_job_id: str, worktree_root: Path, target_path: Path):
        self.owner_job_id = owner_job_id
        self.worktree_root = worktree_root
        self.target_path = target_path
        super().__init__(str(worktree_root), "foreign_managed_worktree", owner_job_id, None,
                         {"worktreeRoot": str(worktree_root), "targetPath": str(target_path)})


class TakeoverStateError(CheckoutStateError):
    def __init__(
        self, checkout_realpath: str, reason: str, job_id: Optional[str],
        takeover: Optional[TakeoverHolder],
    ):
        self.checkout_realpath = checkout_realpath
        self.reason = reason
        self.job_id = job_id
        self.takeover = takeover
        super().__init__(f"{checkout_realpath}: {reason} (takeover job {job_id})")


class QuarantineStateError(CheckoutStateError):
    def __init__(
        self, checkout_realpath: str, reason: str, job_id: Optional[str],
        quarantine: Optional[QuarantineRecord],
    ):
        self.checkout_realpath = checkout_realpath
        self.reason = reason
        self.job_id = job_id
        self.quarantine = quarantine
        super().__init__(f"{checkout_realpath}: {reason} (quarantine job {job_id})")


class DeleteReservationError(CheckoutBusyError):
    """The checkout cannot be reserved for deletion."""


def canonicalize_checkout_path(checkout_path: PathArg) -> str:
    raw = os.fspath(checkout_path)
    if not raw.strip():
        raise ValueError("checkout path must not be blank")
    return os.path.realpath(os.path.expanduser(raw))


def resolve_checkout_root(path: PathArg) -> Tuple[Optional[bool], str]:
    """Return Git/non-Git/unknown and a canonical path. Unknown cannot prove disjointness."""
    real = canonicalize_checkout_path(path)
    if not os.path.isdir(real):
        return None, real
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", real, "rev-parse", "--show-toplevel"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=dict(os.environ, LC_ALL="C"), timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None, real
    root = proc.stdout.rstrip("\n")
    if proc.returncode == 0 and os.path.isabs(root):
        return True, canonicalize_checkout_path(root)
    if "not a git repository (or any of the parent directories)" in proc.stderr:
        return False, real
    return None, real


def checkout_lock_paths(delegations_dir: Path, checkout_path: PathArg) -> Tuple[Path, Path]:
    canonical = canonicalize_checkout_path(checkout_path)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    locks = Path(delegations_dir) / "locks"
    return locks / f"{digest}.json", locks / f"{digest}.flock"


def legacy_checkout_lock_paths(delegations_dir: Path, checkout_path: PathArg) -> Tuple[Path, Path]:
    path, _ = checkout_lock_paths(delegations_dir, checkout_path)
    return path.with_suffix(".lock"), path.with_suffix(".lock.flock")


@contextmanager
def file_flock(lock_path: Path) -> Iterator[None]:
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@contextmanager
def acquire_ordered_flocks(
    paths: Sequence[PathArg], *, manifest_paths: Optional[Sequence[PathArg]] = None,
) -> Iterator[None]:
    checkouts = {canonicalize_checkout_path(p) for p in paths}
    if manifest_paths is None:
        manifests = {p for p in checkouts if Path(p).match("job-*.flock")}
        checkouts -= manifests
    else:
        manifests = {canonicalize_checkout_path(p) for p in manifest_paths} - checkouts
    with ExitStack() as stack:
        for path in sorted(checkouts) + sorted(manifests):
            stack.enter_context(file_flock(Path(path)))
        yield


def managed_worktree_root_for_path(
    delegations_dir: Path, repo_path: PathArg,
) -> Optional[Tuple[str, Path]]:
    base = Path(canonicalize_checkout_path(Path(delegations_dir) / "worktrees"))
    target = Path(canonicalize_checkout_path(repo_path))
    try:
        parts = target.relative_to(base).parts
    except ValueError:
        return None
    return (parts[0], base / parts[0]) if parts else None


def detect_managed_worktree_owner(delegations_dir: Path, repo_path: PathArg) -> Optional[str]:
    managed = managed_worktree_root_for_path(delegations_dir, repo_path)
    return managed[0] if managed else None


@dataclass
class _Checkout:
    realpath: str
    path: Path
    legacy: Path
    flocks: Tuple[Path, Path]
    migrating: bool = False

    @classmethod
    def for_path(cls, delegations_dir: Path, checkout_path: PathArg) -> _Checkout:
        # A reader in a managed subdirectory must block deletion of the entire tree.
        canonical = canonicalize_checkout_path(checkout_path)
        managed = managed_worktree_root_for_path(delegations_dir, canonical)
        root = str(managed[1]) if managed else canonical
        path, flock = checkout_lock_paths(delegations_dir, root)
        legacy, old_flock = legacy_checkout_lock_paths(delegations_dir, root)
        return cls(root, path, legacy, (flock, old_flock))

    def read(self) -> Optional[CheckoutState]:
        self.migrating = False
        for path in (self.path, self.legacy):
            result = read_json_typed(path)
            if result.status == "missing":
                continue
            if result.status != "valid":
                raise CorruptCheckoutLockError(
                    path, self.realpath, result.status, result.error or "unreadable lock"
                )
            ok, state, error = parse_checkout_state_record(result.data)
            if not ok or state is None:
                raise CorruptCheckoutLockError(path, self.realpath, "corrupt", error or "invalid lock")
            try:
                matches = canonicalize_checkout_path(state.checkout_realpath) == self.realpath
            except ValueError:
                matches = False
            if not matches:
                # A well-formed record at the wrong digest is not safe to repair.
                raise CorruptCheckoutLockError(path, self.realpath, "path_mismatch",
                                               "checkout identity differs from lock key")
            self.migrating = path == self.legacy
            return replace(state, checkout_realpath=self.realpath)
        return None

    def commit(self, state: CheckoutState, **changes: Any) -> CheckoutState:
        updated = replace(state, **changes)
        if any((updated.writer, updated.readers, updated.takeover, updated.quarantine,
                updated.delete_reservation)):
            atomic_write_json(self.path, updated.to_dict())
            if self.migrating:
                self.legacy.unlink(missing_ok=True)
        else:
            # Remove the fallback first, so a crash cannot resurrect a stale writer.
            self.legacy.unlink(missing_ok=True)
            self.path.unlink(missing_ok=True)
        return updated


_scope = threading.local()


@contextmanager
def checkout_flock(delegations_dir: Path, checkout_path: PathArg) -> Iterator[None]:
    """Allow transitions inside a checkout -> manifest critical section.

    Reopening a flock even in the same process can deadlock. Reuse only the
    identical checkout pair in the same thread, never a different checkout.
    """
    paths = _Checkout.for_path(delegations_dir, checkout_path).flocks
    held = getattr(_scope, "paths", None)
    if held is not None:
        if held != paths:
            raise CheckoutStateError("Cannot nest a different checkout")
        yield
        return
    with acquire_ordered_flocks(paths):
        _scope.paths = paths
        try:
            yield
        finally:
            del _scope.paths


@contextmanager
def _transaction(
    delegations_dir: Path, checkout_path: PathArg,
) -> Iterator[Tuple[_Checkout, CheckoutState]]:
    checkout = _Checkout.for_path(delegations_dir, checkout_path)
    with checkout_flock(delegations_dir, checkout_path):
        state = checkout.read() or CheckoutState(checkout_realpath=checkout.realpath)
        yield checkout, state


def inspect_checkout_state(
    delegations_dir: Path, checkout_path: PathArg, *, locked: bool = False,
) -> Optional[CheckoutState]:
    checkout = _Checkout.for_path(delegations_dir, checkout_path)
    with checkout_flock(delegations_dir, checkout_path) if locked else nullcontext():
        return checkout.read()


_PID_PREFIX = "utc-v1:"
_PID_FIELDS = ("child_pid", "supervisor_pid", "owner_pid", "launcher_pid", "pid")


def pid_start_time(pid: Optional[int]) -> Optional[str]:
    """Return timezone-invariant process start fingerprint via `TZ=UTC LC_ALL=C ps -o lstart= -p <pid>`."""
    if pid is None or not isinstance(pid, int) or pid <= 0:
        return None
    ps_env = dict(os.environ)
    ps_env["TZ"] = "UTC"
    ps_env["LC_ALL"] = "C"
    try:
        proc = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=ps_env,
            timeout=1.5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    if proc.returncode != 0:
        return None
    val = proc.stdout.strip()
    return f"{_PID_PREFIX}{val}" if val else None


def _pid_present(pid: int) -> Optional[bool]:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return None
    return True


def _pid_liveness(pid: Optional[int], expected: Optional[str]) -> str:
    if pid is None:
        return LIVENESS_UNKNOWN
    present = _pid_present(pid)
    if present is False:
        return LIVENESS_DEAD
    fingerprint = (expected or "").strip()
    if not present or not fingerprint.startswith(_PID_PREFIX) or fingerprint == _PID_PREFIX:
        return LIVENESS_UNKNOWN
    start = pid_start_time(pid)
    if not start:
        return LIVENESS_DEAD if _pid_present(pid) is False else LIVENESS_UNKNOWN
    return LIVENESS_ALIVE if fingerprint == start else LIVENESS_DEAD


def default_holder_liveness_checker(holder: Any) -> str:
    if isinstance(holder, DeleteReservation):
        return LIVENESS_ALIVE
    if isinstance(holder, TakeoverHolder) and holder.kind == "manual":
        return LIVENESS_ALIVE
    if isinstance(holder, (ReaderHolder, TakeoverHolder)):
        return _pid_liveness(holder.pid, holder.pid_start_time)
    if isinstance(holder, WriterHolder):
        states = [
            _pid_liveness(getattr(holder, key), getattr(holder, key + "_start_time"))
            for key in _PID_FIELDS if getattr(holder, key) is not None
        ]
        if LIVENESS_ALIVE in states:
            return LIVENESS_ALIVE
        if (states and all(s == LIVENESS_DEAD for s in states) and not holder.stop_pending
                and holder.remote_turn_confirmed_terminal is not False
                and not holder.remote_turn_submit_uncertain):
            return LIVENESS_DEAD
    return LIVENESS_UNKNOWN


def _dead(holder: Any, checker: LivenessChecker) -> bool:
    if isinstance(holder, TakeoverHolder) and holder.kind == "manual":
        return False
    check = default_holder_liveness_checker if checker is None else checker
    result = check(holder)
    return type(result) is str and result == LIVENESS_DEAD


def _check_not_reserved(state: CheckoutState) -> None:
    if state.delete_reservation:
        raise CheckoutBusyError(state.checkout_realpath, "delete_reserved",
                                state.delete_reservation.job_id, state)


def _check_write_access(state: CheckoutState, checker: LivenessChecker) -> None:
    _check_not_reserved(state)
    if state.quarantine:
        raise CheckoutBusyError(state.checkout_realpath, "quarantined", state.quarantine.job_id, state)
    if state.takeover and not _dead(state.takeover, checker):
        raise CheckoutBusyError(state.checkout_realpath, "active_takeover", state.takeover.job_id, state)


def _matches(
    writer: Optional[WriterHolder], job_id: str, expected_round: Optional[int],
    expected_run_id: Optional[str],
) -> bool:
    return (
        writer is not None and writer.job_id == job_id
        and (expected_round is None or writer.round == expected_round)
        and (expected_run_id is None or writer.run_id == expected_run_id)
    )


def check_manual_takeover(root: Path, checkout: str) -> None:
    """Old manual takeovers have no holder. Read snapshots under checkout flock."""
    for path in root.glob("*.json"):
        m = read_json_typed(path).data
        if not m or not manual_takeover(m):
            continue
        paths = [m.get(k) for k in ("checkoutRealpath", "checkoutPath", "workDir", "worktreePath")
                 if m.get(k) is not None] or [m.get("repoRoot")]
        requested = resolve_checkout_root(checkout)[1]
        for path in paths:
            if isinstance(path, str) and os.path.isabs(path) and "\0" not in path:
                known, target = resolve_checkout_root(path)
                if (known is not None and _Checkout.for_path(root, target).realpath != requested
                        and (known or (not m.get("isWorktree") and Path(requested) not in Path(target).parents
                                       and Path(target) not in Path(requested).parents))):
                    continue
            raise CheckoutBusyError(checkout, "active_takeover", m.get("jobId"), None)


def acquire_checkout_writer(
    delegations_dir: Path, checkout_path: PathArg, writer: WriterHolder, *,
    force: bool = False, allow_foreign_worktree: bool = False,
    liveness_checker: LivenessChecker = None,
) -> CheckoutState:
    """Force is a content policy only and never overrides occupancy."""
    canonical = canonicalize_checkout_path(checkout_path)
    managed = managed_worktree_root_for_path(delegations_dir, canonical)
    if managed and managed[0] != writer.job_id and not allow_foreign_worktree:
        raise ForeignManagedWorktreeError(*managed, Path(canonical))
    with _transaction(delegations_dir, canonical) as (checkout, state):
        _check_write_access(state, liveness_checker)
        check_manual_takeover(Path(delegations_dir), checkout.realpath)
        old = state.writer
        if old and (old.job_id, old.run_id) != (writer.job_id, writer.run_id):
            if not _dead(old, liveness_checker):
                raise CheckoutBusyError(checkout.realpath, "active_writer", old.job_id, state)
            if old.job_id != writer.job_id:
                writer = replace(writer, recovered_stale_from=old.job_id)
        return checkout.commit(state, writer=writer, takeover=None)


def update_checkout_writer(
    delegations_dir: Path, checkout_path: PathArg, job_id: str,
    updater: Callable[[WriterHolder], WriterHolder], *, expected_round: Optional[int] = None,
    expected_run_id: Optional[str] = None,
) -> Optional[CheckoutState]:
    with _transaction(delegations_dir, checkout_path) as (checkout, state):
        if not _matches(state.writer, job_id, expected_round, expected_run_id):
            return None
        updated = updater(state.writer)
        if not isinstance(updated, WriterHolder) or updated.job_id != job_id:
            raise ValueError("updater must return a WriterHolder for the same job")
        return checkout.commit(state, writer=updated)


def release_checkout_writer(
    delegations_dir: Path, checkout_path: PathArg, job_id: str, *,
    expected_round: Optional[int] = None, expected_run_id: Optional[str] = None,
) -> bool:
    with _transaction(delegations_dir, checkout_path) as (checkout, state):
        if not _matches(state.writer, job_id, expected_round, expected_run_id):
            return False
        checkout.commit(state, writer=None)
        return True


def register_checkout_reader(
    delegations_dir: Path, checkout_path: PathArg, reader: ReaderHolder, *,
    liveness_checker: LivenessChecker = None,
) -> CheckoutState:
    with _transaction(delegations_dir, checkout_path) as (checkout, state):
        _check_not_reserved(state)
        return checkout.commit(state, readers={**state.readers, reader.job_id: reader})


def unregister_checkout_reader(
    delegations_dir: Path, checkout_path: PathArg, job_id: str, *,
    expected_run_id: Optional[str] = None,
) -> bool:
    with _transaction(delegations_dir, checkout_path) as (checkout, state):
        reader = state.readers.get(job_id)
        if reader is None or (expected_run_id is not None and reader.run_id != expected_run_id):
            return False
        readers = state.readers.copy()
        del readers[job_id]
        checkout.commit(state, readers=readers)
        return True


def transition_writer_to_takeover(
    delegations_dir: Path, checkout_path: PathArg, *, job_id: str,
    kind: Literal["manual", "exec"], epoch: str, pid: Optional[int] = None,
    pid_start_time: Optional[str] = None, expected_round: Optional[int] = None,
    expected_run_id: Optional[str] = None, liveness_checker: LivenessChecker = None,
    readonly: bool = False,
) -> CheckoutState:
    with _transaction(delegations_dir, checkout_path) as (checkout, state):
        _check_write_access(state, liveness_checker)
        check_manual_takeover(Path(delegations_dir), checkout.realpath)
        writer = state.writer
        if writer and writer.job_id == job_id:
            if not _matches(writer, job_id, expected_round, expected_run_id):
                raise TakeoverStateError(checkout.realpath, "writer_mismatch", job_id, state.takeover)
        elif writer and not _dead(writer, liveness_checker):
            raise CheckoutBusyError(checkout.realpath, "active_writer", writer.job_id, state)
        holder = TakeoverHolder(kind, job_id, epoch, pid, pid_start_time, acquired_at=now_iso())
        return checkout.commit(state, writer=None, takeover=holder)


def handback_takeover(
    delegations_dir: Path, checkout_path: PathArg, *, job_id: Optional[str] = None,
    epoch: Optional[str] = None, clear_stale: bool = False,
    liveness_checker: LivenessChecker = None,
) -> bool:
    with _transaction(delegations_dir, checkout_path) as (checkout, state):
        holder = state.takeover
        if holder is None:
            return False
        if not clear_stale and job_id is None:
            raise TakeoverStateError(checkout.realpath, "job_id_required", job_id, holder)
        if job_id is not None and job_id != holder.job_id:
            raise TakeoverStateError(checkout.realpath, "job_mismatch", job_id, holder)
        if epoch is not None and epoch != holder.epoch:
            raise TakeoverStateError(checkout.realpath, "epoch_mismatch", job_id, holder)
        if holder.kind == "manual":
            if clear_stale:
                raise TakeoverStateError(checkout.realpath, "manual_takeover", job_id, holder)
        elif not _dead(holder, liveness_checker):
            raise TakeoverStateError(checkout.realpath, "active_takeover", job_id, holder)
        checkout.commit(state, takeover=None)
        return True


def set_checkout_quarantine(
    delegations_dir: Path, checkout_path: PathArg, *, job_id: str, reason: str,
    physical_stop_proven: bool = False, remote_thread_id: Optional[str] = None,
    expected_round: Optional[int] = None, expected_run_id: Optional[str] = None,
) -> CheckoutState:
    with _transaction(delegations_dir, checkout_path) as (checkout, state):
        _check_not_reserved(state)
        if state.takeover:
            raise CheckoutBusyError(checkout.realpath, "active_takeover", state.takeover.job_id, state)
        check_manual_takeover(Path(delegations_dir), checkout.realpath)
        if state.writer and state.writer.job_id != job_id:
            raise CheckoutBusyError(checkout.realpath, "active_writer", state.writer.job_id, state)
        if state.writer and not _matches(state.writer, job_id, expected_round, expected_run_id):
            raise QuarantineStateError(checkout.realpath, "writer_mismatch", job_id, state.quarantine)
        if state.quarantine and state.quarantine.job_id != job_id:
            raise QuarantineStateError(checkout.realpath, "job_mismatch", job_id, state.quarantine)
        record = QuarantineRecord(job_id, reason, physical_stop_proven, remote_thread_id,
                                  quarantined_at=now_iso())
        return checkout.commit(state, writer=None, quarantine=record)


def clear_checkout_quarantine(
    delegations_dir: Path, checkout_path: PathArg, *, job_id: Optional[str] = None,
) -> bool:
    with _transaction(delegations_dir, checkout_path) as (checkout, state):
        if state.quarantine is None:
            return False
        if job_id is not None and job_id != state.quarantine.job_id:
            raise QuarantineStateError(checkout.realpath, "job_mismatch", job_id, state.quarantine)
        checkout.commit(state, quarantine=None)
        return True


def reserve_checkout_deletion(
    delegations_dir: Path, checkout_path: PathArg, *, job_id: str,
    liveness_checker: LivenessChecker = None,
) -> CheckoutState:
    with _transaction(delegations_dir, checkout_path) as (checkout, state):
        def blocked(reason: str, owner: str, **details: Any) -> None:
            raise DeleteReservationError(checkout.realpath, reason, owner, state, details)

        if state.delete_reservation and state.delete_reservation.job_id != job_id:
            blocked("delete_reserved", state.delete_reservation.job_id)
        if state.quarantine:
            blocked("quarantined", state.quarantine.job_id)
        if state.takeover and not _dead(state.takeover, liveness_checker):
            blocked("active_takeover", state.takeover.job_id)
        if state.writer and not _dead(state.writer, liveness_checker):
            blocked("active_writer", state.writer.job_id)
        check_manual_takeover(Path(delegations_dir), checkout.realpath)
        active = [key for key, reader in state.readers.items() if not _dead(reader, liveness_checker)]
        if active:
            blocked("active_readers", active[0], readerJobIds=active)
        reservation = state.delete_reservation or DeleteReservation(job_id, reserved_at=now_iso())
        return checkout.commit(state, writer=None, readers={}, takeover=None,
                               delete_reservation=reservation)


def release_checkout_deletion(
    delegations_dir: Path, checkout_path: PathArg, *, job_id: str,
) -> bool:
    with _transaction(delegations_dir, checkout_path) as (checkout, state):
        if not state.delete_reservation or state.delete_reservation.job_id != job_id:
            return False
        checkout.commit(state, delete_reservation=None)
        return True


# Repair is intentionally stricter than routine recovery. A corrupt manifest
# with no trustworthy checkout identity can be a reference to any checkout.
_MANIFEST_PATHS = ("checkoutRealpath", "checkoutPath", "workDir", "repoRoot", "worktreePath")
_MANIFEST_PIDS = ("childPid", "supervisorPid", "ownerPid", "launcherPid", "pid")


def checkout_for_manifest(m: Mapping[str, Any]) -> Optional[str]:
    path = m.get("checkoutRealpath")
    if path:
        return canonicalize_checkout_path(path)
    path = m.get("workDir") if m.get("isWorktree") else m.get("repoRoot") or m.get("workDir")
    return resolve_checkout_root(path)[1] if path else None


def manual_takeover(m: Mapping[str, Any]) -> bool:
    return bool(m.get("takeover") or
                (m.get("state") == "human_takeover" and not m.get("takeoverPending")))


def normalize_stop_fields(m: Dict[str, Any]) -> None:
    if not m.get("abandoned") and m.get("physicalStopProven") is None:
        m.pop("physicalStopProven", None)


def group_identity(pgid: int, expected: Optional[str], started_at: Optional[str] = None) -> str:
    """Probe a private session. Only ALIVE authorizes signalling, UNKNOWN blocks release."""
    if type(pgid) is not int or pgid <= 1 or pgid == os.getpgrp():
        return LIVENESS_DEAD
    try:
        os.killpg(pgid, 0)
        can_signal = True
    except ProcessLookupError:
        return LIVENESS_DEAD
    except PermissionError:
        # A protected group may have reused the ID. ps can still disprove ownership.
        can_signal = False
    except (OSError, OverflowError):
        return LIVENESS_UNKNOWN
    try:
        ps = subprocess.run(
            ["ps", "-axo", "pid=,pgid=,stat=,lstart="], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, env=dict(os.environ, TZ="UTC", LC_ALL="C"),
            timeout=1.5, check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return LIVENESS_UNKNOWN
    if ps.returncode:
        return LIVENESS_UNKNOWN
    leader = None
    members = []
    seen = False
    for row in ps.stdout.splitlines():
        fields = row.split(None, 3)
        if len(fields) != 4 or fields[1] != str(pgid):
            continue
        seen = True
        pid, _, status, start = fields
        if pid == str(pgid):
            leader = _PID_PREFIX + start.strip()
        if not status.startswith("Z"):
            members.append(start.strip())
    fingerprint = expected.strip() if isinstance(expected, str) else ""
    if not fingerprint.startswith(_PID_PREFIX) or fingerprint == _PID_PREFIX:
        fingerprint = None
    if leader and fingerprint and leader != fingerprint:
        return LIVENESS_DEAD  # recycled group number
    if not members:
        if seen:
            return LIVENESS_DEAD
        if not can_signal:
            return LIVENESS_UNKNOWN
        # A successful killpg probe with no visible members is inconclusive.
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return LIVENESS_DEAD
        except OSError:
            pass
        return LIVENESS_UNKNOWN
    if can_signal and leader and fingerprint:
        return LIVENESS_ALIVE
    # A group can outlive its leader. POSIX reserves the leader's PID until
    # the group disappears. Reject members older than the recorded session.
    def timestamp(start: str) -> datetime:
        return datetime.strptime(start, "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)

    try:
        lower = timestamp(fingerprint[len(_PID_PREFIX):]) if fingerprint else parse_iso(started_at)
        if lower and any(timestamp(start) < lower.replace(microsecond=0) for start in members):
            return LIVENESS_DEAD
    except (TypeError, ValueError):
        return LIVENESS_UNKNOWN
    # Member ages can disprove ownership, but cannot identify a missing leader.
    return LIVENESS_UNKNOWN


def process_group_live(m: Mapping[str, Any], *, child_only: bool = False) -> bool:
    if m.get("childSpawnPending"):
        return True
    groups = [(m.get("childPgid") or m.get("childPid"), m.get("childPidStartTime"))]
    if not child_only:
        groups.append((m.get("supervisorPgid") or m.get("supervisorPid"), m.get("supervisorPidStartTime")))
    if m.get("pgid") and m["pgid"] not in (
            m.get("childPgid"), m.get("childPid"), m.get("supervisorPgid"), m.get("supervisorPid")):
        groups.append((m["pgid"], m.get("pidStartTime")))
    return any(group_identity(pgid, start, m.get("startedAt")) != LIVENESS_DEAD
               for pgid, start in groups if pgid)


def signal_owned_child(proc: Any, sig: int, expected: Optional[str] = None) -> None:
    """A live unreaped Popen child cannot be reused, even if ps was unavailable."""
    pid = proc.pid
    if proc.poll() is None:
        if pid > 1 and pid != os.getpgrp() and os.getpgid(pid) == pid:
            os.killpg(pid, sig)
        else:
            proc.send_signal(sig)
    elif group_identity(pid, expected) == LIVENESS_ALIVE:
        os.killpg(pid, sig)


def _manifest_blocker(
    manifest: Mapping[str, Any], canonical: str, checker: LivenessChecker,
    directory: Optional[Path] = None,
) -> Optional[str]:
    paths = {}
    for key in _MANIFEST_PATHS:
        value = manifest.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not os.path.isabs(value) or "\0" in value:
            return "invalid_manifest"
        paths[key] = Path(resolve_checkout_root(value)[1])
    if not paths:
        return "invalid_manifest"
    root = Path(canonical)
    work = paths.get("workDir")
    if work and not work.exists():
        for parent in (paths.get("checkoutRealpath"), paths.get("repoRoot")):
            if parent in work.parents:
                paths["workDir"] = parent
                break
    target = paths.get("checkoutRealpath") or paths.get("workDir")
    source = paths.get("repoRoot")
    if (source and target and target != source
            and (manifest.get("isWorktree") is True or manifest.get("managedWorktree") is True)):
        # A linked worktree records its source separately from the occupied checkout.
        if not target.exists():
            cleaned = manifest.get("worktreeCleanedAt")
            if ((isinstance(cleaned, str) and cleaned.strip())
                    or (manifest.get("state") in ("done", "failed", "cancelled", "blocked", "need_parent_input")
                        and directory is not None and target.name == manifest.get("jobId")
                        and target.parent == directory.resolve() / "worktrees")):
                del paths["repoRoot"]
        else:
            try:
                listing = subprocess.run(
                    ["git", "-C", str(target), "worktree", "list", "--porcelain", "-z"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10, check=False,
                )
                registered = [Path(row[9:]).resolve() for row in listing.stdout.split("\0")
                              if row.startswith("worktree ")]
                if not listing.returncode and registered and registered[0] == source and target in registered:
                    del paths["repoRoot"]
            except (OSError, subprocess.SubprocessError, UnicodeError):
                pass
    if not any(path == root or root in path.parents for path in paths.values()):
        return None
    if len(set(paths.values())) > 1:
        return "invalid_manifest"
    manifest = dict(manifest)
    normalize_stop_fields(manifest)
    for key in ("jobId", "state"):
        if not isinstance(manifest.get(key), str) or not manifest[key].strip():
            return "invalid_manifest"
    for key in ("abandoned", "physicalStopProven", "quarantined"):
        if key in manifest and not isinstance(manifest[key], bool):
            return "invalid_manifest"
    pid_fields = {k: manifest[k] for name in _MANIFEST_PIDS
                  for k in (name, name + "StartTime") if k in manifest}
    try:
        holder = WriterHolder.from_dict({
            "jobId": manifest["jobId"], "runId": manifest.get("runId"),
            "round": manifest.get("round"), "appServerUrl": manifest.get("appServerUrl"),
            "stopPending": manifest.get("stopPending", False),
            "remoteTurnConfirmedTerminal": manifest.get("remoteTurnConfirmedTerminal"),
            "remoteTurnSubmitUncertain": manifest.get("remoteTurnSubmitUncertain", False),
            **pid_fields,
        })
    except ValueError:
        return "invalid_manifest"

    takeover = manifest.get("takeover")
    if manifest["state"] == "human_takeover" or (takeover is not None and takeover is not False):
        return "human_takeover"
    if manifest["state"] not in TERMINAL_STATES:
        return "non_terminal"
    if holder.stop_pending:
        return "stop_pending"
    if (holder.remote_turn_submit_uncertain or holder.remote_turn_confirmed_terminal is False
            or ((holder.app_server_url or "").strip().startswith("unix://")
                and holder.remote_turn_confirmed_terminal is not True)):
        return "remote_unconfirmed"
    quarantine = manifest.get("quarantine")
    if manifest.get("quarantined") or (quarantine is not None and quarantine is not False):
        return "quarantined"
    if manifest.get("abandoned") and manifest.get("physicalStopProven") is not True:
        return "abandoned_unproven"
    if any(getattr(holder, key) is not None for key in _PID_FIELDS) and not _dead(holder, checker):
        return "local_pid_unconfirmed"
    if process_group_live(manifest):
        return "local_pid_unconfirmed"
    return None


def _scan_manifests(
    paths: List[Path], blockers: List[Dict[str, Any]],
) -> Iterator[Dict[str, Any]]:
    for path in paths:
        result = read_json_typed(path)
        if result.status != "valid" or result.data is None:
            blockers.append({"path": str(path), "reason": result.status, "detail": result.error})
            continue
        yield result.data


def repair_corrupt_checkout_lock(
    delegations_dir: Path, checkout_path: PathArg, *,
    manifest_scanner: Optional[Callable[[Path, str], Iterable[Mapping[str, Any]]]] = None,
    liveness_checker: LivenessChecker = None, dry_run: bool = False,
) -> Dict[str, Any]:
    """Scan manifest mappings under checkout locks. Only schema/JSON errors are repairable."""
    directory = Path(delegations_dir)
    checkout = _Checkout.for_path(directory, resolve_checkout_root(checkout_path)[1])
    blockers: List[Dict[str, Any]] = []
    report = {
        "checkoutRealpath": checkout.realpath, "ok": False, "repaired": False,
        "wouldRepair": False, "dryRun": dry_run, "blockingReferences": blockers,
    }
    with acquire_ordered_flocks(checkout.flocks), ExitStack() as stack:
        try:
            state = checkout.read()
        except CorruptCheckoutLockError as exc:
            if exc.status != "corrupt":
                raise
            target = exc.lock_path
        else:
            return dict(report, reason="valid" if state else "missing")
        report["lockPath"] = str(target)
        try:
            if manifest_scanner is None:
                # iterdir propagates enumeration errors, unlike glob on some Python versions.
                paths = sorted(p for p in directory.iterdir() if p.name.endswith(".json"))
                locks = [directory / "locks" / f"job-{p.stem}.flock" for p in paths]
                stack.enter_context(acquire_ordered_flocks([], manifest_paths=locks))
                manifests = _scan_manifests(paths, blockers)
            else:
                manifests = manifest_scanner(directory, checkout.realpath)
                if isinstance(manifests, (Mapping, str, bytes)):
                    raise TypeError("manifest_scanner must return an iterable of manifest objects")
            for manifest in manifests:
                if not isinstance(manifest, Mapping):
                    blockers.append({"reason": "invalid_manifest"})
                    continue
                reason = _manifest_blocker(manifest, checkout.realpath, liveness_checker, directory)
                if reason:
                    blockers.append({"jobId": manifest.get("jobId"), "reason": reason})
        except (OSError, ValueError, TypeError) as exc:
            blockers.append({"reason": "manifest_scan_failed", "detail": str(exc)})
        if blockers:
            return dict(report, reason="blocking_references")

        # A scanner may have observed an external repair. Never unlink a valid
        # replacement, or a different generation that became visible meanwhile.
        try:
            checkout.read()
        except CorruptCheckoutLockError as exc:
            if exc.status != "corrupt":
                raise
            if exc.lock_path != target:
                return dict(report, reason="lock_changed")
        else:
            return dict(report, reason="lock_changed")
        if not dry_run:
            target.unlink()
        return dict(report, ok=True, wouldRepair=True, repaired=not dry_run)


def _remote_status(probe: Any) -> str:
    if isinstance(probe, Mapping) and probe.get("ok") is True:
        if probe.get("terminal") is True:
            return "confirmed_stopped"
        if probe.get("terminal") is False:
            return "still_active"
    if isinstance(probe, str) and probe in ("confirmed_stopped", "still_active"):
        return probe
    return "unknown"


def evaluate_stop_evidence(
    *, local_pid_states: Union[Mapping[str, str], Sequence[str]], kill_delivered: bool,
    remote_probe_result: Any, is_remote_unix: bool, stop_pending_cleared: bool,
) -> StopEvidence:
    values = local_pid_states.values() if isinstance(local_pid_states, Mapping) else local_pid_states
    states = list(values)
    if any(s in ("same", "alive") for s in states):
        tree = "alive"
    elif states and all(s in ("gone_or_reused", "dead") for s in states):
        tree = "gone"
    else:
        tree = "unknown"
    remote = _remote_status(remote_probe_result) if is_remote_unix else "not_applicable"
    reasons = []
    if tree != "gone":
        reasons.append("local_tree_" + tree)
    if remote not in ("confirmed_stopped", "not_applicable"):
        reasons.append("remote_" + remote)
    if not stop_pending_cleared:
        reasons.append("stop_pending")
    return StopEvidence(child_stopped=not reasons, tree_verdict=tree, kill_delivered=kill_delivered,
                        remote_status=remote, reason=", ".join(reasons) or None)


def can_release_checkout_writer(evidence: StopEvidence) -> bool:
    return (
        evidence.child_stopped is True and evidence.tree_verdict == "gone"
        and evidence.remote_status in ("confirmed_stopped", "not_applicable")
    )


def can_launch_takeover_exec(evidence: StopEvidence) -> bool:
    return can_release_checkout_writer(evidence)


def _reject_flock(path: Path) -> None:
    if path.name.endswith(".flock"):
        raise OSError(f"Refusing to remove flock: {path}")


def _job_tree_present(job_dir: Path) -> bool:
    """Return False only for an absent root. Reject unsafe or unreadable trees."""
    def fail(exc: OSError) -> None:
        raise exc

    _reject_flock(job_dir)
    try:
        mode = job_dir.lstat().st_mode
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(mode):
        raise OSError(f"Refusing symlinked job directory: {job_dir}")
    if not stat.S_ISDIR(mode):
        raise NotADirectoryError(str(job_dir))
    # Normal job directories contain no flocks. Refuse a misdirected cleanup
    # rather than unlinking an inode on which other processes may be waiting.
    for root, dirs, files in os.walk(job_dir, onerror=fail):
        for name in dirs + files:
            if name.endswith(".flock"):
                _reject_flock(Path(root) / name)
    return True


def delete_job_manifest_then_dir(
    manifest_path: Path, job_dir: Optional[Path], *, dry_run: bool = False,
) -> Dict[str, Any]:
    manifest = Path(manifest_path)
    directory = Path(job_dir) if job_dir is not None else None
    if dry_run:
        plan = dict(ok=True, partialFailures=[], wouldDeleteManifest=False, wouldDeleteJobDir=False)
        try:
            _reject_flock(manifest)
            if not manifest.is_symlink() and manifest.is_dir():
                return plan
            plan["wouldDeleteManifest"] = os.path.lexists(manifest)
            if directory is not None:
                plan["wouldDeleteJobDir"] = _job_tree_present(directory)
        except OSError:
            # Unsafe paths are excluded from the preview.
            pass
        return plan
    result = {"ok": True, "manifestDeleted": False, "jobDirDeleted": False, "partialFailures": []}
    try:
        _reject_flock(manifest)
        manifest.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        return dict(result, ok=False, partialFailures=[
            {"operation": "unlink", "path": str(manifest), "error": str(exc)}
        ])
    result["manifestDeleted"] = True
    if directory is not None:
        try:
            if _job_tree_present(directory):
                shutil.rmtree(directory)
        except OSError as exc:
            return dict(result, ok=False, partialFailures=[
                {"operation": "rmtree", "path": str(directory), "error": str(exc)}
            ])
        result["jobDirDeleted"] = True
    return result
