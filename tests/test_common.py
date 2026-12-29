"""Regression tests for the shared contracts, independent of either runner."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import sys
import tempfile
import unittest
from copy import deepcopy
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from unittest import mock

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import agy2codex_common as common


def result(version=2):
    payload = {
        "status": "done",
        "summary": "完成",
        "files_changed": ["src/example.py"],
        "verification": [{"command": "test", "passed": True, "output_excerpt": "passed"}],
        "question_for_parent": None,
        "options": [],
        "blocker_reason": None,
    }
    if version == 2:
        payload.update(discovered_invariants=["example.py:1"], tried_and_rejected=["old API removed"])
    return payload


class TestHelpers(unittest.TestCase):
    def test_utc_format_precision_and_parsing(self):
        self.assertIs(common.now_utc().tzinfo, timezone.utc)
        instant = datetime(2026, 12, 1, 0, 1, 2, 345999, tzinfo=timezone.utc)
        with mock.patch.object(common, "now_utc", return_value=instant):
            text = common.now_iso()
        self.assertEqual(text, "2026-12-01T00:01:02.345Z")
        self.assertEqual(common.parse_iso("  " + text + "\n"), instant.replace(microsecond=345000))
        self.assertEqual(common.parse_iso(text[:-1]), common.parse_iso(text))
        self.assertEqual(common.parse_iso(text[:-1] + "+08:00").utcoffset(), timedelta(hours=8))
        for invalid in (None, 42, "", " ", "2025-02-29", "not a timestamp"):
            self.assertIsNone(common.parse_iso(invalid))

    def test_scrub_only_designated_variables_and_copy(self):
        scrubbed = {
            "ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_AGENT",
            "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_ROOT_CONVERSATION_ID",
            "ANTIGRAVITY_SOURCE_METADATA",
        }
        self.assertIsInstance(common.SCRUBBED_CHILD_ENV_VARS, frozenset)
        self.assertEqual(common.SCRUBBED_CHILD_ENV_VARS, scrubbed)
        keep = {"PATH": "/bin", "ANTIGRAVITY_OTHER": "ok"}
        env = {**keep, **dict.fromkeys(scrubbed, "test")}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(common.build_child_codex_env(), keep)
            self.assertEqual(common.build_child_codex_env({}), {})
        copy = common.build_child_codex_env(MappingProxyType(env))
        self.assertEqual(copy, keep)
        copy.clear()
        self.assertEqual(set(env), scrubbed | keep.keys())

    def test_shell_wrappers_and_fallbacks(self):
        for command, expected in (
            (' /bin/zsh -lc "ls -l" ', "ls -l"),
            ("bash -c '  echo a  '", "echo a"),
            ("/usr/bin/dash -ec 'pwd'", "pwd"),
            ("ash -c ls -la", "ls -la"),
            ("sh -c 'unterminated", "'unterminated"),
            ("sh -c 'a' 'b'", "a' 'b"),
            (" fish -c 'hello' ", "fish -c 'hello'"),
            ("   ", ""),
        ):
            with self.subTest(command=command):
                self.assertEqual(common._unwrap_shell_command(command), expected)


class FileTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "record.json"


class TestAtomicIO(FileTestCase):
    def test_atomic_json_utf8_permissions_and_order(self):
        path = self.root / "new" / "nested" / "lock.json"
        expected = '{\n  "name": "测试"\n}\n'.encode()
        replace = os.replace
        fsync = os.fsync
        events = []

        def check_sync(fd):
            self.assertEqual(os.fstat(fd).st_size, len(expected))
            events.append("fsync")
            fsync(fd)

        def check_replace(src, dst):
            temp = Path(src)
            self.assertEqual(temp.parent, path.parent)
            self.assertTrue(temp.match(".lock.json.*.tmp"))
            self.assertEqual(dst, str(path))
            self.assertEqual(stat.S_IMODE(temp.stat().st_mode), 0o640)
            self.assertEqual(temp.read_bytes(), expected)
            events.append("replace")
            replace(src, dst)

        with mock.patch.object(os, "fsync", side_effect=check_sync), \
             mock.patch.object(os, "replace", side_effect=check_replace):
            common.atomic_write_json(str(path), {"name": "测试"}, mode=0o640)
        self.assertEqual(events, ["fsync", "replace"])
        self.assertEqual(path.read_bytes(), expected)
        with mock.patch.object(os, "fchmod") as chmod:
            common.atomic_write_text(path, "new")
            chmod.assert_not_called()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(path.read_bytes(), b"new")

    def test_failures_cleanup_preserve_original_and_close_fd(self):
        self.path.write_bytes(b"old")
        mkstemp = tempfile.mkstemp
        created = []

        def track(*args, **kwargs):
            fd, name = mkstemp(*args, **kwargs)
            created.append(fd)
            return fd, name

        for op in ("fdopen", "fchmod", "fsync", "replace"):
            with self.subTest(op=op), mock.patch.object(tempfile, "mkstemp", side_effect=track), \
                 mock.patch.object(os, op, side_effect=OSError(op)):
                with self.assertRaisesRegex(OSError, op):
                    common.atomic_write_text(self.path, "new", mode=0o600)
                with self.assertRaises(OSError) as caught:
                    os.fstat(created[-1])
                self.assertEqual(caught.exception.errno, errno.EBADF)
                self.assertEqual(list(self.root.iterdir()), [self.path])
                self.assertEqual(self.path.read_bytes(), b"old")
        with self.assertRaises(UnicodeEncodeError):
            common.atomic_write_text(self.path, "\ud800")
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_direct_binary_read_and_bounded_size(self):
        raw = '{"汉":1}'.encode()
        self.path.write_bytes(raw)
        with mock.patch.object(Path, "exists", side_effect=AssertionError), \
             mock.patch.object(Path, "is_file", side_effect=AssertionError):
            value = common.read_json_typed(str(self.path), max_bytes=len(raw))
            self.assertEqual(value, common.JsonReadResult("valid", {"汉": 1}, None, raw))
        for size in (0, len(raw) - 1):
            opener = mock.mock_open(read_data=raw)
            with mock.patch.object(Path, "open", opener):
                value = common.read_json_typed(self.path, max_bytes=size)
            opener.assert_called_once_with("rb")
            opener().read.assert_called_once_with(size + 1)
            self.assertEqual(value, common.JsonReadResult(
                "corrupt", error=f"JSON file exceeds max_bytes ({size})"
            ))
        for invalid in (True, False, -1, 2.0, "3", []):
            with self.assertRaises(ValueError):
                common.read_json_typed(self.root / "missing", max_bytes=invalid)

    def test_io_errors_are_distinct_from_missing(self):
        self.path.write_bytes(b"{}")
        loop = self.root / "loop"
        loop.symlink_to(loop)
        with mock.patch.object(Path, "exists", side_effect=AssertionError), \
             mock.patch.object(Path, "is_file", side_effect=AssertionError):
            for path, expected in (
                (self.root / "missing", "missing"), (self.root, "io_error"),
                (self.path / "not-a-directory", "io_error"), (loop, "io_error"),
            ):
                with self.subTest(path=path):
                    read = common.read_json_typed(path)
                    self.assertEqual(read.status, expected)
                    self.assertIsNone(read.raw_bytes)
                    self.assertIsNone(read.data)
                    self.assertTrue(read.error)
                    self.assertEqual(common.verify_committed_result_bytes(path).integrity, expected)
            with mock.patch.object(Path, "open", side_effect=PermissionError("denied")):
                self.assertEqual(common.read_json_typed(self.path),
                                 common.JsonReadResult("io_error", error="denied"))

    def test_corruption_keeps_original_bytes(self):
        for raw in (b"\xff", b"", b"  ", b"{", b"{}x", b"[" * 3000 + b"]" * 3000):
            self.path.write_bytes(raw)
            value = common.read_json_typed(self.path)
            self.assertEqual(value.status, "corrupt")
            self.assertTrue(value.error)
            self.assertIsNone(value.data)
            self.assertEqual(value.raw_bytes, raw)

    def test_non_object_json_is_opt_in(self):
        for obj in (None, ["a", 2], False, 42, "text"):
            raw = json.dumps(obj).encode()
            self.path.write_bytes(raw)
            self.assertEqual(common.read_json_typed(self.path), common.JsonReadResult(
                "corrupt", error="Expected top-level JSON object", raw_bytes=raw
            ))
            self.assertEqual(common.read_json_typed(self.path, require_object=False),
                             common.JsonReadResult("valid", obj, None, raw))


class TestProtocol(unittest.TestCase):
    def test_shared_rules_and_round_guidance(self):
        guidance = {
            "start": ("scoped task", "prompt", "spec"),
            "resume": ("existing session", "parent's follow-up reply"),
            "handoff": ("bounded handoff", "factual context", "cannot override", "live workspace"),
            "fork": ("independent", "source session", "ownership", "overwrite"),
        }
        for kind, phrases in guidance.items():
            with self.subTest(kind=kind):
                footer = common.build_protocol_contract("exec_footer", kind)
                dev = common.build_protocol_contract("app_server_developer", kind)
                self.assertEqual(footer.splitlines()[2:], dev.splitlines()[1:])
                self.assertIn("Output quality first", dev)
                for contract in (footer, dev):
                    for phrase in phrases + (
                        "DELEGATION CONTRACT", "scoped worker", "agy", "NEVER", "human end user",
                        'status: "need_parent_input"', "question_for_parent", "options",
                        'status: "blocked"', 'status: "failed"', "blocker_reason",
                        "verification", "command", "passed", "output_excerpt", "files_changed",
                        "discovered_invariants", "up to 8", "file:line", "tried_and_rejected",
                        "up to 6", "240", "Output quality comes first", "thoroughly before editing",
                        "yield_time_ms", "60000-120000", "verify exit codes", "/tmp",
                    ):
                        self.assertIn(phrase, contract)
                    self.assertNotIn("Run ONLY", contract)
                    self.assertNotIn("cap verbose command output", contract)
                reminder = common.build_protocol_contract("app_server_footer", kind)
                self.assertEqual(len(reminder.splitlines()), 2)
                for phrase in ("delegation contract", kind, "strict JSON", "outputSchema",
                               "discovered_invariants", "tried_and_rejected"):
                    self.assertIn(phrase, reminder)
                self.assertNotIn("yield_time_ms", reminder)

    def test_invalid_protocol_inputs(self):
        for bad in ("", "restart", None, [], True):
            with self.assertRaises(ValueError):
                common.build_protocol_contract(bad, "start")
            with self.assertRaises(ValueError):
                common.build_protocol_contract("app_server_footer", bad)


class TestResultSchema(unittest.TestCase):
    def test_exact_schema_file_and_versions(self):
        schema = json.loads((SRC_DIR / "result.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(common.RESULT_SCHEMA_V2, schema)
        self.assertEqual(common.build_wire_output_schema(), schema)
        self.assertEqual(common.CURRENT_RESULT_SCHEMA_VERSION, 2)
        self.assertEqual((common.RESULT_SCHEMA_VERSION_V1, common.RESULT_SCHEMA_VERSION_V2), (1, 2))
        self.assertEqual(common.VALID_RESULT_STATUSES, {"done", "need_parent_input", "failed", "blocked"})
        self.assertEqual(common.TERMINAL_STATES,
                         common.VALID_RESULT_STATUSES | {"human_takeover", "cancelled"})
        self.assertEqual(common.REQUIRED_VERIFICATION_KEYS, {"command", "passed", "output_excerpt"})
        for version, source, required in (
            (1, common.RESULT_SCHEMA_V1, common.REQUIRED_RESULT_KEYS_V1),
            (2, common.RESULT_SCHEMA_V2, common.REQUIRED_RESULT_KEYS_V2),
        ):
            self.assertFalse(source["additionalProperties"])
            self.assertEqual(list(result(version)), source["required"])
            self.assertEqual(set(result(version)), required)
            self.assertEqual(source["properties"].keys(), required)
            for key in required:
                self.assertEqual(source["properties"][key], schema["properties"][key])
        for key, limit in (("discovered_invariants", 8), ("tried_and_rejected", 6)):
            self.assertEqual(schema["properties"][key]["maxItems"], limit)
            self.assertEqual(schema["properties"][key]["items"], {"type": "string", "maxLength": 240})

    def test_wire_projection_removes_only_constraints_and_is_isolated(self):
        for version in (1, 2):
            original = common.build_wire_output_schema(version)
            expected = deepcopy(original)
            if version == 2:
                for key in ("discovered_invariants", "tried_and_rejected"):
                    del expected["properties"][key]["maxItems"]
                    del expected["properties"][key]["items"]["maxLength"]
            wire = common.build_wire_output_schema(version, strip_constraints=True)
            self.assertEqual(wire, expected)
            wire["required"].clear()
            wire["properties"]["status"]["enum"].clear()
            self.assertEqual(common.build_wire_output_schema(version), original)
            original["properties"]["verification"]["items"]["properties"].clear()
            self.assertNotEqual(common.build_wire_output_schema(version), original)

    def assert_invalid(self, data, version=None):
        before = deepcopy(data)
        ok, parsed, error = common.validate_result_payload(data, schema_version=version)
        self.assertFalse(ok, data)
        self.assertIsNone(parsed)
        self.assertTrue(error)
        self.assertEqual(before, data)

    def test_invalid_versions_and_non_objects(self):
        for bad in (True, False, 0, 3, "1", 1.0, 2.0, []):
            self.assert_invalid(result(), bad)
            with self.assertRaises(ValueError):
                common.build_wire_output_schema(bad)
        with self.assertRaises(ValueError):
            common.build_wire_output_schema(None)
        for bad in ([], True, 1, "{}", None):
            self.assert_invalid(bad)

    def test_validate_versions_and_preserve_payload(self):
        for version in (1, 2):
            for status in common.VALID_RESULT_STATUSES:
                base = dict(result(version), status=status)
                if version == 2 and status == "need_parent_input":
                    base["question_for_parent"] = "Which approach?"
                if version == 2 and status == "blocked":
                    base["blocker_reason"] = "No access"
                expected = deepcopy(base)
                for requested in (None, version):
                    self.assertEqual(common.validate_result_payload(base, schema_version=requested),
                                     (True, expected, None))
                    self.assertEqual(base, expected)
                self.assert_invalid(base, 3 - version)

    def test_exact_keys_and_all_field_types(self):
        for version in (1, 2):
            base = result(version)
            for key in base:
                missing = base.copy()
                del missing[key]
                self.assert_invalid(missing, version)
                self.assert_invalid(missing)
            self.assert_invalid(dict(base, unexpected="extra"))
            for key, invalid in (
                ("status", "cancelled"), ("status", []), ("summary", None),
                ("files_changed", "one"), ("files_changed", ["one", False]),
                ("verification", {}), ("question_for_parent", True),
                ("options", ("x",)), ("options", [None]), ("blocker_reason", 3),
            ):
                with self.subTest(version=version, key=key, invalid=invalid):
                    self.assert_invalid(dict(base, **{key: invalid}))
            good = base["verification"][0]
            for item in (None, {"command": "x", "passed": False}, dict(good, extra=True),
                         dict(good, command=1), dict(good, output_excerpt=[]),
                         dict(good, passed=1), dict(good, passed=0), dict(good, passed="true")):
                self.assert_invalid(dict(base, verification=[good, item]))

    def test_required_nonblank_fields_v2_only(self):
        for status, key in (("need_parent_input", "question_for_parent"), ("blocked", "blocker_reason")):
            for blank in (None, "", " \t\n", "\u3000"):
                self.assert_invalid(dict(result(), status=status, **{key: blank}))
                legacy = dict(result(1), status=status, **{key: blank})
                self.assertEqual(common.validate_result_payload(legacy), (True, legacy, None))

    def test_insight_limits_and_types(self):
        for key, limit in (("discovered_invariants", 8), ("tried_and_rejected", 6)):
            for valid in ([], ["汉" * 240] * limit):
                base = dict(result(), **{key: valid})
                self.assertEqual(common.validate_result_payload(base), (True, base, None))
            for invalid in (None, "", ["x", True], ["汉" * 241], ["x"] * (limit + 1)):
                self.assert_invalid(dict(result(), **{key: invalid}))

    def test_insight_extraction_is_safe_and_detached(self):
        payload = result()
        before = deepcopy(payload)
        first, second = common.extract_result_insights(payload)
        self.assertEqual((first, second), (["example.py:1"], ["old API removed"]))
        first.clear()
        second.append("new")
        self.assertEqual(payload, before)
        self.assertEqual(common.extract_result_insights(result(1)), ([], []))
        self.assertEqual(common.extract_result_insights(
            {"discovered_invariants": [1, "a", None], "tried_and_rejected": "bad"}
        ), (["a"], []))


class TestResultVerification(FileTestCase):
    def test_hash_helpers(self):
        for raw in (b"", b"abc", b"\xff" * (1024 * 1024 + 1)):
            self.path.write_bytes(raw)
            digest = hashlib.sha256(raw).hexdigest()
            self.assertEqual(common.compute_bytes_sha256(raw), digest)
            self.assertEqual(common.compute_file_sha256(str(self.path)), digest)

    def test_single_read_even_if_replaced(self):
        read_bytes = Path.read_bytes

        def replace_after_read(path):
            raw = read_bytes(path)
            path.write_bytes(b"tampered")
            return raw

        for version in (1, 2):
            payload = result(version)
            raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode()
            digest = hashlib.sha256(raw).hexdigest()
            for expected in (None, version):
                self.path.write_bytes(raw)
                with mock.patch.object(Path, "read_bytes", autospec=True, side_effect=replace_after_read) as read, \
                     mock.patch.object(Path, "exists", side_effect=AssertionError), \
                     mock.patch.object(Path, "is_file", side_effect=AssertionError):
                    checked = common.verify_committed_result_bytes(
                        str(self.path), expected_sha256=" " + digest.upper() + "\n",
                        expected_schema_version=expected, expected_status="done",
                    )
                read.assert_called_once_with(self.path)
                self.assertEqual(checked, common.ResultVerification("ok", payload, digest, version))
                self.assertEqual(self.path.read_bytes(), b"tampered")

    def test_read_errors_never_return_partial_results(self):
        for exc, status in (
            (FileNotFoundError("missing"), "missing"),
            (PermissionError("denied"), "io_error"),
            (OSError(errno.EIO, "read failed"), "io_error"),
        ):
            with mock.patch.object(Path, "read_bytes", side_effect=exc) as read:
                checked = common.verify_committed_result_bytes(self.path, expected_schema_version=2)
            read.assert_called_once_with()
            self.assertEqual(checked, common.ResultVerification(status, error=str(exc)))

    def test_integrity_order_metadata_and_no_untrusted_payload(self):
        raw1 = json.dumps(result(1)).encode()
        raw2 = json.dumps(result(2)).encode()
        cases = [
            (b"\xff", "digest_mismatch", None, {"expected_sha256": "0" * 64}),
            (b"null", "schema_invalid", None, {}),
            (b"{}", "schema_invalid", 1, {"expected_schema_version": 1}),
            (raw2, "schema_invalid", 1, {"expected_schema_version": 1}),
            (raw1, "schema_invalid", 2, {"expected_schema_version": 2}),
            (raw2, "status_mismatch", 2, {}),
            (raw1, "status_mismatch", 1, {"expected_schema_version": 1}),
        ]
        for raw in (b"", b"\n\t", b"{", b"\xff", b"[" * 3000 + b"]" * 3000):
            cases.append((raw, "decode_error", None, {"expected_schema_version": 2}))
        for raw, status, version, kwargs in cases:
            with self.subTest(status=status, version=version, kwargs=kwargs):
                with mock.patch.object(Path, "read_bytes", return_value=raw) as read:
                    checked = common.verify_committed_result_bytes(
                        self.path, expected_status="failed", **kwargs
                    )
                read.assert_called_once_with()
                self.assertEqual(checked.integrity, status)
                self.assertIsNone(checked.payload)
                self.assertEqual(checked.sha256, hashlib.sha256(raw).hexdigest())
                self.assertEqual(checked.schema_version, version)
                self.assertTrue(checked.error)


class TestRecords(unittest.TestCase):
    def test_camel_case_round_trips_and_frozen_attributes(self):
        for cls, raw in (
            (common.StopEvidence, {
                "childStopped": True, "treeVerdict": "stopped", "killDelivered": False,
                "remoteStatus": "completed", "reason": None,
            }),
            (common.ReaderHolder, {
                "jobId": "read", "runId": "run", "pid": 123, "pidStartTime": "time",
                "acquiredAt": "now",
            }),
            (common.TakeoverHolder, {
                "jobId": "job", "kind": "exec", "epoch": "tk-1", "pid": 456,
                "pidStartTime": "time", "acquiredAt": "now",
            }),
            (common.QuarantineRecord, {
                "jobId": "job", "reason": "uncertain", "physicalStopProven": False,
                "remoteThreadId": "thread", "quarantinedAt": "now",
            }),
            (common.DeleteReservation, {"jobId": "job", "reservedAt": "now"}),
        ):
            with self.subTest(cls=cls):
                obj = cls.from_dict(raw)
                self.assertEqual(obj.to_dict(), raw)
                self.assertEqual(cls.from_dict(obj.to_dict()), obj)
                with self.assertRaises(FrozenInstanceError):
                    obj.extra = True
                for invalid in (None, [], {}, dict(raw, unknown=True)):
                    with self.assertRaises(ValueError):
                        cls.from_dict(invalid)

    def test_required_fields_and_type_guards(self):
        for cls, fields, invalid in (
            (common.StopEvidence, dict(childStopped=True, treeVerdict="gone", killDelivered=False),
             dict(childStopped=1, treeVerdict=[], killDelivered=0, remoteStatus=2, reason=False)),
            (common.ReaderHolder, dict(jobId="job"),
             dict(jobId=" ", runId=1, pid=False, pidStartTime=0, acquiredAt=[])),
            (common.WriterHolder, dict(jobId="job"),
             dict(jobId="", round=True, stopPending=0, remoteTurnConfirmedTerminal=1,
                  remoteTurnSubmitUncertain=None, preSubmitTurnIds=["x", None])),
            (common.TakeoverHolder, dict(kind="manual", jobId="job", epoch="e"),
             dict(kind="shell", jobId="", epoch=" ", pid=True, pidStartTime=1, acquiredAt={})),
            (common.QuarantineRecord, dict(jobId="job", reason="unknown"),
             dict(jobId=" ", reason="", physicalStopProven=1, remoteThreadId=1, quarantinedAt=False)),
            (common.DeleteReservation, dict(jobId="job"), dict(jobId=None, reservedAt=1)),
        ):
            self.assertIsInstance(cls.from_dict(fields), cls)
            for key in fields:
                incomplete = fields.copy()
                del incomplete[key]
                with self.subTest(cls=cls, missing=key), self.assertRaises(ValueError):
                    cls.from_dict(incomplete)
            for key, value in invalid.items():
                with self.subTest(cls=cls, key=key), self.assertRaises(ValueError):
                    cls.from_dict(dict(fields, **{key: value}))

    def test_constructor_validation(self):
        with self.assertRaises(ValueError):
            common.TakeoverHolder("manual", "job", "")
        with self.assertRaises(ValueError):
            common.QuarantineRecord("job", "bad", physical_stop_proven=1)
        with self.assertRaises(ValueError):
            common.DeleteReservation(" ")
        with self.assertRaises(ValueError):
            common.RoundCommitRecord(True, "run", "done", False)
        with self.assertRaises(ValueError):
            common.CheckoutState(lock_schema_version=True)


class TestCheckoutState(unittest.TestCase):
    def setUp(self):
        self.v2 = common.CheckoutState(checkout_realpath="/repo").to_dict()
        self.legacy = {
            "jobId": "old", "round": 3, "runId": "run", "repoRoot": "/repo",
            "backend": "app-server", "appServerUrl": "unix:///socket",
            "childThreadId": "t", "activeTurnId": "a", "lastTurnId": "l", "lastTurnRunId": "r",
            "remoteTurnConfirmedTerminal": False, "remoteTurnSubmitUncertain": True,
            "preSubmitTurnIds": ["previous"], "stopPending": True, "stopPendingRunId": "run",
            "ownerPid": 1, "ownerPidStartTime": "o", "launcherPid": 2, "launcherPidStartTime": "l",
            "supervisorPid": 3, "supervisorPidStartTime": "s", "childPid": 4, "childPidStartTime": "c",
            "acquiredAt": "now", "recoveredStaleFrom": "stale", "updatedAt": "later",
        }

    def assert_corrupt(self, raw):
        ok, state, error = common.parse_checkout_state_record(raw)
        self.assertFalse(ok, raw)
        self.assertIsNone(state)
        self.assertTrue(error)
        with self.assertRaises(ValueError):
            common.CheckoutState.from_dict(raw)

    def test_complete_v2_and_reader_id_from_key(self):
        raw = dict(
            self.v2,
            writer={"jobId": "write", "runId": "run", "pid": 33},
            readers={"one": {"pid": 6}, "two": {"jobId": "two", "runId": "r"}},
        )
        before = deepcopy(raw)
        state = common.CheckoutState.from_dict(raw)
        self.assertEqual(raw, before)
        self.assertEqual(state.writer, common.WriterHolder("write", "run", 33))
        self.assertEqual(state.readers, {"one": common.ReaderHolder("one", pid=6),
                                         "two": common.ReaderHolder("two", "r")})
        for key, holder in (("takeover", common.TakeoverHolder("manual", "hold", "e")),
                            ("quarantine", common.QuarantineRecord("q", "unknown")),
                            ("deleteReservation", common.DeleteReservation("delete"))):
            self.assert_corrupt(dict(raw, **{key: holder.to_dict()}))
            other = dict(self.v2, **{key: holder.to_dict()})
            self.assertEqual(common.CheckoutState.from_dict(other).to_dict(), other)
        encoded = state.to_dict()
        self.assertEqual(set(encoded), set(raw))
        self.assertEqual(common.CheckoutState.from_dict(encoded), state)
        encoded["readers"].clear()
        self.assertEqual(len(state.readers), 2)
        self.assertEqual(common.CheckoutState.from_dict(self.v2),
                         common.CheckoutState(checkout_realpath="/repo"))

    def test_v2_fails_closed(self):
        for version in (True, False, None, 1, 3, "2", 2.0, []):
            self.assert_corrupt(dict(self.v2, lockSchemaVersion=version))
        for key in self.v2:
            incomplete = self.v2.copy()
            del incomplete[key]
            self.assert_corrupt(incomplete)
        self.assert_corrupt(dict(self.v2, unknown=None))
        for path in (None, "", " ", 42):
            self.assert_corrupt(dict(self.v2, checkoutRealpath=path))
        for readers in (
            [], None, {"": {}}, {1: {}}, {" ": {}}, {"a": []}, {"a": None},
            {"a": {"jobId": "b"}}, {"a": {"jobId": None}}, {"a": {"pid": True}},
            {"a": {"pid": 0}}, {"a": {"acquiredAt": False}}, {"a": {"other": "unknown"}},
        ):
            self.assert_corrupt(dict(self.v2, readers=readers))
        for key in ("writer", "takeover", "quarantine", "deleteReservation"):
            for invalid in (False, [], {}, {"jobId": " "}):
                self.assert_corrupt(dict(self.v2, **{key: invalid}))
        self.assert_corrupt(dict(self.v2, writer={"jobId": "x", "childPid": False}))
        self.assert_corrupt(dict(self.v2, takeover={"jobId": "x", "kind": "exec"}))

    def test_legacy_upgrade_preserves_all_lock_fields_and_is_detached(self):
        before = deepcopy(self.legacy)
        state = common.CheckoutState.from_dict(self.legacy)
        self.assertEqual(self.legacy, before)
        self.assertEqual(state.lock_schema_version, 2)
        self.assertEqual(state.checkout_realpath, "/repo")
        self.assertEqual(state.readers, {})
        self.assertIsNone(state.takeover)
        self.assertIsNone(state.quarantine)
        self.assertIsNone(state.delete_reservation)
        expected = dict(before, pid=4, pidStartTime="c")
        del expected["repoRoot"]
        self.assertEqual(state.writer.to_dict(), expected)
        encoded = state.to_dict()
        self.assertEqual(common.CheckoutState.from_dict(encoded), state)
        self.legacy["preSubmitTurnIds"].clear()
        encoded["writer"]["preSubmitTurnIds"].clear()
        self.assertEqual(state.writer.pre_submit_turn_ids, ["previous"])
        with self.assertRaises(FrozenInstanceError):
            state.writer.pid = 42

    def test_legacy_pid_and_start_time_are_paired(self):
        for child, supervisor, owner, expected in (
            (4, 3, 1, (4, "c")), (None, 3, 1, (3, "s")), (None, None, 1, (1, "o")),
            (None, None, None, (None, None)),
        ):
            raw = dict(self.legacy, childPid=child, supervisorPid=supervisor, ownerPid=owner)
            writer = common.CheckoutState.from_dict(raw).writer
            self.assertEqual((writer.pid, writer.pid_start_time), expected)
        writer = common.CheckoutState.from_dict(dict(self.legacy, childPidStartTime=None)).writer
        self.assertEqual((writer.pid, writer.pid_start_time), (4, None))
        state = common.CheckoutState.from_dict({"repoRoot": "/repo", "jobId": "old"})
        self.assertEqual(state.writer, common.WriterHolder("old"))

    def test_reject_partial_or_malformed_legacy_including_lower_priority_pids(self):
        for invalid in (None, [], {}, {"jobId": "job"}, {"repoRoot": "/repo"},
                        {"jobId": "", "repoRoot": "/repo"}, {"jobId": "job", "repoRoot": " "}):
            self.assert_corrupt(invalid)
        for key in self.legacy:
            if key.endswith("Pid") or key == "round":
                values = (True, False, 0, -1, "2", 2.0)
            elif key == "preSubmitTurnIds":
                values = ("turn", {}, [1], [None])
            elif isinstance(self.legacy[key], bool):
                values = (1, 0, "false")
            else:
                values = (1, True, [])
            for value in values:
                with self.subTest(key=key, value=value):
                    self.assert_corrupt(dict(self.legacy, **{key: value}))
        for key in ("stopPending", "remoteTurnSubmitUncertain"):
            self.assert_corrupt(dict(self.legacy, **{key: None}))


class TestRoundCommitRecord(unittest.TestCase):
    def setUp(self):
        self.raw = {
            "round": 2, "runId": "run", "state": "done", "committed": True,
            "schemaVersion": 2, "resultPath": "round-2-result.json", "resultSha256": "Ab01" * 16,
            "turnId": "turn", "usage": {"last": {"totalTokens": 123}}, "compactionCount": 1,
            "baseCommit": "abcdef0", "diffStatFromBase": "1 insertion", "endedAt": "now",
        }

    def test_round_trip_and_detached_usage(self):
        for version in (1, 2):
            raw = dict(self.raw, schemaVersion=version)
            record = common.RoundCommitRecord.from_dict(raw)
            self.assertEqual(record.to_dict(), raw)
            self.assertEqual(common.RoundCommitRecord.from_dict(record.to_dict()), record)
        record.to_dict()["usage"]["last"]["totalTokens"] = 0
        raw["usage"]["last"].clear()
        self.assertEqual(record.usage, {"last": {"totalTokens": 123}})
        with self.assertRaises(FrozenInstanceError):
            record.round = 3

    def test_noncommitted_terminal_states(self):
        for state in common.TERMINAL_STATES:
            for version in (None, 1, 2):
                raw = dict(round=1, runId="run", state=state, committed=False, schemaVersion=version)
                self.assertEqual(common.RoundCommitRecord.from_dict(raw),
                                 common.RoundCommitRecord(1, "run", state, False, version))

    def test_invalid_records(self):
        for bad in (None, [], {}, dict(self.raw, unknown=1)):
            with self.assertRaises(ValueError):
                common.RoundCommitRecord.from_dict(bad)
        for key in ("round", "runId", "state", "committed", "schemaVersion", "resultPath", "resultSha256"):
            raw = self.raw.copy()
            del raw[key]
            with self.subTest(missing=key), self.assertRaises(ValueError):
                common.RoundCommitRecord.from_dict(raw)
        for key, values in (
            ("round", (True, 0, -1, 1.0, None)),
            ("runId", (None, False, "", " ")),
            ("state", ("running", "", None, [])),
            ("committed", (0, 1, "true", None)),
            ("schemaVersion", (True, False, 0, 3, 2.0, "1")),
            ("resultPath", ("", "  ", [])),
            ("resultSha256", ("a" * 63, "0" * 65, "g" * 64, "0" * 64 + "\n", 1)),
            ("turnId", (1,)), ("usage", ([], False)), ("compactionCount", (True, -1, 1.0, None)),
            ("baseCommit", (1,)), ("diffStatFromBase", ([],)), ("endedAt", (False,)),
        ):
            for value in values:
                for committed in (True, False):
                    raw = dict(self.raw, committed=committed)
                    raw[key] = value
                    with self.subTest(key=key, value=value, committed=committed), self.assertRaises(ValueError):
                        common.RoundCommitRecord.from_dict(raw)

    def test_round_record_path(self):
        self.assertEqual(common.round_record_path("job", 11), Path("job/round-11-record.json"))
        for invalid in (True, False, 0, -1, 1.0, "2", None):
            with self.assertRaises(ValueError):
                common.round_record_path(Path("job"), invalid)


if __name__ == "__main__":
    unittest.main()
