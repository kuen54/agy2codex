"""Checkout coordination and cleanup tests. No runner or real process signals."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import agy2codex_common as common
import agy2codex_workspace as ws


def dead(holder):
    return "dead"


class CheckoutCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.directory = self.root / "delegations"
        self.repo = self.root / "代码"
        self.repo.mkdir()
        self.args = self.directory, self.repo
        self.path, self.flock = ws.checkout_lock_paths(*self.args)
        self.old, self.old_flock = ws.legacy_checkout_lock_paths(*self.args)
        self.writer = common.WriterHolder("w", "run", round=2, pid=100)
        self.reader = common.ReaderHolder("r", "r1", pid=200)
        self.manual = common.TakeoverHolder("manual", "w", "tk")
        self.exe = common.TakeoverHolder("exec", "w", "tk", pid=300)
        self.quarantine = common.QuarantineRecord("w", "uncertain")
        self.reservation = common.DeleteReservation("remove")

    def seed(self, **fields):
        state = common.CheckoutState(checkout_realpath=str(self.repo), **fields)
        common.atomic_write_json(self.path, state.to_dict())
        return state

    def inspect(self):
        return ws.inspect_checkout_state(*self.args)

    def assert_empty(self):
        self.assertIsNone(self.inspect())
        for path in (self.path, self.old):
            self.assertFalse(path.exists())
        for path in (self.flock, self.old_flock):
            self.assertTrue(path.is_file())

    def assert_locked(self, *paths):
        for path in paths:
            with path.open("a+") as fh, self.assertRaises(BlockingIOError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def assert_busy(self, expected_reason, fn, *args, error=ws.CheckoutBusyError, **kwargs):
        before = self.inspect()
        with self.assertRaises(error) as caught:
            fn(*self.args, *args, **kwargs)
        exc = caught.exception
        self.assertEqual(exc.reason, expected_reason)
        self.assertEqual(exc.checkout_realpath, str(self.repo))
        self.assertEqual(exc.state, before)
        self.assertTrue(exc.blocking_job_id)
        self.assertEqual(self.inspect(), before)
        return exc


class TestPaths(CheckoutCase):
    def test_aliases_hash_and_blank_path(self):
        alias = self.root / "alias"
        alias.symlink_to(self.repo)
        digest = hashlib.sha256(str(self.repo).encode("utf-8")).hexdigest()[:16]
        base = self.directory / "locks"
        with mock.patch.dict(os.environ, HOME=str(self.root)):
            for path in (self.repo, str(alias), "~/alias/.", self.repo / "a/.."):
                self.assertEqual(ws.canonicalize_checkout_path(path), str(self.repo))
                self.assertEqual(ws.checkout_lock_paths(self.directory, path),
                                 (base / f"{digest}.json", base / f"{digest}.flock"))
                self.assertEqual(ws.legacy_checkout_lock_paths(self.directory, path),
                                 (base / f"{digest}.lock", base / f"{digest}.lock.flock"))
        for blank in ("", " ", "\t\n", "\u3000"):
            with self.assertRaises(ValueError):
                ws.checkout_lock_paths(self.directory, blank)
        self.assertFalse(self.directory.exists())

    def test_no_mutation_on_inspection_and_real_exclusion(self):
        with mock.patch.object(Path, "exists", side_effect=AssertionError):
            self.assertIsNone(self.inspect())
        self.assertFalse(self.directory.exists())
        self.assertIsNone(ws.inspect_checkout_state(*self.args, locked=True))
        self.assert_empty()
        inode = self.flock.stat().st_ino
        with self.assertRaisesRegex(RuntimeError, "abort"), ws.file_flock(self.flock):
            self.assert_locked(self.flock)
            raise RuntimeError("abort")
        with self.flock.open("a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(self.flock.stat().st_ino, inode)

    def test_order_deduplication_and_reverse_unwind(self):
        a, z, m, n = [self.root / name for name in ("a.flock", "z.flock", "job-a.flock", "job-z.flock")]
        alias = self.root / "z-link"
        alias.symlink_to(z)
        trace = []

        @contextmanager
        def track(path):
            trace.append(("+", path))
            if fail and path == n:
                raise OSError("injected")
            try:
                yield
            finally:
                trace.append(("-", path))

        for explicit in (True, False):
            for fail in (True, False):
                trace.clear()
                paths = [alias, z, a, a]
                manifests = [n, m, n] if explicit else None
                if not explicit:
                    paths.extend([m, n, m])
                with mock.patch.object(ws, "file_flock", track):
                    try:
                        with ws.acquire_ordered_flocks(paths, manifest_paths=manifests):
                            self.assertFalse(fail)
                    except OSError:
                        self.assertTrue(fail)
                expected = [("+", p) for p in (a, z, m, n)]
                self.assertEqual(trace, expected + [("-", p) for p in ([m, z, a] if fail else [n, m, z, a])])
        trace.clear()
        with mock.patch.object(ws, "file_flock", track), \
             ws.acquire_ordered_flocks([z], manifest_paths=[a, z]):
            self.assertEqual(trace, [("+", z), ("+", a)])

    def test_managed_root_subdirectory_and_symlinks(self):
        actual = self.root / "actual"
        tree = actual / "owner"
        nested = tree / "src" / "sub"
        nested.mkdir(parents=True)
        self.directory.mkdir()
        managed = self.directory / "worktrees"
        managed.symlink_to(actual)
        alias = self.root / "inside"
        alias.symlink_to(nested)
        for path in (tree, nested, alias, managed / "owner" / "src"):
            self.assertEqual(ws.managed_worktree_root_for_path(self.directory, path), ("owner", tree))
            self.assertEqual(ws.detect_managed_worktree_owner(self.directory, path), "owner")
            with self.assertRaises(ws.ForeignManagedWorktreeError) as caught:
                ws.acquire_checkout_writer(self.directory, path, self.writer, force=True)
            self.assertEqual(caught.exception.owner_job_id, "owner")
            self.assertEqual(caught.exception.worktree_root, tree)
            self.assertEqual(caught.exception.target_path, path.resolve())
        for outside in (actual, managed, self.directory / "worktrees-other/owner", self.repo):
            self.assertIsNone(ws.detect_managed_worktree_owner(self.directory, outside))
        ws.register_checkout_reader(self.directory, alias, self.reader)
        with self.assertRaises(ws.DeleteReservationError) as caught:
            ws.reserve_checkout_deletion(self.directory, tree, job_id="owner",
                                         liveness_checker=lambda _: "unknown")
        self.assertEqual(caught.exception.reason, "active_readers")
        owner = replace(self.writer, job_id="owner")
        state = ws.acquire_checkout_writer(self.directory, nested, owner)
        self.assertEqual(state.checkout_realpath, str(tree))
        self.assertEqual(state.readers["r"], self.reader)
        with self.assertRaises(ws.CheckoutBusyError):
            ws.acquire_checkout_writer(self.directory, alias, self.writer, allow_foreign_worktree=True,
                                       liveness_checker=lambda _: "alive")
        self.assertTrue(ws.release_checkout_writer(self.directory, tree, "owner"))
        self.assertEqual(ws.acquire_checkout_writer(
            self.directory, alias, self.writer, allow_foreign_worktree=True
        ).writer, self.writer)


class TestPersistence(CheckoutCase):
    def test_every_transition_rejects_bad_locks_without_rewriting(self):
        actions = [
            self.inspect,
            lambda: ws.acquire_checkout_writer(*self.args, self.writer, force=True, liveness_checker=dead),
            lambda: ws.update_checkout_writer(*self.args, "w", lambda w: w),
            lambda: ws.release_checkout_writer(*self.args, "w"),
            lambda: ws.register_checkout_reader(*self.args, self.reader),
            lambda: ws.unregister_checkout_reader(*self.args, "r"),
            lambda: ws.transition_writer_to_takeover(*self.args, kind="manual", job_id="w", epoch="tk"),
            lambda: ws.handback_takeover(*self.args, job_id="w"),
            lambda: ws.set_checkout_quarantine(*self.args, job_id="w", reason="x"),
            lambda: ws.clear_checkout_quarantine(*self.args),
            lambda: ws.reserve_checkout_deletion(*self.args, job_id="w", liveness_checker=dead),
            lambda: ws.release_checkout_deletion(*self.args, job_id="w"),
        ]
        self.path.parent.mkdir(parents=True)
        for path in (self.old, self.path):
            for raw in (b"", b"{", b"\xff", b"null", b"{}", b'{"jobId":"w"}',
                        b'{"jobId":"w","repoRoot":"/x","childPid":false}',
                        b'{"lockSchemaVersion":2,"readers":{}}'):
                path.write_bytes(raw)
                with self.subTest(path=path, raw=raw), \
                     mock.patch.object(Path, "exists", side_effect=AssertionError), \
                     mock.patch.object(ws, "atomic_write_json", side_effect=AssertionError):
                    for action in actions:
                        with self.assertRaises(ws.CorruptCheckoutLockError) as caught:
                            action()
                        err = caught.exception
                        self.assertEqual(err.lock_path, path)
                        self.assertEqual(err.checkout_realpath, str(self.repo))
                        self.assertEqual(err.status, "corrupt")
                        self.assertTrue(err.detail)
                        self.assertEqual(path.read_bytes(), raw)
                if path == self.old:
                    self.assertFalse(self.path.exists())
            path.unlink()

    def test_io_errors_never_fall_back_or_repair(self):
        common.atomic_write_json(self.old, {"repoRoot": str(self.repo), "jobId": "legacy"})
        for path in (self.path, self.old):
            def read(target):
                if target == path:
                    return common.JsonReadResult("io_error", error="denied")
                return common.read_json_typed(target)

            with mock.patch.object(ws, "read_json_typed", side_effect=read):
                for action in (self.inspect,
                               lambda: ws.acquire_checkout_writer(*self.args, self.writer),
                               lambda: ws.repair_corrupt_checkout_lock(*self.args)):
                    with self.assertRaises(ws.CorruptCheckoutLockError) as caught:
                        action()
                    self.assertEqual(caught.exception.lock_path, path)
                    self.assertEqual(caught.exception.status, "io_error")
                    self.assertEqual(caught.exception.detail, "denied")
        self.assertTrue(self.old.is_file())
        self.assertFalse(self.path.exists())

    def test_legacy_migration_atomic_write_failure_and_success(self):
        payload = {"repoRoot": str(self.repo), "jobId": "legacy", "childPid": 42,
                   "childPidStartTime": "utc-v1:start", "updatedAt": "later"}
        common.atomic_write_json(self.old, payload)
        before = self.old.read_bytes()
        self.assertEqual(self.inspect().writer.pid, 42)
        self.assertFalse(self.old_flock.exists())
        self.assert_busy("active_writer", ws.acquire_checkout_writer, self.writer,
                         force=True, liveness_checker=lambda _: "unknown")
        with mock.patch.object(ws, "atomic_write_json", side_effect=OSError("disk full")), \
             self.assertRaisesRegex(OSError, "disk full"):
            ws.register_checkout_reader(*self.args, self.reader)
        self.assertEqual(self.old.read_bytes(), before)
        self.assertFalse(self.path.exists())

        def write(path, data):
            self.assert_locked(self.flock, self.old_flock)
            self.assertEqual(self.old.read_bytes(), before)
            common.atomic_write_json(path, data)

        with mock.patch.object(ws, "atomic_write_json", side_effect=write):
            state = ws.acquire_checkout_writer(*self.args, self.writer, liveness_checker=dead)
        self.assertEqual(state.writer.recovered_stale_from, "legacy")
        self.assertEqual(json.loads(self.path.read_bytes()), state.to_dict())
        self.assertFalse(self.old.exists())
        self.assertTrue(self.old_flock.exists())

    def test_v2_precedence_and_empty_removes_legacy(self):
        common.atomic_write_json(self.old, {"repoRoot": str(self.repo), "jobId": "legacy"})
        self.seed(writer=self.writer)
        self.assertEqual(self.inspect().writer, self.writer)
        ws.update_checkout_writer(*self.args, "w", lambda w: replace(w, child_pid=8))
        self.assertTrue(self.old.is_file())
        self.assertTrue(ws.release_checkout_writer(*self.args, "w"))
        self.assert_empty()
        common.atomic_write_json(self.old, {"repoRoot": str(self.repo), "jobId": "legacy"})
        self.assertTrue(ws.release_checkout_writer(*self.args, "legacy"))
        self.assert_empty()

    def test_valid_wrong_checkout_cannot_be_reclaimed_or_repaired(self):
        common.atomic_write_json(self.path, {"repoRoot": str(self.root), "jobId": "other"})
        for action in (self.inspect, lambda: ws.repair_corrupt_checkout_lock(*self.args)):
            with self.assertRaises(ws.CorruptCheckoutLockError):
                action()
        self.assertTrue(self.path.is_file())


class TestLiveness(unittest.TestCase):
    def test_fingerprints_reuse_and_ps_environment(self):
        result = subprocess.CompletedProcess([], 0, "  Wed Dec  2 00:00:00 2026\n")
        reader = common.ReaderHolder("r", pid=7, pid_start_time="utc-v1:Wed Dec  2 00:00:00 2026")
        check = ws.default_holder_liveness_checker
        with mock.patch.object(os, "kill") as kill, \
             mock.patch.object(subprocess, "run", return_value=result) as ps:
            for start in (None, "legacy", "utc-v1:", " "):
                self.assertEqual(check(replace(reader, pid_start_time=start)), "unknown")
            ps.assert_not_called()
            self.assertEqual(check(reader), "alive")
            kill.assert_called_with(7, 0)
            self.assertEqual(ps.call_args.args[0], ["ps", "-o", "lstart=", "-p", "7"])
            env = ps.call_args.kwargs["env"]
            self.assertEqual((env["TZ"], env["LC_ALL"]), ("UTC", "C"))
            self.assertEqual(check(replace(reader, pid_start_time="utc-v1:previous")), "dead")
            kill.side_effect = PermissionError()
            self.assertEqual(check(reader), "alive")
            kill.side_effect = ProcessLookupError()
            self.assertEqual(check(replace(reader, pid_start_time=None)), "dead")
            for exc in (OverflowError(), OSError("unexpected")):
                kill.side_effect = exc
                self.assertEqual(check(reader), "unknown")

    def test_ps_fails_or_process_exits_mid_probe(self):
        reader = common.ReaderHolder("r", pid=7, pid_start_time="utc-v1:t")
        for result in (subprocess.CompletedProcess([], 1, "ignore"), subprocess.CompletedProcess([], 0, ""),
                       subprocess.TimeoutExpired("ps", 1), FileNotFoundError()):
            for second, expected in ((None, "unknown"), (ProcessLookupError(), "dead")):
                with mock.patch.object(os, "kill", side_effect=[None, second]), \
                     mock.patch.object(subprocess, "run", side_effect=[result]):
                    self.assertEqual(ws.default_holder_liveness_checker(reader), expected)

    def test_writer_uses_every_pair_and_uncertainty_flags(self):
        check = ws.default_holder_liveness_checker
        self.assertEqual(check(common.WriterHolder("w")), "unknown")
        writer = common.WriterHolder(
            "w", child_pid=1, child_pid_start_time="c", supervisor_pid=2, supervisor_pid_start_time="s",
            owner_pid=3, owner_pid_start_time="o", launcher_pid=4, launcher_pid_start_time="l",
            pid=5, pid_start_time="p",
        )
        with mock.patch.object(ws, "_pid_liveness", return_value="dead") as inspect:
            self.assertEqual(check(writer), "dead")
            self.assertEqual(inspect.call_args_list, [mock.call(i, s) for i, s in enumerate("csolp", 1)])
            for flags in (dict(stop_pending=True), dict(remote_turn_confirmed_terminal=False),
                          dict(remote_turn_submit_uncertain=True)):
                self.assertEqual(check(replace(writer, **flags)), "unknown")
            inspect.side_effect = ["dead", "dead", "unknown", "dead", "dead"]
            self.assertEqual(check(writer), "unknown")
            inspect.side_effect = ["unknown", "dead", "dead", "alive", "dead"]
            self.assertEqual(check(replace(writer, stop_pending=True)), "alive")

    def test_takeover_reader_and_reservation(self):
        check = ws.default_holder_liveness_checker
        with mock.patch.object(os, "kill", side_effect=ProcessLookupError()) as kill:
            self.assertEqual(check(common.ReaderHolder("r")), "unknown")
            self.assertEqual(check(common.TakeoverHolder("manual", "w", "tk", pid=1)), "alive")
            self.assertEqual(check(common.DeleteReservation("d")), "alive")
            self.assertEqual(check(common.TakeoverHolder("exec", "w", "tk")), "unknown")
            kill.assert_not_called()
            self.assertEqual(check(common.TakeoverHolder("exec", "w", "tk", pid=1)), "dead")


class TestWriterReader(CheckoutCase):
    def test_gate_a1_missing_occupancy_key_blocks_reacquisition(self):
        for key in ("writer", "readers", "takeover", "quarantine", "deleteReservation"):
            with self.subTest(key=key):
                raw = self.seed(writer=self.writer).to_dict()
                del raw[key]
                common.atomic_write_json(self.path, raw)
                with self.assertRaises(ws.CorruptCheckoutLockError):
                    ws.acquire_checkout_writer(*self.args, common.WriterHolder("other"), liveness_checker=dead)

    def test_gate_a7_readonly_takeover_requires_exclusive_access(self):
        self.seed(writer=self.writer)
        self.assert_busy("active_writer", ws.transition_writer_to_takeover,
                         job_id="r", kind="manual", epoch="e", readonly=True,
                         liveness_checker=lambda _: "alive")

    def test_writer_same_run_and_recovery_while_readers_remain(self):
        ws.register_checkout_reader(*self.args, self.reader)
        state = ws.acquire_checkout_writer(*self.args, self.writer)
        self.assertEqual(state.readers, {"r": self.reader})
        updated = replace(self.writer, child_pid=42)
        check = mock.Mock(side_effect=AssertionError)
        self.assertEqual(ws.acquire_checkout_writer(
            *self.args, updated, liveness_checker=check
        ), replace(state, writer=updated))
        for other in (replace(self.writer, run_id="r2"), replace(self.writer, job_id="other")):
            for result in ("alive", "unknown", None, "", "DEAD", "gone_or_reused", False, []):
                exc = self.assert_busy("active_writer", ws.acquire_checkout_writer, other,
                                       force=True, liveness_checker=lambda _: result)
                self.assertEqual(exc.blocking_job_id, "w")
        state = ws.acquire_checkout_writer(*self.args, replace(self.writer, run_id="r2"),
                                           liveness_checker=dead)
        self.assertIsNone(state.writer.recovered_stale_from)
        state = ws.acquire_checkout_writer(*self.args, replace(self.writer, job_id="other"),
                                           liveness_checker=dead)
        self.assertEqual(state.writer.recovered_stale_from, "w")
        self.assertEqual(state.readers, {"r": self.reader})

    def test_update_and_release_match_all_fences_and_preserve_others(self):
        state = self.seed(writer=self.writer, readers={"r": self.reader})
        update = mock.Mock(side_effect=lambda w: replace(w, child_pid=7))
        for job, num, run in (("x", 2, "run"), ("w", 1, "run"), ("w", 2, "other")):
            kwargs = dict(expected_round=num, expected_run_id=run)
            self.assertIsNone(ws.update_checkout_writer(*self.args, job, update, **kwargs))
            self.assertFalse(ws.release_checkout_writer(*self.args, job, **kwargs))
        update.assert_not_called()
        for invalid in (None, self.reader, replace(self.writer, job_id="other")):
            with self.assertRaises(ValueError):
                ws.update_checkout_writer(*self.args, "w", lambda _: invalid)
        self.assertEqual(self.inspect(), state)
        kwargs = dict(expected_round=2, expected_run_id="run")
        self.assertEqual(ws.update_checkout_writer(*self.args, "w", update, **kwargs),
                         replace(state, writer=replace(self.writer, child_pid=7)))
        self.assertTrue(ws.release_checkout_writer(*self.args, "w", **kwargs))
        self.assertEqual(self.inspect(), replace(state, writer=None))
        self.assertFalse(ws.release_checkout_writer(*self.args, "w"))
        self.assertIsNone(ws.update_checkout_writer(*self.args, "w", update))

    def test_parallel_readers_and_run_fence(self):
        ws.acquire_checkout_writer(*self.args, self.writer)
        readers = [common.ReaderHolder(str(i), "r1") for i in range(16)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda r: ws.register_checkout_reader(*self.args, r), readers))
        self.assertEqual(self.inspect().readers, {r.job_id: r for r in readers})
        new = replace(readers[0], run_id="r2")
        ws.register_checkout_reader(*self.args, new)
        self.assertFalse(ws.unregister_checkout_reader(*self.args, "0", expected_run_id="r1"))
        self.assertFalse(ws.unregister_checkout_reader(*self.args, "absent"))
        with ThreadPoolExecutor(max_workers=8) as pool:
            removed = list(pool.map(lambda r: ws.unregister_checkout_reader(*self.args, r.job_id),
                                    readers[1:]))
        self.assertTrue(all(removed))
        self.assertEqual(self.inspect().writer, self.writer)
        ws.release_checkout_writer(*self.args, "w")
        self.assertEqual(self.inspect().readers, {"0": new})
        self.assertTrue(ws.unregister_checkout_reader(*self.args, "0", expected_run_id="r2"))
        self.assert_empty()

    def test_competing_writers_only_one_can_acquire(self):
        def acquire(job):
            try:
                return ws.acquire_checkout_writer(
                    *self.args, replace(self.writer, job_id=job), force=True,
                    liveness_checker=lambda _: "unknown",
                ).writer.job_id
            except ws.CheckoutBusyError as exc:
                self.assertEqual(exc.reason, "active_writer")
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            jobs = list(pool.map(acquire, [str(i) for i in range(16)]))
        self.assertEqual([job for job in jobs if job is not None], [self.inspect().writer.job_id])

    def test_registration_preserves_quarantine_and_takeover(self):
        for exclusive in (dict(takeover=self.manual), dict(quarantine=self.quarantine)):
            state = self.seed(**exclusive)
            updated = ws.register_checkout_reader(*self.args, self.reader, liveness_checker=dead)
            self.assertEqual(updated, replace(state, readers={"r": self.reader}))
            ws.unregister_checkout_reader(*self.args, "r")
            self.assertEqual(self.inspect(), state)

    def test_writer_conversion_is_one_commit_under_both_locks(self):
        for action, key in (
            (lambda: ws.transition_writer_to_takeover(
                *self.args, job_id="w", epoch="tk", kind="exec", pid=101, pid_start_time="utc-v1:p",
                expected_round=2, expected_run_id="run"
            ), "takeover"),
            (lambda: ws.set_checkout_quarantine(
                *self.args, job_id="w", reason="unproven", remote_thread_id="thread",
                expected_round=2, expected_run_id="run"
            ), "quarantine"),
        ):
            before = self.seed(writer=self.writer, readers={"r": self.reader})

            def commit(path, data):
                self.assert_locked(self.flock, self.old_flock)
                self.assertEqual(self.inspect(), before)
                self.assertIsNone(data["writer"])
                self.assertEqual(data[key]["jobId"], "w")
                common.atomic_write_json(path, data)

            with mock.patch.object(ws, "atomic_write_json", side_effect=OSError("full")), \
                 self.assertRaises(OSError):
                action()
            self.assertEqual(self.inspect(), before)
            with mock.patch.object(ws, "atomic_write_json", side_effect=commit) as write, \
                 mock.patch.object(ws, "file_flock", wraps=ws.file_flock) as locks:
                state = action()
            self.assertEqual(locks.call_count, 2)
            write.assert_called_once()
            self.assertEqual(self.inspect(), state)
            self.assertEqual(state.readers, before.readers)
            if key == "takeover":
                self.assertTrue(state.takeover.acquired_at)
                self.assertEqual((state.takeover.pid, state.takeover.pid_start_time), (101, "utc-v1:p"))
            else:
                self.assertTrue(state.quarantine.quarantined_at)
                self.assertEqual(state.quarantine.remote_thread_id, "thread")
                self.assertFalse(state.quarantine.physical_stop_proven)

    def test_fences_foreign_writer_and_idle_claim(self):
        before = self.seed(writer=self.writer)
        claim = ws.transition_writer_to_takeover
        args = dict(kind="manual", epoch="tk", job_id="w")
        for mismatch in (dict(expected_round=1), dict(expected_run_id="stale")):
            with self.assertRaises(ws.TakeoverStateError):
                claim(*self.args, **args, **mismatch, liveness_checker=dead)
            with self.assertRaises(ws.QuarantineStateError):
                ws.set_checkout_quarantine(*self.args, job_id="w", reason="x", **mismatch)
            self.assertEqual(self.inspect(), before)
        self.assert_busy("active_writer", ws.set_checkout_quarantine, job_id="other", reason="x")
        args["job_id"] = "other"
        for result in ("alive", "unknown", "invalid"):
            self.assert_busy("active_writer", claim, **args, liveness_checker=lambda _: result)
        claimed = claim(*self.args, **args, liveness_checker=dead)
        self.assertIsNone(claimed.writer)
        self.assertEqual(claimed.takeover.job_id, "other")
        ws.handback_takeover(*self.args, job_id="other")
        self.assertEqual(claim(*self.args, **args).takeover.kind, "manual")

    def test_manual_never_expires_even_if_checker_returns_dead(self):
        before = self.seed(takeover=self.manual)
        checker = mock.Mock(return_value="dead")
        self.assert_busy("active_takeover", ws.acquire_checkout_writer, self.writer, force=True,
                         liveness_checker=checker)
        for job in ("w", "other"):
            self.assert_busy("active_takeover", ws.transition_writer_to_takeover, job_id=job,
                             kind="exec", epoch="new", liveness_checker=checker)
        self.assert_busy("active_takeover", ws.reserve_checkout_deletion, job_id="w",
                         liveness_checker=checker, error=ws.DeleteReservationError)
        for args in ({}, {"job_id": "x"}, {"job_id": "w", "epoch": "wrong"},
                     {"clear_stale": True}, {"clear_stale": True, "job_id": "w"}):
            with self.assertRaises(ws.TakeoverStateError) as caught:
                ws.handback_takeover(*self.args, liveness_checker=checker, **args)
            self.assertEqual(caught.exception.takeover, self.manual)
            self.assertEqual(self.inspect(), before)
        checker.assert_not_called()
        self.assertTrue(ws.handback_takeover(*self.args, job_id="w", epoch="tk"))
        self.assertFalse(ws.handback_takeover(*self.args, job_id="w"))
        self.assert_empty()

    def test_exec_unknown_live_and_dead_handback(self):
        before = self.seed(takeover=self.exe)
        for result in ("alive", "unknown", None, True, "gone_or_reused"):
            checker = mock.Mock(return_value=result)
            for stale in (True, False):
                with self.assertRaises(ws.TakeoverStateError):
                    ws.handback_takeover(*self.args, job_id="w", clear_stale=stale,
                                         liveness_checker=checker)
            self.assert_busy("active_takeover", ws.acquire_checkout_writer, self.writer,
                             force=True, liveness_checker=checker)
            for job in ("w", "other"):
                self.assert_busy("active_takeover", ws.transition_writer_to_takeover,
                                 kind="manual", epoch="next", job_id=job, liveness_checker=checker)
            self.assert_busy("active_takeover", ws.reserve_checkout_deletion, job_id="d",
                             error=ws.DeleteReservationError, liveness_checker=checker)
            checker.assert_called_with(self.exe)
        for args in ({}, {"clear_stale": True, "job_id": "x"}, {"clear_stale": True, "epoch": "old"}):
            with self.assertRaises(ws.TakeoverStateError):
                ws.handback_takeover(*self.args, **args, liveness_checker=dead)
            self.assertEqual(self.inspect(), before)
        self.assertTrue(ws.handback_takeover(*self.args, clear_stale=True, liveness_checker=dead))
        self.assert_empty()
        self.seed(takeover=self.exe)
        self.assertTrue(ws.handback_takeover(*self.args, job_id="w", liveness_checker=dead))
        self.seed(takeover=self.exe)
        self.assertIsNone(ws.acquire_checkout_writer(*self.args, self.writer, liveness_checker=dead).takeover)
        self.seed(takeover=self.exe)
        state = ws.transition_writer_to_takeover(*self.args, job_id="new", epoch="e",
                                                 kind="manual", liveness_checker=dead)
        self.assertEqual(state.takeover.job_id, "new")

    def test_quarantine_barriers_and_explicit_clear(self):
        self.seed(takeover=self.manual, readers={"r": self.reader})
        self.assert_busy("active_takeover", ws.set_checkout_quarantine, job_id="w", reason="uncertain")
        ws.handback_takeover(*self.args, job_id="w")
        state = ws.set_checkout_quarantine(*self.args, job_id="w", reason="uncertain")
        self.assertIsNone(state.takeover)
        self.assertEqual(state.readers["r"], self.reader)
        ws.unregister_checkout_reader(*self.args, "r")
        self.assert_busy("quarantined", ws.acquire_checkout_writer, self.writer, force=True,
                         liveness_checker=dead)
        self.assert_busy("quarantined", ws.reserve_checkout_deletion, job_id="w",
                         error=ws.DeleteReservationError, liveness_checker=dead)
        self.assert_busy("quarantined", ws.transition_writer_to_takeover, job_id="w",
                         epoch="tk", kind="manual")
        with self.assertRaises(ws.QuarantineStateError) as caught:
            ws.clear_checkout_quarantine(*self.args, job_id="other")
        self.assertEqual(caught.exception.quarantine, state.quarantine)
        with self.assertRaises(ws.QuarantineStateError):
            ws.set_checkout_quarantine(*self.args, job_id="other", reason="overwrite")
        self.assertTrue(ws.clear_checkout_quarantine(*self.args, job_id="w"))
        self.assertFalse(ws.clear_checkout_quarantine(*self.args))
        self.assert_empty()


class TestDeletion(CheckoutCase):
    def test_atomic_prune_only_when_all_proven_dead(self):
        other = replace(self.reader, job_id="other")
        before = self.seed(writer=self.writer, readers={"r": self.reader, "other": other})
        for holder, reason in ((self.writer, "active_writer"), (other, "active_readers")):
            for result in ("alive", "unknown", False, "unexpected"):
                exc = self.assert_busy(reason, ws.reserve_checkout_deletion, job_id="d",
                                       error=ws.DeleteReservationError,
                                       liveness_checker=lambda h: result if h == holder else "dead")
                self.assertEqual(exc.blocking_job_id, holder.job_id)
                self.assertEqual(self.inspect(), before)
        with mock.patch.object(ws, "atomic_write_json", wraps=common.atomic_write_json) as write:
            state = ws.reserve_checkout_deletion(*self.args, job_id="d", liveness_checker=dead)
        write.assert_called_once()
        self.assertTrue(state.delete_reservation.reserved_at)
        self.assertEqual(state, common.CheckoutState(checkout_realpath=str(self.repo),
                                                     delete_reservation=state.delete_reservation))
        self.assertEqual(self.inspect(), state)

    def test_reservation_blocks_every_new_occupant_and_foreign_release(self):
        state = ws.reserve_checkout_deletion(*self.args, job_id="d")
        self.assertEqual(ws.reserve_checkout_deletion(*self.args, job_id="d"), state)
        self.assert_busy("delete_reserved", ws.acquire_checkout_writer, self.writer, force=True,
                         liveness_checker=dead)
        self.assert_busy("delete_reserved", ws.register_checkout_reader, self.reader)
        self.assert_busy("delete_reserved", ws.transition_writer_to_takeover,
                         job_id="d", kind="exec", epoch="new")
        self.assert_busy("delete_reserved", ws.set_checkout_quarantine, job_id="w", reason="x")
        self.assert_busy("delete_reserved", ws.reserve_checkout_deletion, job_id="other",
                         error=ws.DeleteReservationError, liveness_checker=dead)
        with self.assertRaises(TypeError):
            ws.reserve_checkout_deletion(*self.args, job_id="other", force=True)
        self.assertFalse(ws.release_checkout_deletion(*self.args, job_id="x"))
        self.assertEqual(self.inspect(), state)
        self.assertTrue(ws.release_checkout_deletion(*self.args, job_id="d"))
        self.assertFalse(ws.release_checkout_deletion(*self.args, job_id="d"))
        self.assert_empty()


class TestRepair(CheckoutCase):
    def setUp(self):
        super().setUp()
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b"{}")
        self.manifest = self.directory / "job.json"
        self.done = {"jobId": "job", "state": "done", "workDir": str(self.repo)}

    def repair(self, **kwargs):
        return ws.repair_corrupt_checkout_lock(*self.args, **kwargs)

    def test_gate_a5_unrelated_and_historical_null_proof(self):
        for m in (dict(self.done, physicalStopProven=None),
                  dict(self.done, workDir=str(self.root / "other"), childPid=False)):
            with self.subTest(m=m):
                common.atomic_write_json(self.manifest, m)
                self.assertTrue(self.repair(dry_run=True)["ok"])
        common.atomic_write_json(self.manifest, dict(self.done, abandoned=True, physicalStopProven=None))
        self.assertFalse(self.repair()["ok"])

    def test_default_scan_rejects_corrupt_unreadable_or_incomplete_manifest(self):
        for raw in (b"{", b"{}", b"[]", b"\xff", b'{"jobId":"job","state":"done"}',
                    json.dumps(dict(self.done, childPid=False)).encode(),
                    json.dumps(dict(self.done, stopPending=0)).encode()):
            self.manifest.write_bytes(raw)
            result = self.repair()
            self.assertFalse(result["ok"])
            self.assertTrue(result["blockingReferences"])
            self.assertEqual(self.path.read_bytes(), b"{}")
        self.manifest.unlink()
        self.manifest.mkdir()
        self.assertFalse(self.repair()["ok"])
        with mock.patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
            self.assertFalse(self.repair()["ok"])
        self.assertTrue(self.path.is_file())

    def test_all_manifest_barriers_including_nested_and_symlink_references(self):
        alias = self.root / "alias"
        alias.symlink_to(self.repo)
        unrelated = str(self.repo) + "-other"
        active = {"jobId": "active", "state": "running", "repoRoot": unrelated}
        cases = [
            dict(active, workDir=str(alias / "nested")),
            dict(active, repoRoot=str(self.repo)),
            dict(active, checkoutRealpath=str(self.repo)),
            dict(self.done, state="human_takeover"),
            dict(self.done, state="starting"),
            dict(self.done, stopPending=True),
            dict(self.done, appServerUrl="unix:///socket"),
            dict(self.done, appServerUrl="unix:///socket", remoteTurnConfirmedTerminal=False),
            dict(self.done, appServerUrl="unix:///socket", remoteTurnConfirmedTerminal=True,
                 remoteTurnSubmitUncertain=True),
            dict(self.done, quarantine={}),
            dict(self.done, quarantined=True),
            dict(self.done, abandoned=True, physicalStopProven=False),
        ]
        for index, payload in enumerate(cases):
            common.atomic_write_json(self.directory / f"ref-{index}.json", payload)
        common.atomic_write_json(self.manifest, active)
        result = self.repair(liveness_checker=dead)
        self.assertEqual(len(result["blockingReferences"]), len(cases))
        self.assertFalse(result["repaired"])
        self.assertEqual(self.path.read_bytes(), b"{}")

    def test_scan_continues_after_unreadable_and_semantically_invalid_manifests(self):
        (self.directory / "a.json").write_bytes(b"{")
        common.atomic_write_json(self.directory / "b.json", dict(self.done, abandoned=[]))
        common.atomic_write_json(self.directory / "c.json", dict(self.done, state="running"))
        report = self.repair()
        self.assertEqual([b["reason"] for b in report["blockingReferences"]],
                         ["corrupt", "invalid_manifest", "non_terminal"])
        for invalid in (None, {}, "", [None]):
            result = self.repair(manifest_scanner=lambda *_: invalid)
            self.assertFalse(result["ok"])
            self.assertTrue(result["blockingReferences"])
        self.assertEqual(self.path.read_bytes(), b"{}")

    def test_any_recorded_live_unknown_pid_blocks_and_dead_allows(self):
        for key in ("pid", "supervisorPid", "childPid", "ownerPid", "launcherPid"):
            payload = dict(self.done, **{key: 123, key + "StartTime": "utc-v1:time"})
            common.atomic_write_json(self.manifest, payload)
            for result in ("alive", "unknown", "", None, True):
                checker = mock.Mock(return_value=result)
                self.assertFalse(self.repair(liveness_checker=checker)["ok"])
                holder = checker.call_args.args[0]
                self.assertIsInstance(holder, common.WriterHolder)
                self.assertEqual(holder.to_dict()[key], 123)
                self.assertEqual(holder.to_dict()[key + "StartTime"], "utc-v1:time")
        self.assertTrue(self.repair(liveness_checker=dead)["repaired"])
        self.assert_empty()

    def test_repair_holds_checkout_then_manifest_locks_and_dry_run_retains_bytes(self):
        common.atomic_write_json(self.manifest, dict(self.done, appServerUrl="unix:///sock",
                                                      remoteTurnConfirmedTerminal=True))
        common.atomic_write_json(self.directory / "other.json",
                                 dict(self.done, state="running", workDir=str(self.repo) + "-other"))
        common.atomic_write_json(self.directory / "abandoned.json",
                                 dict(self.done, abandoned=True, physicalStopProven=True))

        def read(path):
            self.assert_locked(self.flock, self.old_flock)
            if path.parent == self.directory:
                self.assert_locked(self.flock.parent / f"job-{path.stem}.flock")
            return common.read_json_typed(path)

        with mock.patch.object(ws, "read_json_typed", side_effect=read):
            plan = self.repair(dry_run=True)
            self.assertTrue(plan["wouldRepair"])
            self.assertFalse(plan["repaired"])
            self.assertEqual(self.path.read_bytes(), b"{}")
            self.assertTrue(self.repair()["repaired"])
        self.assert_empty()
        self.assertTrue(self.manifest.exists())
        self.assertFalse(self.repair()["repaired"])
        self.old.write_bytes(b"{")
        self.assertTrue(self.repair()["repaired"])
        self.assert_empty()

    def test_injected_scan_rechecks_lock_and_refuses_valid_replacement(self):
        def scanner(directory, canonical):
            self.assertEqual((directory, canonical), (self.directory, str(self.repo)))
            self.assert_locked(self.flock, self.old_flock)
            self.seed(writer=self.writer)
            return [self.done]

        self.assertFalse(self.repair(manifest_scanner=lambda *_: [dict(self.done, stopPending=True)])["ok"])
        self.assertFalse(self.repair(manifest_scanner=mock.Mock(side_effect=OSError("denied")))["ok"])
        self.assertFalse(self.repair(manifest_scanner=scanner)["repaired"])
        self.assertEqual(self.inspect().writer, self.writer)
        self.assertFalse(self.repair(manifest_scanner=mock.Mock(side_effect=AssertionError))["repaired"])
        self.assertEqual(self.inspect().writer, self.writer)


class TestStopEvidence(unittest.TestCase):
    def assert_gates(self, evidence, permit):
        self.assertIs(ws.can_release_checkout_writer(evidence), permit)
        self.assertIs(ws.can_launch_takeover_exec(evidence), permit)

    def test_tree_remote_and_pending_matrix(self):
        for local, tree in (
            ({"child": "dead", "launcher": "gone_or_reused"}, "gone"),
            (["dead"], "gone"), ([], "unknown"), (["alive", "unknown"], "alive"),
            (["same", "dead"], "alive"), (["unknown", "dead"], "unknown"),
            ([None, "dead"], "unknown"), (["unexpected"], "unknown"),
        ):
            for probe, status in (
                ({"ok": True, "terminal": True}, "confirmed_stopped"),
                ({"ok": True, "terminal": False}, "still_active"),
                ({"ok": False, "terminal": True}, "unknown"),
                ({"ok": 1, "terminal": True}, "unknown"),
                ({"ok": True, "terminal": 1}, "unknown"),
                ("confirmed_stopped", "confirmed_stopped"), ("still_active", "still_active"),
                ("not_applicable", "unknown"), (None, "unknown"), ("unexpected", "unknown"),
            ):
                for unix in (True, False):
                    for pending in (True, False):
                        for killed in (True, False):
                            evidence = ws.evaluate_stop_evidence(
                                local_pid_states=local, kill_delivered=killed, remote_probe_result=probe,
                                is_remote_unix=unix, stop_pending_cleared=not pending,
                            )
                            allowed = tree == "gone" and (not unix or status == "confirmed_stopped") and not pending
                            self.assertEqual(evidence.tree_verdict, tree)
                            self.assertEqual(evidence.remote_status, status if unix else "not_applicable")
                            self.assertIs(evidence.kill_delivered, killed)
                            self.assertIs(evidence.child_stopped, allowed)
                            self.assertEqual(bool(evidence.reason), not allowed)
                            self.assert_gates(evidence, allowed)

    def test_inconsistent_evidence_never_authorizes(self):
        good = common.StopEvidence(True, "gone", False, "confirmed_stopped")
        for changes in (dict(child_stopped=False), dict(tree_verdict="alive"),
                        dict(tree_verdict="unknown"), dict(remote_status=None),
                        dict(remote_status="unknown"), dict(remote_status="still_active")):
            self.assert_gates(replace(good, **changes), False)


class TestSafeCleanup(CheckoutCase):
    def setUp(self):
        super().setUp()
        self.manifest = self.root / "job.json"
        self.manifest.write_text("done")
        self.result = self.repo / "result.json"
        self.result.write_text("verified")

    def test_preview_and_successful_order(self):
        with mock.patch.object(Path, "unlink", side_effect=AssertionError), \
             mock.patch.object(shutil, "rmtree", side_effect=AssertionError):
            plan = ws.delete_job_manifest_then_dir(self.manifest, self.repo, dry_run=True)
            self.assertTrue(plan["ok"])
            self.assertTrue(plan["wouldDeleteManifest"])
            self.assertTrue(plan["wouldDeleteJobDir"])
            self.assertEqual(plan["partialFailures"], [])
        self.assertEqual(self.result.read_text(), "verified")
        remove = shutil.rmtree

        def check(path):
            self.assertFalse(self.manifest.exists())
            self.assertEqual(self.result.read_text(), "verified")
            remove(path)

        with mock.patch.object(shutil, "rmtree", side_effect=check):
            result = ws.delete_job_manifest_then_dir(self.manifest, self.repo)
        self.assertEqual(result, dict(ok=True, manifestDeleted=True, jobDirDeleted=True, partialFailures=[]))
        self.assertFalse(self.repo.exists())
        self.assertTrue(ws.delete_job_manifest_then_dir(self.manifest, self.repo)["ok"])
        self.assertFalse(ws.delete_job_manifest_then_dir(self.manifest, None)["jobDirDeleted"])

    def test_manifest_unlink_error_protects_results(self):
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("denied")), \
             mock.patch.object(shutil, "rmtree", side_effect=AssertionError):
            result = ws.delete_job_manifest_then_dir(self.manifest, self.repo)
        self.assertFalse(result["ok"])
        self.assertFalse(result["manifestDeleted"])
        self.assertFalse(result["jobDirDeleted"])
        self.assertEqual(result["partialFailures"][0]["path"], str(self.manifest))
        self.assertEqual(self.manifest.read_text(), "done")
        self.assertEqual(self.result.read_text(), "verified")

    def test_rmtree_error_and_retry_when_manifest_absent(self):
        for exc in (OSError("disk error"), FileNotFoundError("nested file")):
            with mock.patch.object(shutil, "rmtree", side_effect=exc):
                result = ws.delete_job_manifest_then_dir(self.manifest, self.repo)
            self.assertFalse(result["ok"])
            self.assertTrue(result["manifestDeleted"])
            self.assertFalse(result["jobDirDeleted"])
            self.assertEqual(result["partialFailures"][0]["path"], str(self.repo))
            self.assertFalse(self.manifest.exists())
            self.assertTrue(self.result.exists())
        self.assertTrue(ws.delete_job_manifest_then_dir(self.manifest, self.repo)["ok"])
        self.assertFalse(self.repo.exists())

    def test_symlink_and_flock_refusal(self):
        link = self.root / "link"
        link.symlink_to(self.repo)
        with mock.patch.object(shutil, "rmtree", side_effect=AssertionError):
            result = ws.delete_job_manifest_then_dir(self.manifest, link)
            self.assertTrue(result["manifestDeleted"])
            self.assertFalse(result["jobDirDeleted"])
            self.assertFalse(result["ok"])
            self.assertTrue(result["partialFailures"])
            self.assertTrue(link.is_symlink())
            self.assertTrue(self.result.is_file())
            nested = self.repo / "locks" / "x.flock"
            nested.parent.mkdir()
            nested.touch()
            plan = ws.delete_job_manifest_then_dir(self.manifest, self.repo, dry_run=True)
            self.assertFalse(plan["wouldDeleteJobDir"])
            self.assertFalse(ws.delete_job_manifest_then_dir(nested, None)["ok"])
            self.assertFalse(ws.delete_job_manifest_then_dir(self.manifest, self.repo)["ok"])
            self.assertTrue(nested.is_file())


if __name__ == "__main__":
    unittest.main()
