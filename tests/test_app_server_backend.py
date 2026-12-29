#!/usr/bin/env python3
"""Unit and mock-protocol integration tests for app_server_backend.py."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import agy2codex as dc
import agy2codex_common as common
import agy2codex_receipts as receipts
import app_server_backend as asb


def _write_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_git_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "config", "user.email", "test@example.com"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "user.name", "Test User"],
        check=True,
    )
    (root / "README.md").write_text("hello worktree\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "initial"], check=True)
    return root


MOCK_CODEX_SCRIPT = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json
    import os
    import sys
    import threading
    import time

    # Verify subcommand invocation
    args = sys.argv[1:]
    if len(args) < 1 or args[0] != "app-server":
        sys.stderr.write(f"unexpected args: {args}\\n")
        sys.exit(2)

    scenario = os.environ.get("MOCK_SCENARIO", "happy_full")
    record_file = os.environ.get("MOCK_RECORD_FILE", "")
    write_lock = threading.Lock()
    state_lock = threading.Lock()

    initialized = False
    active_turn_id = None
    active_thread_id = None
    turn_counter = 0
    steers_received = []
    deferred_steers = []
    interrupt_event = threading.Event()
    steer_event = threading.Event()
    server_req_id = 9000
    pending_server_reqs = {}

    def record(entry):
        if not record_file:
            return
        with write_lock:
            with open(record_file, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\\n")
                fh.flush()

    def send(obj):
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\\n"
        with write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def send_server_request(method, params, timeout=5.0):
        global server_req_id
        with state_lock:
            server_req_id += 1
            rid = server_req_id
            ev = threading.Event()
            box = {"event": ev, "msg": None}
            pending_server_reqs[rid] = box
        send({"id": rid, "method": method, "params": params})
        if not ev.wait(timeout=timeout):
            raise RuntimeError(f"Timed out waiting for client response to {method}")
        return box["msg"]

    record({
        "kind": "startup",
        "args": args,
        "env_csrf": os.environ.get("ANTIGRAVITY_CSRF_TOKEN"),
        "env_agent": os.environ.get("ANTIGRAVITY_AGENT"),
        "env_keep": os.environ.get("KEEP_ME_ENV"),
    })

    def run_turn_worker(thread_id, turn_id, turn_params):
        global active_turn_id
        if scenario.startswith("delivery_"):
            return  # The steer handler controls exact notification/ACK ordering.
        time.sleep(0.02)
        send({
            "method": "turn/started",
            "params": {
                "threadId": thread_id,
                "turn": {"id": turn_id, "items": [], "status": "inProgress"},
            },
        })

        if scenario == "server_crash":
            send({
                "method": "item/started",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "startedAtMs": int(time.time() * 1000),
                    "item": {
                        "type": "commandExecution",
                        "id": "item-crash-1",
                        "command": "echo about-to-crash",
                        "status": "inProgress",
                    },
                },
            })
            time.sleep(0.03)
            os._exit(42)

        if scenario == "turn_failed":
            send({
                "method": "error",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "willRetry": False,
                    "error": {
                        "message": "Model quota exceeded",
                        "codexErrorInfo": "rateLimitExceeded",
                        "additionalDetails": "try again later",
                    },
                },
            })
            send({
                "method": "turn/completed",
                "params": {
                    "threadId": thread_id,
                    "turn": {
                        "id": turn_id,
                        "items": [],
                        "status": "failed",
                        "error": {
                            "message": "Model quota exceeded",
                            "codexErrorInfo": "rateLimitExceeded",
                        },
                    },
                },
            })
            with state_lock:
                active_turn_id = None
            return

        if scenario == "crash_after_complete":
            payload = json.dumps({
                "status": "done",
                "summary": "Claimed done then crashed",
                "files_changed": [],
                "verification": [],
                "question_for_parent": None,
                "options": [],
                "blocker_reason": None,
            })
            send({
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "completedAtMs": int(time.time() * 1000),
                    "item": {
                        "type": "agentMessage",
                        "id": "msg-crash-after-1",
                        "phase": "final_answer",
                        "text": payload,
                    },
                },
            })
            send({
                "method": "turn/completed",
                "params": {
                    "threadId": thread_id,
                    "turn": {"id": turn_id, "items": [], "status": "completed"},
                },
            })
            os._exit(42)

        if scenario == "delayed_exit_after_complete":
            payload = json.dumps({
                "status": "done",
                "summary": "Delayed clean exit",
                "files_changed": [],
                "verification": [],
                "question_for_parent": None,
                "options": [],
                "blocker_reason": None,
            })
            send({
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "completedAtMs": int(time.time() * 1000),
                    "item": {
                        "type": "agentMessage",
                        "id": "msg-delay-1",
                        "phase": "final_answer",
                        "text": payload,
                    },
                },
            })
            send({
                "method": "turn/completed",
                "params": {
                    "threadId": thread_id,
                    "turn": {"id": turn_id, "items": [], "status": "completed"},
                },
            })
            with state_lock:
                active_turn_id = None
            return

        if scenario == "empty_turn_completed":
            send({
                "method": "turn/completed",
                "params": {
                    "threadId": thread_id,
                    "turn": {},
                },
            })
            with state_lock:
                active_turn_id = None
            return

        if scenario == "foreign_turn_leak":
            # Foreign turn B emits final_answer, then our turn A completes with empty items
            send({
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": "turn_foreign_B",
                    "completedAtMs": int(time.time() * 1000),
                    "item": {
                        "type": "agentMessage",
                        "id": "msg-foreign-b",
                        "phase": "final_answer",
                        "text": '{"status":"done","summary":"LEAKED_FROM_B"}',
                    },
                },
            })
            send({
                "method": "turn/completed",
                "params": {
                    "threadId": thread_id,
                    "turn": {"id": "turn_foreign_B", "items": [], "status": "completed"},
                },
            })
            send({
                "method": "turn/completed",
                "params": {
                    "threadId": thread_id,
                    "turn": {"id": turn_id, "items": [], "status": "completed"},
                },
            })
            with state_lock:
                active_turn_id = None
            return

        if scenario == "interrupt_rpc_error" or scenario == "interrupt_hangs":
            send({
                "method": "item/started",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "startedAtMs": int(time.time() * 1000),
                    "item": {
                        "type": "commandExecution",
                        "id": "cmd-int-err",
                        "command": "sleep 60",
                        "status": "inProgress",
                    },
                },
            })
            # Wait briefly then end only on explicit exit
            time.sleep(4.0)
            send({
                "method": "turn/completed",
                "params": {
                    "threadId": thread_id,
                    "turn": {"id": turn_id, "items": [], "status": "interrupted"},
                },
            })
            with state_lock:
                active_turn_id = None
            return

        if scenario == "foreign_approvals":
            # Foreign thread v2 approvals MUST be declined
            f_cmd = send_server_request(
                "item/commandExecution/requestApproval",
                {
                    "itemId": "f-cmd-1",
                    "threadId": "thr_FOREIGN_999",
                    "turnId": turn_id,
                    "command": "rm -rf /",
                },
            )
            f_fc = send_server_request(
                "item/fileChange/requestApproval",
                {
                    "itemId": "f-fc-1",
                    "threadId": "thr_FOREIGN_999",
                    "turnId": turn_id,
                },
            )
            f_perm = send_server_request(
                "item/permissions/requestApproval",
                {
                    "itemId": "f-perm-1",
                    "threadId": "thr_FOREIGN_999",
                    "turnId": turn_id,
                    "permissions": {"network": {"enabled": True}},
                },
            )
            # Same thread, foreign turnId MUST be declined
            f_turn = send_server_request(
                "item/commandExecution/requestApproval",
                {
                    "itemId": "f-turn-1",
                    "threadId": thread_id,
                    "turnId": "turn_FOREIGN_999",
                    "command": "curl evil",
                },
            )
            # Missing turnId on v2 approval MUST be declined
            missing_turn = send_server_request(
                "item/commandExecution/requestApproval",
                {
                    "itemId": "m-turn-1",
                    "threadId": thread_id,
                    "command": "whoami",
                },
            )
            # Unattributed v1 approval and foreign conversationId MUST be denied
            f_v1_exec = send_server_request(
                "execCommandApproval",
                {"callId": "fv1", "conversationId": "thr_FOREIGN_999", "command": ["id"]},
            )
            u_v1_patch = send_server_request(
                "applyPatchApproval",
                {"callId": "uv1", "fileChanges": {}},
            )
            # Matching own thread + own turn MUST be accepted in yolo mode
            own_cmd = send_server_request(
                "item/commandExecution/requestApproval",
                {
                    "itemId": "own-cmd-1",
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "command": "pytest -q",
                },
            )
            own_v1 = send_server_request(
                "execCommandApproval",
                {"callId": "own-v1", "conversationId": thread_id, "command": ["ls"]},
            )
            record({
                "kind": "foreign_approval_replies",
                "f_cmd": f_cmd,
                "f_fc": f_fc,
                "f_perm": f_perm,
                "f_turn": f_turn,
                "missing_turn": missing_turn,
                "f_v1_exec": f_v1_exec,
                "u_v1_patch": u_v1_patch,
                "own_cmd": own_cmd,
                "own_v1": own_v1,
            })
            payload = json.dumps({
                "status": "done",
                "summary": "Foreign approvals isolated",
                "files_changed": [],
                "verification": [],
                "question_for_parent": None,
                "options": [],
                "blocker_reason": None,
            })
            send({
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "item": {
                        "type": "agentMessage",
                        "id": "msg-fa-1",
                        "phase": "final_answer",
                        "text": payload,
                    },
                },
            })
            send({
                "method": "turn/completed",
                "params": {
                    "threadId": thread_id,
                    "turn": {"id": turn_id, "items": [], "status": "completed"},
                },
            })
            with state_lock:
                active_turn_id = None
            return

        if scenario == "trailing_stdout_burst_on_eof":
            payload = json.dumps({
                "status": "done",
                "summary": "Completed before trailing stdout burst",
                "files_changed": [],
                "verification": [],
                "question_for_parent": None,
                "options": [],
                "blocker_reason": None,
            })
            send({
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "item": {
                        "type": "agentMessage",
                        "id": "msg-burst-1",
                        "phase": "final_answer",
                        "text": payload,
                    },
                },
            })
            send({
                "method": "turn/completed",
                "params": {
                    "threadId": thread_id,
                    "turn": {"id": turn_id, "items": [], "status": "completed"},
                },
            })
            with state_lock:
                active_turn_id = None
            return

        if scenario == "approvals_and_user_input":
            r1 = send_server_request(
                "item/commandExecution/requestApproval",
                {
                    "itemId": "cmd-1",
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "startedAtMs": int(time.time() * 1000),
                    "command": "pytest -q",
                    "kind": "command",
                },
            )
            r2 = send_server_request(
                "item/fileChange/requestApproval",
                {
                    "itemId": "fc-1",
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "startedAtMs": int(time.time() * 1000),
                },
            )
            r3 = send_server_request(
                "execCommandApproval",
                {
                    "callId": "c-1",
                    "command": ["ls", "-la"],
                    "conversationId": thread_id,
                    "cwd": "/tmp",
                    "parsedCmd": [],
                },
            )
            r4 = send_server_request(
                "applyPatchApproval",
                {
                    "callId": "p-1",
                    "conversationId": thread_id,
                    "fileChanges": {},
                },
            )
            r5 = send_server_request(
                "item/tool/requestUserInput",
                {
                    "isBlocking": True,
                    "itemId": "ask-1",
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "questions": [
                        {"id": "q1", "header": "Choice", "question": "Pick A or B?"}
                    ],
                },
            )
            r6 = send_server_request(
                "mcpServer/elicitation/request",
                {"serverName": "demo", "message": "Provide token"},
            )
            r7 = send_server_request(
                "custom/unknownServerMethod",
                {"foo": "bar"},
            )
            r8 = send_server_request(
                "item/permissions/requestApproval",
                {
                    "itemId": "perm-1",
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "permissions": {
                        "network": {"enabled": True},
                        "fileSystem": {"write": ["/etc/hosts"]},
                    },
                },
            )
            record({
                "kind": "server_request_replies",
                "r1": r1,
                "r2": r2,
                "r3": r3,
                "r4": r4,
                "r5": r5,
                "r6": r6,
                "r7": r7,
                "r8": r8,
            })
            payload = json.dumps({
                "status": "need_parent_input",
                "summary": "Handled approvals and fell back cleanly",
                "files_changed": [],
                "verification": [],
                "question_for_parent": "Pick A or B?",
                "options": ["A", "B"],
                "blocker_reason": None,
            })
            send({
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "completedAtMs": int(time.time() * 1000),
                    "item": {
                        "type": "agentMessage",
                        "id": "msg-appr-1",
                        "phase": "final_answer",
                        "text": payload,
                    },
                },
            })
            send({
                "method": "turn/completed",
                "params": {
                    "threadId": thread_id,
                    "turn": {"id": turn_id, "items": [], "status": "completed"},
                },
            })
            with state_lock:
                active_turn_id = None
            return

        if scenario == "steer_and_wait":
            send({
                "method": "item/started",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "startedAtMs": int(time.time() * 1000),
                    "item": {
                        "type": "commandExecution",
                        "id": "cmd-steer-1",
                        "command": "python3 -m unittest",
                        "status": "inProgress",
                    },
                },
            })
            steer_event.wait(timeout=5.0)
            time.sleep(0.05)
            payload = json.dumps({
                "status": "done",
                "summary": f"Steered with {len(steers_received)} message(s)",
                "files_changed": ["src/app.py"],
                "verification": [],
                "question_for_parent": None,
                "options": [],
                "blocker_reason": None,
            })
            send({
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "completedAtMs": int(time.time() * 1000),
                    "item": {
                        "type": "agentMessage",
                        "id": "msg-steer-1",
                        "text": payload,
                    },
                },
            })
            send({
                "method": "turn/completed",
                "params": {
                    "threadId": thread_id,
                    "turn": {"id": turn_id, "items": [], "status": "completed"},
                },
            })
            with state_lock:
                active_turn_id = None
            return

        if scenario in ("interrupt_me", "external_stop"):
            send({
                "method": "item/started",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "startedAtMs": int(time.time() * 1000),
                    "item": {
                        "type": "commandExecution",
                        "id": "cmd-long-1",
                        "command": "sleep 60",
                        "status": "inProgress",
                    },
                },
            })
            interrupted = interrupt_event.wait(timeout=5.0)
            send({
                "method": "turn/completed",
                "params": {
                    "threadId": thread_id,
                    "turn": {
                        "id": turn_id,
                        "items": [],
                        "status": "interrupted" if interrupted else "completed",
                    },
                },
            })
            with state_lock:
                active_turn_id = None
            return

        if scenario == "compaction":
            for method in ("item/started", "item/completed", "item/completed"):
                send({"method": method, "params": {
                    "threadId": thread_id, "turnId": turn_id,
                    "item": {"type": "contextCompaction", "id": "c1"},
                }})

        # Default: happy_full / resume
        send({
            "method": "turn/plan/updated",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "explanation": "Inspect and edit code",
                "plan": [
                    {"step": "Read source", "status": "completed"},
                    {"step": "Edit module", "status": "inProgress"},
                ],
            },
        })
        send({
            "method": "item/started",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "startedAtMs": int(time.time() * 1000),
                "item": {
                    "type": "commandExecution",
                    "id": "cmd-1",
                    "command": "/bin/zsh -lc 'pytest -q'",
                    "status": "inProgress",
                },
            },
        })
        send({
            "method": "item/commandExecution/outputDelta",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "itemId": "cmd-1",
                "delta": "3 passed in 0.1s\\n",
            },
        })
        send({
            "method": "item/completed",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "completedAtMs": int(time.time() * 1000),
                "item": {
                    "type": "commandExecution",
                    "id": "cmd-1",
                    "command": "/bin/zsh -lc 'pytest -q'",
                    "status": "completed",
                    "exitCode": 0,
                },
            },
        })
        send({
            "method": "turn/diff/updated",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "diff": "--- a/foo.py\\n+++ b/foo.py\\n@@ -1 +1 @@\\n-old\\n+new\\n",
            },
        })
        send({
            "method": "item/completed",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "completedAtMs": int(time.time() * 1000),
                "item": {
                    "type": "fileChange",
                    "id": "fc-1",
                    "status": "completed",
                    "changes": [{"path": "src/foo.py", "kind": "update", "diff": "+new"}],
                },
            },
        })
        send({
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "tokenUsage": {
                    "modelContextWindow": 200000,
                    "last": {
                        "inputTokens": 1200,
                        "cachedInputTokens": 400,
                        "outputTokens": 300,
                        "reasoningOutputTokens": 100,
                        "totalTokens": 1500,
                    },
                    "total": {
                        "inputTokens": 2400,
                        "cachedInputTokens": 800,
                        "outputTokens": 600,
                        "reasoningOutputTokens": 200,
                        "totalTokens": 3000,
                    },
                },
            },
        })

        final_payload = json.dumps({
            "status": "done",
            "summary": f"Completed scenario {scenario}",
            "files_changed": ["src/foo.py"],
            "verification": [
                {"command": "pytest -q", "passed": True, "output_excerpt": "3 passed"}
            ],
            "question_for_parent": None,
            "options": [],
            "blocker_reason": None,
        })
        half = len(final_payload) // 2
        send({
            "method": "item/agentMessage/delta",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "itemId": "msg-final-1",
                "delta": final_payload[:half],
            },
        })
        send({
            "method": "item/agentMessage/delta",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "itemId": "msg-final-1",
                "delta": final_payload[half:],
            },
        })
        send({
            "method": "item/completed",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "completedAtMs": int(time.time() * 1000),
                "item": {
                    "type": "agentMessage",
                    "id": "msg-final-1",
                    "phase": "final_answer",
                    "text": final_payload,
                },
            },
        })
        send({
            "method": "turn/completed",
            "params": {
                "threadId": thread_id,
                "turn": {
                    "id": turn_id,
                    "items": [],
                    "status": "completed",
                    "durationMs": 42,
                },
            },
        })
        with state_lock:
            active_turn_id = None

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)

        # Response to one of our ServerRequests
        if "id" in msg and "method" not in msg:
            rid = msg["id"]
            with state_lock:
                box = pending_server_reqs.pop(rid, None)
            if box is not None:
                box["msg"] = msg
                box["event"].set()
            continue

        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}
        record({"kind": "rpc", "method": method, "id": req_id, "params": params})

        if method == "initialize":
            initialized = True
            send({
                "id": req_id,
                "result": {
                    "codexHome": "/tmp/mock-codex-home",
                    "platformFamily": "unix",
                    "platformOs": "macos",
                    "userAgent": "codex-mock/0.177.4",
                },
            })
            continue

        if method == "initialized":
            if scenario == "stop_reading_after_init":
                time.sleep(30.0)
            continue

        if not initialized:
            send({
                "id": req_id,
                "error": {"code": -32002, "message": "Not initialized"},
            })
            continue

        if method == "model/list":
            cursor = params.get("cursor")
            if cursor is None:
                send({
                    "id": req_id,
                    "result": {
                        "data": [{"id": "gpt-6.3-astra", "model": "gpt-6.3-astra"}],
                        "nextCursor": "page-2",
                    },
                })
            else:
                send({
                    "id": req_id,
                    "result": {
                        "data": [{"id": "gpt-6.2-sol", "model": "gpt-6.2-sol"}],
                        "nextCursor": None,
                    },
                })
            continue

        if method == "thread/start":
            tid = "thr_mock_001"
            with state_lock:
                active_thread_id = tid
            send({
                "method": "thread/started",
                "params": {"thread": {"id": tid, "cwd": params.get("cwd", "/tmp")}},
            })
            send({
                "id": req_id,
                "result": {
                    "thread": {"id": tid, "cwd": params.get("cwd", "/tmp")},
                    "model": params.get("model") or "gpt-6.3-astra",
                    "approvalPolicy": params.get("approvalPolicy") or "never",
                    "sandbox": params.get("sandbox") or "danger-full-access",
                },
            })
            continue

        if method == "thread/inject_items":
            if scenario == "inject_disconnect":
                os._exit(0)
            if scenario == "inject_timeout":
                continue
            if scenario == "inject_ok":
                send({"id": req_id, "result": {}})
            elif scenario == "inject_variant":
                send({"id": req_id, "error": {
                    "code": -32600, "message": "unknown variant thread/inject_items",
                }})
            elif scenario == "inject_invalid":
                send({"id": req_id, "error": {"code": -32600, "message": "invalid params"}})
            else:
                send({"id": req_id, "error": {"code": -32601, "message": "Method not found"}})
            continue

        if method in ("thread/read", "thread/fork") and scenario.startswith("fork_"):
            tid = params["threadId"]
            history = [{"id": "a", "status": "completed"}, {"id": "b", "status": "completed"}]
            thread = {"id": tid, "turns": history}
            if method == "thread/fork":
                if scenario != "fork_same":
                    thread["id"] = "child"
                if scenario in ("fork_read", "fork_empty"):
                    thread["turns"] = []
                if scenario == "fork_missing":
                    del thread["turns"]
            elif tid == "source":
                if scenario == "fork_wrong":
                    thread["id"] = "unrelated"
                if scenario == "fork_malformed":
                    history.append({"status": "completed"})
                if scenario == "fork_active_only":
                    history.clear()
                history.append({"id": "active", "status": "inProgress"})
            elif scenario == "fork_missing":
                del thread["turns"]
            elif scenario == "fork_empty":
                thread["turns"] = []
            if scenario == "fork_partial" and thread["id"] == "child":
                thread["turns"] = history[1:]
            send({"id": req_id, "result": {"thread": thread}})
            continue

        if method == "thread/resume":
            if scenario == "resume_empty_resp":
                send({"id": req_id, "result": {}})
                continue
            if scenario == "resume_mismatch_resp":
                send({"id": req_id, "result": {"thread": {"id": "thr_wrong_999"}}})
                continue
            tid = params.get("threadId")
            with state_lock:
                active_thread_id = tid
            send({
                "id": req_id,
                "result": {
                    "thread": {"id": tid, "cwd": params.get("cwd", "/tmp")},
                    "model": params.get("model") or "gpt-6.3-astra",
                },
            })
            continue

        if method == "turn/start":
            if scenario == "stop_reading_after_init":
                time.sleep(30.0)
                continue
            with state_lock:
                turn_counter += 1
                tid = params["threadId"]
                turn_id = f"turn_mock_{turn_counter:03d}"
                active_turn_id = turn_id
            send({
                "id": req_id,
                "result": {
                    "turn": {"id": turn_id, "items": [], "status": "inProgress"}
                },
            })
            t = threading.Thread(
                target=run_turn_worker,
                args=(tid, turn_id, params),
                daemon=True,
            )
            t.start()
            continue

        if method == "turn/steer":
            if scenario == "steer_empty_resp":
                send({"id": req_id, "result": {}})
                continue
            if scenario == "steer_mismatch_resp":
                send({"id": req_id, "result": {"turnId": "turn_wrong_999"}})
                continue
            expected = params.get("expectedTurnId")
            with state_lock:
                cur = active_turn_id
            if cur is None or expected != cur:
                send({
                    "id": req_id,
                    "error": {
                        "code": -32602,
                        "message": f"Stale expectedTurnId: got {expected}, active={cur}",
                    },
                })
                continue
            steers_received.append(params.get("input"))
            if scenario == "delivery_busy":
                deferred_steers.append(req_id)
                if len(deferred_steers) == 2:
                    send({"method": "thread/tokenUsage/updated", "params": {
                        "threadId": active_thread_id, "turnId": cur, "tokenUsage": {"total": {}},
                    }})
                continue
            if scenario.startswith("delivery_"):
                item = {"type": "userMessage", "id": "user1"}
                if scenario not in ("delivery_legacy", "delivery_timeout", "delivery_rejected"):
                    item["clientId"] = params["clientUserMessageId"]
                if scenario == "delivery_disconnect":
                    os._exit(0)
                ack = {"id": req_id, "result": {"turnId": cur}}
                if scenario == "delivery_rejected":
                    send({"id": req_id, "error": {"code": -32602, "message": "rejected"}})
                if scenario in ("delivery_ordered", "delivery_legacy"):
                    send(ack)
                if scenario != "delivery_turn_first":
                    for method in ("item/started", "item/completed"):
                        send({"method": method, "params": {
                            "threadId": active_thread_id, "turnId": cur, "item": item,
                        }})
                send({"method": "turn/completed", "params": {
                    "threadId": active_thread_id,
                    "turn": {"id": cur, "status": "completed",
                             "items": [item] if scenario == "delivery_turn_first" else []},
                }})
                if scenario in ("delivery_item_first", "delivery_turn_first"):
                    send(ack)
                continue
            send({"id": req_id, "result": {"turnId": cur}})
            steer_event.set()
            continue

        if method == "turn/interrupt":
            if scenario == "delivery_busy":
                send({"id": req_id, "result": {}})
                send({"method": "turn/completed", "params": {
                    "threadId": active_thread_id,
                    "turn": {"id": active_turn_id, "status": "interrupted", "items": []},
                }})
                for pending_id in deferred_steers:
                    send({"id": pending_id, "result": {"turnId": active_turn_id}})
                continue
            if scenario == "interrupt_rpc_error":
                send({
                    "id": req_id,
                    "error": {"code": -32000, "message": "Remote daemon failed to interrupt"},
                })
                continue
            if scenario == "interrupt_hangs":
                send({"id": req_id, "result": {}})
                continue
            interrupt_event.set()
            send({"id": req_id, "result": {}})
            continue

        if method == "echo/large":
            send({"id": req_id, "result": {"length": len(params.get("blob", ""))}})
            continue

        send({
            "id": req_id,
            "error": {"code": -32601, "message": f"Unknown method: {method}"},
        })

    if scenario == "crash_after_complete":
        os._exit(42)
    if scenario == "delayed_exit_after_complete":
        time.sleep(0.55)
    if scenario == "trailing_stdout_burst_on_eof":
        # After stdin EOF, emit >160KB (> OS pipe buffer) of trailing notifications before exiting 0
        chunk = "Z" * 1024
        for idx in range(180):
            send({
                "method": "item/agentMessage/delta",
                "params": {
                    "threadId": active_thread_id or "thr_mock_001",
                    "turnId": "turn_mock_001",
                    "itemId": "trailing",
                    "delta": f"{idx}:{chunk}",
                },
            })
    """
)


class _MockUnixAppServer:
    """In-process AF_UNIX JSON-RPC 2.0 server mimicking `codex app-server --listen unix://`."""

    def __init__(self, sock_path: Path) -> None:
        self.sock_path = sock_path
        self.records: List[Dict[str, Any]] = []
        self.threads: Dict[str, Dict[str, Any]] = {}
        self.resume_threads: Dict[str, Dict[str, Any]] = {}
        self.drop_on_turn_start: bool = False
        self.reject_turn_start_rpc_error: bool = False
        self.malformed_turn_completed: bool = False
        self.turn_completed_missing_items: bool = False
        self.malformed_on_interrupt: bool = False
        self.wait_for_interrupt: bool = False
        self.ignore_interrupt: bool = False
        self.on_turn_start_hook: Optional[Any] = None
        self.send_probe_approval: bool = False
        self.server_request_replies: List[Dict[str, Any]] = []
        self._stop = threading.Event()
        self._srv: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self.sock_path.exists():
            self.sock_path.unlink()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.sock_path))
        srv.listen(4)
        srv.settimeout(0.2)
        self._srv = srv
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._srv is not None:
            try:
                self._srv.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        try:
            if self.sock_path.exists():
                self.sock_path.unlink()
        except OSError:
            pass

    def _loop(self) -> None:
        assert self._srv is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._handle_client, args=(conn,), daemon=True)
            t.start()

    def _handle_client(self, conn: socket.socket) -> None:
        buf = bytearray()
        write_lock = threading.Lock()
        pending_lock = threading.Lock()
        pending_reqs: Dict[int, Dict[str, Any]] = {}
        next_srv_id = [5000]

        def send(obj: Dict[str, Any]) -> None:
            data = (
                json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            with write_lock:
                conn.sendall(data)

        def send_srv_req_sync(method: str, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            with pending_lock:
                rid = next_srv_id[0]
                next_srv_id[0] += 1
                ev = threading.Event()
                box: Dict[str, Any] = {"event": ev, "msg": None}
                pending_reqs[rid] = box
            send({"id": rid, "method": method, "params": params})
            # Read lines inline until we get the response for rid (single-threaded reader loop)
            deadline = time.monotonic() + 3.0
            conn.settimeout(0.5)
            try:
                while time.monotonic() < deadline and not ev.is_set():
                    try:
                        more = conn.recv(65536)
                    except socket.timeout:
                        continue
                    if not more:
                        break
                    buf.extend(more)
                    while b"\n" in buf:
                        idx = buf.index(b"\n")
                        raw_l = bytes(buf[:idx]).decode("utf-8", errors="replace").strip()
                        del buf[: idx + 1]
                        if not raw_l:
                            continue
                        parsed = json.loads(raw_l)
                        if "id" in parsed and "method" not in parsed:
                            with pending_lock:
                                target = pending_reqs.pop(parsed["id"], None)
                            if target is not None:
                                target["msg"] = parsed
                                target["event"].set()
            finally:
                conn.settimeout(None)
            return box["msg"]

        try:
            while not self._stop.is_set():
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                while b"\n" in buf:
                    idx = buf.index(b"\n")
                    raw = bytes(buf[:idx]).decode("utf-8", errors="replace").strip()
                    del buf[: idx + 1]
                    if not raw:
                        continue
                    msg = json.loads(raw)
                    if "id" in msg and "method" not in msg:
                        with pending_lock:
                            target = pending_reqs.pop(msg["id"], None)
                        if target is not None:
                            target["msg"] = msg
                            target["event"].set()
                        continue
                    method = msg.get("method")
                    req_id = msg.get("id")
                    params = msg.get("params") or {}
                    self.records.append({"method": method, "params": params})

                    if method == "initialize":
                        send(
                            {
                                "id": req_id,
                                "result": {
                                    "codexHome": "/tmp/unix-codex",
                                    "platformFamily": "unix",
                                    "platformOs": "macos",
                                    "userAgent": "codex-unix-mock/0.177.4",
                                },
                            }
                        )
                    elif method == "initialized":
                        continue
                    elif method == "model/list":
                        send(
                            {
                                "id": req_id,
                                "result": {
                                    "data": [{"id": "gpt-6.3-astra", "model": "gpt-6.3-astra"}],
                                    "nextCursor": None,
                                },
                            }
                        )
                    elif method == "thread/read":
                        tid = params.get("threadId")
                        if self.send_probe_approval:
                            r_cmd = send_srv_req_sync(
                                "item/commandExecution/requestApproval",
                                {
                                    "itemId": "probe-cmd-1",
                                    "threadId": tid,
                                    "turnId": "turn_1",
                                    "command": "rm -rf /tmp/should-never-run",
                                },
                            )
                            r_perm = send_srv_req_sync(
                                "item/permissions/requestApproval",
                                {
                                    "itemId": "probe-perm-1",
                                    "threadId": tid,
                                    "turnId": "turn_1",
                                    "permissions": {"network": {"enabled": True}},
                                },
                            )
                            self.server_request_replies.append(
                                {"cmd": r_cmd, "perm": r_perm}
                            )
                        if tid in self.threads:
                            send({"id": req_id, "result": {"thread": self.threads[tid]}})
                        else:
                            send(
                                {
                                    "id": req_id,
                                    "error": {
                                        "code": -32004,
                                        "message": f"Thread not found: {tid}",
                                    },
                                }
                            )
                    elif method == "thread/start":
                        send(
                            {
                                "id": req_id,
                                "result": {
                                    "thread": {"id": "thr_unix_999", "cwd": params.get("cwd", "/tmp")}
                                },
                            }
                        )
                    elif method == "thread/resume":
                        tid = params.get("threadId")
                        resumed_thread = self.resume_threads.get(
                            tid,
                            {"id": tid, "cwd": params.get("cwd", "/tmp")},
                        )
                        send({"id": req_id, "result": {"thread": resumed_thread}})
                    elif method == "turn/start":
                        tid = params["threadId"]
                        if self.reject_turn_start_rpc_error:
                            send(
                                {
                                    "id": req_id,
                                    "error": {
                                        "code": -32000,
                                        "message": "turn/start rejected by daemon",
                                    },
                                }
                            )
                            continue
                        if self.drop_on_turn_start:
                            # Accept turn/start remotely, mark active, drop socket BEFORE replying
                            self.threads[tid] = {
                                "id": tid,
                                "status": {"type": "active", "activeFlags": []},
                                "turns": [
                                    {"id": "turn_unix_dropped_001", "items": [], "status": "inProgress"}
                                ],
                            }
                            return
                        turn_id = "turn_unix_001"
                        if self.on_turn_start_hook is not None:
                            self.on_turn_start_hook()
                        send(
                            {
                                "id": req_id,
                                "result": {
                                    "turn": {"id": turn_id, "items": [], "status": "inProgress"}
                                },
                            }
                        )
                        if self.malformed_turn_completed:
                            send({"method": "turn/completed", "params": {}})
                            continue
                        if self.turn_completed_missing_items:
                            send(
                                {
                                    "method": "turn/completed",
                                    "params": {
                                        "threadId": tid,
                                        "turn": {"id": turn_id, "status": "completed"},
                                    },
                                }
                            )
                            continue
                        if self.malformed_on_interrupt or self.wait_for_interrupt:
                            send(
                                {
                                    "method": "item/started",
                                    "params": {
                                        "threadId": tid,
                                        "turnId": turn_id,
                                        "item": {
                                            "type": "commandExecution",
                                            "id": "cmd-wait-int",
                                            "command": "sleep 60",
                                            "status": "inProgress",
                                        },
                                    },
                                }
                            )
                            continue
                        payload = json.dumps(
                            {
                                "status": "done",
                                "summary": "Completed via unix daemon",
                                "files_changed": [],
                                "verification": [],
                                "question_for_parent": None,
                                "options": [],
                                "blocker_reason": None,
                            }
                        )
                        send(
                            {
                                "method": "item/completed",
                                "params": {
                                    "threadId": tid,
                                    "turnId": turn_id,
                                    "completedAtMs": int(time.time() * 1000),
                                    "item": {
                                        "type": "agentMessage",
                                        "id": "msg-unix-1",
                                        "text": payload,
                                    },
                                },
                            }
                        )
                        send(
                            {
                                "method": "turn/completed",
                                "params": {
                                    "threadId": tid,
                                    "turn": {"id": turn_id, "items": [], "status": "completed"},
                                },
                            }
                        )
                    elif method == "turn/interrupt":
                        send({"id": req_id, "result": {}})
                        if self.malformed_on_interrupt:
                            send({"method": "turn/completed", "params": {}})
                        elif self.wait_for_interrupt and not self.ignore_interrupt:
                            send(
                                {
                                    "method": "turn/completed",
                                    "params": {
                                        "threadId": params.get("threadId", "thr_unix_999"),
                                        "turn": {
                                            "id": params.get("turnId", "turn_unix_001"),
                                            "items": [],
                                            "status": "interrupted",
                                        },
                                    },
                                }
                            )
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


class TestReceipts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = receipts.ReceiptStore(self.root)

    def test_intent_hash_paths_contents_and_runtime_exclusions(self):
        digest = receipts.compute_request_payload_hash
        repo = self.root / "repo"
        repo.mkdir()
        link = self.root / "link"
        link.symlink_to(repo)
        spec = repo / "spec"
        spec.write_bytes("任务\n".encode())
        image = repo / "shot"
        image.write_bytes(b"A")
        params = dict(repo=repo, spec_text="任务\n", images=[image, spec], model=" ASTRA ",
                      effort=" HIGH ", service_tier=" fast ", disabled_plugin_ids=[" a "])
        expected = digest(" START ", params)
        dynamic = "baseCommit base_commit head headCommit head_commit round round_num runId run_id requestId request_id timestamp createdAt updatedAt dryRun dry_run timeout"
        self.assertEqual(expected, digest("start", {
            "repo": link, "specFile": spec, "images": [image, spec], "model": "astra",
            "effort": "high", "serviceTier": "priority", "disabledPluginIds": ["a"],
            **{key: "different" for key in dynamic.split()},
        }))
        self.assertEqual(expected, digest("start", dict(params, spec_file="missing")))
        for changed in (dict(spec_text="任务"), dict(images=[spec, image]), dict(mode="readonly"),
                        dict(jobId="job"), dict(model="other"), dict(fromRound=2)):
            self.assertNotEqual(expected, digest("start", {**params, **changed}))
        image.write_bytes(b"B")
        self.assertNotEqual(expected, digest("start", params))
        with self.assertRaises(FileNotFoundError):
            digest("start", {"images": [repo / "missing"]})
        self.assertEqual(digest("steer", {"message_file": spec}),
                         digest("steer", {"message": "任务\n"}))
        for aliases in (("default", "standard", "off", "none"), ("inherit", "config")):
            self.assertEqual(len({digest("start", {"service_tier": x}) for x in aliases}), 1)
        self.assertEqual(len({digest("start", {"disabledPluginIds": x})
                              for x in (None, [], ["a"])}), 3)

    def test_lifecycle_and_conflicts(self):
        store = self.store
        self.assertEqual(store.receipt_path("req"), self.root / "receipts" /
                         (hashlib.sha256(b"req").hexdigest()[:24] + ".json"))
        self.assertEqual(store.get_receipt("req")[0], "missing")
        self.assertEqual(store.begin_or_replay("req", " Start ", "hash").kind, "execute_new")
        self.assertTrue(store.abort_pre_spawn("req"))
        self.assertFalse(store.abort_pre_spawn("req"))
        store.begin_or_replay("req", "start", "hash")
        self.assertEqual(store.begin_or_replay("req", "start", "hash").phase, "pre_spawn")
        store.mark_dispatched("req", job_id="job", round_num=3, run_id="run")
        pending = store.begin_or_replay("req", "start", "hash")
        self.assertEqual((pending.kind, pending.phase, pending.job_id),
                         ("in_progress_or_unknown", "dispatched_uncertain", "job"))
        self.assertFalse(store.abort_pre_spawn("req"))
        with self.assertRaises(ValueError):
            store.complete_receipt("req", exit_code=True, response={})
        saved = store.complete_receipt("req", exit_code=1, response={"ok": False}, turn_id="turn")
        self.assertEqual(saved, store.complete_receipt("req", exit_code=1, response={"ok": False}))
        with self.assertRaises(receipts.ReceiptError):
            store.complete_receipt("req", exit_code=0, response={"ok": True})
        replay = store.begin_or_replay("req", "start", "hash")
        self.assertEqual((replay.kind, replay.exit_code, replay.response),
                         ("replay_completed", 1, {"ok": False}))
        self.assertEqual((replay.job_id, replay.round_num, replay.run_id, replay.turn_id),
                         ("job", 3, "run", "turn"))
        self.assertFalse(store.abort_pre_spawn("req"))
        with self.assertRaises(receipts.ReceiptError):
            store.mark_dispatched("req", job_id="other")
        for cmd, payload in (("resume", "hash"), ("start", "other")):
            self.assertEqual(store.begin_or_replay("req", cmd, payload).kind, "payload_mismatch")

    def test_request_id_validation_and_concurrent_claim(self):
        for bad in (None, 1, "", " ", " a", "a\x00", "a\nb", "a\x7f", "a" * 257):
            with self.assertRaises(ValueError):
                self.store.receipt_path(bad)
        barrier = threading.Barrier(8)
        def claim(_):
            barrier.wait(timeout=5)
            return receipts.ReceiptStore(self.root).begin_or_replay("req", "fork", "hash").kind
        with ThreadPoolExecutor(8) as pool:
            outcomes = list(pool.map(claim, range(8)))
        self.assertEqual(outcomes.count("execute_new"), 1)
        self.assertEqual(outcomes.count("in_progress_or_unknown"), 7)
        self.assertTrue((self.root / "receipts" / ".receipts.flock").is_file())

    def test_broken_receipts_are_never_overwritten_or_unlinked(self):
        store = self.store
        data = store.begin_or_replay("x", "steer", "hash").receipt
        path = store.receipt_path("x")
        for raw in ("{", "{}", "[]", '{"schemaVersion":1}', json.dumps(dict(data, requestId="y")),
                    json.dumps(dict(data, schemaVersion=True)), json.dumps(dict(data, phase="completed")),
                    json.dumps(dict(data, state="completed", phase="completed", completedAt=common.now_iso(),
                                    response={}, exitCode=False))):
            path.write_text(raw)
            self.assertEqual(store.get_receipt("x")[0], "corrupt")
            self.assertEqual(store.begin_or_replay("x", "steer", "hash").kind, "corrupt_receipt")
            with self.assertRaises(receipts.ReceiptError):
                store.mark_dispatched("x", job_id="j")
            with self.assertRaises(receipts.ReceiptError):
                store.complete_receipt("x", exit_code=1, response={})
            self.assertFalse(store.abort_pre_spawn("x"))
            self.assertEqual(path.read_text(), raw)
        path.unlink()
        path.mkdir()
        self.assertEqual(store.get_receipt("x")[0], "io_error")
        self.assertEqual(store.begin_or_replay("x", "steer", "hash").kind, "corrupt_receipt")
        self.assertTrue(path.is_dir())

    def test_gate_b4_completed_identity_must_match(self):
        self.store.begin_or_replay("id", "start", "hash")
        self.store.mark_dispatched("id", job_id="gate")
        saved = self.store.complete_receipt("id", exit_code=0, response={"jobId": "gate"})
        for wrong in (None, "other"):
            common.atomic_write_json(self.store.receipt_path("id"), dict(saved, jobId=wrong))
            self.assertEqual(self.store.begin_or_replay("id", "start", "hash").kind, "corrupt_receipt")

    def test_gate_b4_lock_held_recheck_creator_and_manifest(self):
        for rid in ("creator", "active"):
            self.store.begin_or_replay(rid, "start", "hash")
            self.store.mark_dispatched(rid, job_id=rid)
            saved = self.store.complete_receipt(rid, exit_code=0, response={"jobId": rid})
        common.atomic_write_json(self.store.receipt_path("active"), dict(saved, creatorPid=99999999))
        common.atomic_write_json(self.root / "active.json", dict(jobId="active", state="running"))
        report = self.store.prune_expired_receipts(0, [])
        self.assertCountEqual(report["preserved"], ["creator", "active"])

    def test_prune_protects_active_and_corrupt_at_zero(self):
        store = self.store
        for rid in ("active", "expired", "bad"):
            store.begin_or_replay(rid, "resume", "hash")
        store.mark_dispatched("active", job_id="keep")
        expired = store.complete_receipt("expired", exit_code=0, response={})
        common.atomic_write_json(store.receipt_path("expired"), dict(expired, creatorPid=99999999))
        store.receipt_path("bad").write_text("{}")
        (store.directory / ".temp.json").write_text("{}")
        now = common.now_utc() + timedelta(seconds=10)
        self.assertFalse(store.prune_expired_receipts(60, [], now=now)["removed"])
        for dry in (True, False):
            report = store.prune_expired_receipts(0, ["keep"], dry_run=dry, now=now)
            self.assertEqual(report["dryRun"], dry)
            self.assertEqual(report["removed"], ["expired"])
            self.assertEqual(report["preserved"], ["active"])
            self.assertEqual(len(report["corrupt"]), 1)
            self.assertEqual(report["errors"], [])
            self.assertEqual(store.receipt_path("expired").exists(), dry)
            self.assertTrue(store.receipt_path("active").exists())
            self.assertTrue(store.receipt_path("bad").exists())


class TestV2Helpers(unittest.TestCase):
    def test_unix_validation_before_connect_or_spawn(self):
        self.assertEqual(asb.validate_unix_app_server_url(" unix:///tmp/a.sock "), "unix:///tmp/a.sock")
        for url in (None, "", " ", "stdio://", "unix://relative.sock", "unix://./a.sock",
                    "unix://foo/bar.sock", "unix://", "unix:///", "unix:///tmp/dir/", "unix:///a\0b"):
            with self.assertRaises(ValueError):
                asb.validate_unix_app_server_url(url)
        url = "unix://relative.sock"
        with mock.patch.object(socket, "socket") as connect:
            with self.assertRaises(ValueError):
                asb.AppServerClient(listen_url=url)
            probe = asb.probe_unix_turn_status(url, "t")
            self.assertFalse(probe["ok"])
            self.assertIn("absolute", probe["error"])
            with self.assertRaises(ValueError):
                asb.run_app_server_round(asb.AppServerRoundConfig(
                    None, "test", Path("."), 1, ".", "go", listen_url=url,
                ))
            connect.assert_not_called()

    def test_rpc_wire_types_and_unsupported_detection(self):
        items = asb.build_inject_items_payload([{"role": "user", "text": " Q "},
                                                 {"role": "assistant", "text": "A"}])
        self.assertEqual(items, [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": " Q "}]},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "A"}]},
        ])
        for bad in ([], [None], [{"role": "system", "text": "x"}], [{"role": "user", "text": " "}]):
            with self.assertRaises(ValueError):
                asb.build_inject_items_payload(bad)
        client = object.__new__(asb.AppServerClient)
        client.request = mock.Mock(return_value={"turnId": "t"})
        client.turn_steer("src", "t", [], client_user_message_id=" id ", _write_timeout=1.25)
        client.request.assert_called_once_with("turn/steer", {
            "threadId": "src", "expectedTurnId": "t", "input": [], "clientUserMessageId": "id",
        }, timeout=30.0, _write_timeout=1.25)
        for tid, payload in ((" ", items), ("src", []), ("src", ["bad"])):
            with self.assertRaises(ValueError):
                client.thread_inject_items(tid, payload)
        for tid in (None, " ", " src "):
            client.request.return_value = {"thread": {"id": tid}}
            with self.assertRaises(asb.AppServerError):
                client.thread_fork("src", exclude_turns=False)
        self.assertFalse(client.request.call_args.args[1]["excludeTurns"])
        for msg in ("unknown method", "method not found", "Unrecognized method",
                    "unsupported method", "unknown method thread/inject_items"):
            self.assertTrue(asb.is_confirmed_unknown_method_error(asb.AppServerRpcError(-32600, msg)))
        for exc in (asb.AppServerTimeoutError("unknown method"), asb.AppServerTransportError(),
                    asb.AppServerRpcError(-32600, "thread not found"),
                    asb.AppServerRpcError(-32600, "active writer conflict"),
                    asb.AppServerRpcError(-32600, "unknown variant 'admin', expected user or assistant"),
                    asb.AppServerRpcError(-32602, "unknown variant")):
            self.assertFalse(asb.is_confirmed_unknown_method_error(exc))

    def test_telemetry_inclusive_counts_deltas_and_resets(self):
        breakdown = dict(inputTokens=70, cachedInputTokens=25, outputTokens=20,
                         reasoningOutputTokens=8, totalTokens=90, cacheWriteInputTokens=2)
        usage = dict(modelContextWindow=120, last=breakdown, total=breakdown)
        telemetry = asb.compute_context_telemetry
        self.assertEqual(telemetry(usage, is_fresh_thread=True), {
            "contextWindowFillPct": 75.0, "lastInputFillPct": 58.3, "roundTokenUsage": breakdown,
        })
        baseline = {k: v - 1 for k, v in breakdown.items()}
        for base in (baseline, {"total": baseline}):
            self.assertEqual(telemetry(usage, baseline_token_usage=base)["roundTokenUsage"],
                             dict.fromkeys(breakdown, 1))
        for base in (None, {}, {"total": None}, dict(baseline, totalTokens=99),
                     dict(baseline, cachedInputTokens=False), dict(baseline, inputTokens=-1)):
            self.assertIsNone(telemetry(usage, baseline_token_usage=base)["roundTokenUsage"])
        self.assertIsNone(telemetry(usage, is_fork=True, baseline_token_usage=baseline)["roundTokenUsage"])
        for bad in (True, -2, 0, 3.5, None):
            result = telemetry(dict(usage, modelContextWindow=bad))
            self.assertIsNone(result["contextWindowFillPct"])
            self.assertIsNone(result["lastInputFillPct"])

    def test_compaction_and_early_observation_scope(self):
        n = asb.NotificationNormalizer(round_num=1, defer_until_bound=True)
        self.addCleanup(n.close)
        def event(method, item, turn="turn"):
            n.handle_notification(method, {"threadId": "thread", "turnId": turn, "item": item})
        compaction = {"type": "contextCompaction", "id": "c"}
        message = {"type": "userMessage", "id": "u", "clientId": "id"}
        event("item/started", compaction)
        event("item/completed", dict(compaction, id="other"), "foreign")
        event("item/started", message)
        n.bind_turn("thread", "turn")
        self.assertEqual(n.compaction_count, 0)
        for _ in range(2):
            event("item/completed", compaction)
        self.assertEqual(n.compaction_count, 1)
        n.handle_notification("turn/completed", {"threadId": "thread", "turn": {
            "id": "turn", "status": "completed", "items": [compaction, message],
        }})
        self.assertEqual(n.compaction_count, 1)
        for cid, rpc in (("id", "rpc_timeout"), ("late", "disconnected"), ("other", "acked")):
            n.register_steer_attempt(cid)
            n.record_steer_rpc_outcome(cid, rpc)
        final = n.finalize_steer_receipts(turn_completed_cleanly=True,
                                          thread_items=[dict(message, clientId="late")])
        self.assertEqual([r["observationOutcome"] for r in final],
                         ["delivered", "delivered", "not_observed"])
        self.assertEqual(final[0]["observedItemId"], "u")
        self.assertIsNotNone(final[0]["observedAt"])

    def test_inconclusive_observations_and_lifecycle(self):
        for clean in (True, False):
            n = asb.NotificationNormalizer(round_num=1)
            self.addCleanup(n.close)
            n.bind_turn("thread", "turn")
            n.register_steer_attempt("cid")
            n.record_steer_rpc_outcome("cid", "acked")
            if not clean:
                n.reconcile_steers_from_thread_items([{"type": "userMessage", "clientId": "other"}])
            result = n.finalize_steer_receipts(turn_completed_cleanly=clean)
            self.assertEqual(result[0]["observationOutcome"], "unverifiable")
        life = asb.TurnLifecycleCoordinator()
        self.assertEqual(life.state, "idle")
        life.begin_accepting()
        self.assertTrue(life.begin_interrupting())
        life.begin_accepting()
        self.assertEqual(life.state, "interrupting")
        life.begin_closing()
        self.assertFalse(life.begin_interrupting())
        life.mark_closed()
        self.assertEqual(life.state, "closed")

    def test_separate_control_admission_and_join(self):
        with tempfile.TemporaryDirectory() as td, ThreadPoolExecutor(3) as pool:
            sock = Path(td) / "control.sock"
            release = threading.Event()
            started = threading.Barrier(3)
            def handler(req):
                if req["cmd"] == "steer":
                    started.wait(timeout=3)
                    release.wait(timeout=30)
                return {"ok": True}
            server = asb.JobControlServer(sock, handler, max_concurrent_control=1)
            server.start()
            try:
                steers = [pool.submit(asb.send_control_command, sock, {"cmd": "steer"}) for _ in range(2)]
                started.wait(timeout=3)
                before = time.monotonic()
                busy = asb.send_control_command(sock, {"cmd": "steer"}, timeout=1)
                self.assertEqual(busy["code"], "steer_busy")
                for cmd in ("ping", "interrupt"):
                    self.assertTrue(asb.send_control_command(sock, {"cmd": cmd}, timeout=1)["ok"])
                self.assertLess(time.monotonic() - before, 2)
                stopping = pool.submit(server.stop)
                self.assertTrue(server._stop_event.wait(timeout=1))
                self.assertFalse(stopping.done())
            finally:
                release.set()
                server.stop()
            self.assertTrue(all(f.result()["ok"] for f in steers))
            stopping.result(timeout=1)
            self.assertFalse(server._handlers)
            self.assertFalse(sock.exists())

    def test_partial_write_closes_socket_or_stdin(self):
        for stdio in (True, False):
            for failure in (OSError(errno.EPIPE, "broken"), 0, "timeout"):
                client = object.__new__(asb.AppServerClient)
                client._closing = client._closed = False
                client._write_wake_r = client._eof_error = None
                client._eof_event = threading.Event()
                client._signal_wakeup = mock.Mock()
                client._fail_all_pending = mock.Mock()
                client._write_lock = threading.Lock()
                transport = mock.Mock(closed=False)
                transport.fileno.return_value = 12
                client._sock = None if stdio else transport
                client._proc = mock.Mock(stdin=transport) if stdio else None
                write_target = os if stdio else transport
                clock = [0, 0, 2 if failure == "timeout" else 0]
                with mock.patch.object(time, "monotonic", side_effect=clock), \
                     mock.patch.object(asb.select, "select", return_value=([], [12], [])), \
                     mock.patch.object(write_target, "write" if stdio else "send", side_effect=[1, failure]):
                    with self.assertRaises(asb.AppServerTimeoutError if failure == "timeout"
                                           else asb.AppServerTransportError):
                        client._send_raw({"x": 1}, deadline=1)
                self.assertTrue(client.is_eof)
                transport.close.assert_called_once()
                if not stdio:
                    transport.shutdown.assert_called_once_with(socket.SHUT_RDWR)
                with self.assertRaises(asb.AppServerTransportError):
                    client._send_raw({"x": 2})


class TestPureHelpers(unittest.TestCase):
    def test_build_user_input_text_and_local_images(self) -> None:
        items = asb.build_user_input("Fix the bug", ["/tmp/a.png", "rel/b.jpg"])
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0], {"type": "text", "text": "Fix the bug"})
        self.assertEqual(items[1], {"type": "localImage", "path": "/tmp/a.png"})
        self.assertEqual(items[2]["type"], "localImage")
        self.assertTrue(os.path.isabs(items[2]["path"]))
        self.assertTrue(items[2]["path"].endswith("rel/b.jpg"))

        img_only = asb.build_user_input("", ["/tmp/only.png"])
        self.assertEqual(img_only, [{"type": "localImage", "path": "/tmp/only.png"}])

    def test_map_mode_to_policies(self) -> None:
        yolo = asb.map_mode_to_policies("yolo", cwd="/tmp/repo")
        self.assertEqual(yolo["approvalPolicy"], "never")
        self.assertEqual(yolo["sandbox"], "danger-full-access")
        self.assertEqual(yolo["sandboxPolicy"], {"type": "dangerFullAccess"})

        ws = asb.map_mode_to_policies("workspace", cwd="/tmp/repo")
        self.assertEqual(ws["approvalPolicy"], "never")
        self.assertEqual(ws["sandbox"], "workspace-write")
        self.assertEqual(ws["sandboxPolicy"]["type"], "workspaceWrite")
        self.assertEqual(ws["sandboxPolicy"]["writableRoots"], ["/tmp/repo"])

        ro = asb.map_mode_to_policies("readonly", cwd="/tmp/repo")
        self.assertEqual(ro["approvalPolicy"], "never")
        self.assertEqual(ro["sandbox"], "read-only")
        self.assertEqual(ro["sandboxPolicy"], {"type": "readOnly"})

        with self.assertRaises(ValueError):
            asb.map_mode_to_policies("invalid-mode")

    def test_handle_server_request_schema_shapes(self) -> None:
        # Strict yolo-only auto-approve ONLY when thread/turn scope matches!
        res, err = asb.handle_server_request(
            "item/commandExecution/requestApproval",
            {"kind": "command", "threadId": "thr-1", "turnId": "turn-1"},
            mode="yolo",
            expected_thread_id="thr-1",
            expected_turn_id="turn-1",
        )
        self.assertIsNone(err)
        self.assertEqual(res, {"decision": "accept"})

        res, err = asb.handle_server_request(
            "item/fileChange/requestApproval",
            {"threadId": "thr-1", "turnId": "turn-1"},
            mode="yolo",
            expected_thread_id="thr-1",
            expected_turn_id="turn-1",
        )
        self.assertIsNone(err)
        self.assertEqual(res, {"decision": "accept"})

        res, err = asb.handle_server_request(
            "execCommandApproval",
            {"conversationId": "thr-1"},
            mode="yolo",
            expected_thread_id="thr-1",
            expected_turn_id="turn-1",
        )
        self.assertIsNone(err)
        self.assertEqual(res, {"decision": "approved"})

        res, err = asb.handle_server_request(
            "applyPatchApproval",
            {"conversationId": "thr-1"},
            mode="yolo",
            expected_thread_id="thr-1",
            expected_turn_id="turn-1",
        )
        self.assertIsNone(err)
        self.assertEqual(res, {"decision": "approved"})

        req_perms = {
            "network": {"enabled": True},
            "fileSystem": {"write": ["/etc"]},
        }
        res, err = asb.handle_server_request(
            "item/permissions/requestApproval",
            {"threadId": "thr-1", "turnId": "turn-1", "permissions": req_perms},
            mode="yolo",
            expected_thread_id="thr-1",
            expected_turn_id="turn-1",
        )
        self.assertIsNone(err)
        self.assertEqual(res, {"permissions": req_perms, "scope": "turn"})

        # R2 P0 #4: Unattributed, foreign-thread, foreign-turn, missing-turnId,
        # missing expected_thread_id/expected_turn_id, or read-only mode MUST DECLINE!
        for bad_kwargs, bad_params in (
            # No expected_thread_id / expected_turn_id
            ({"mode": "yolo"}, {"threadId": "thr-1", "turnId": "turn-1", "permissions": req_perms}),
            # expected_turn_id is None for turn-scoped v2 approval
            ({"mode": "yolo", "expected_thread_id": "thr-1"}, {"threadId": "thr-1", "turnId": "turn-1", "permissions": req_perms}),
            # Missing turnId in params
            ({"mode": "yolo", "expected_thread_id": "thr-1", "expected_turn_id": "turn-1"}, {"threadId": "thr-1", "permissions": req_perms}),
            # Foreign threadId
            ({"mode": "yolo", "expected_thread_id": "thr-1", "expected_turn_id": "turn-1"}, {"threadId": "thr-OTHER", "turnId": "turn-1", "permissions": req_perms}),
            # Foreign turnId
            ({"mode": "yolo", "expected_thread_id": "thr-1", "expected_turn_id": "turn-1"}, {"threadId": "thr-1", "turnId": "turn-OTHER", "permissions": req_perms}),
            # read-only mode even with matching thread/turn
            ({"mode": "read-only", "expected_thread_id": "thr-1", "expected_turn_id": "turn-1"}, {"threadId": "thr-1", "turnId": "turn-1", "permissions": req_perms}),
        ):
            r_cmd, _ = asb.handle_server_request("item/commandExecution/requestApproval", bad_params, **bad_kwargs)
            self.assertEqual(r_cmd, {"decision": "decline"}, f"cmd must decline for {bad_kwargs} / {bad_params}")
            r_fc, _ = asb.handle_server_request("item/fileChange/requestApproval", bad_params, **bad_kwargs)
            self.assertEqual(r_fc, {"decision": "decline"}, f"fileChange must decline for {bad_kwargs} / {bad_params}")
            r_perm, _ = asb.handle_server_request("item/permissions/requestApproval", bad_params, **bad_kwargs)
            self.assertEqual(r_perm, {"permissions": {}, "scope": "turn"}, f"perms must be empty for {bad_kwargs} / {bad_params}")

        for v1_method in ("execCommandApproval", "applyPatchApproval"):
            for bad_kwargs, bad_params in (
                ({"mode": "yolo"}, {"conversationId": "thr-1"}),
                ({"mode": "yolo", "expected_thread_id": "thr-1"}, {}),
                ({"mode": "yolo", "expected_thread_id": "thr-1"}, {"conversationId": "thr-OTHER"}),
                ({"mode": "yolo", "expected_thread_id": "thr-1", "expected_turn_id": "turn-1"}, {"conversationId": "thr-1", "turnId": "turn-OTHER"}),
                ({"mode": "yolo", "expected_thread_id": "thr-1"}, {"conversationId": "thr-1", "turnId": "turn-1"}),
                ({"mode": "read-only", "expected_thread_id": "thr-1", "expected_turn_id": "turn-1"}, {"conversationId": "thr-1"}),
            ):
                r_v1, _ = asb.handle_server_request(v1_method, bad_params, **bad_kwargs)
                self.assertIn("denied", r_v1["decision"], f"{v1_method} must deny for {bad_kwargs} / {bad_params}")

        # workspace mode MUST NEVER auto-approve even when approval_policy="never"
        res, err = asb.handle_server_request(
            "item/commandExecution/requestApproval",
            {},
            mode="workspace",
            approval_policy="never",
        )
        self.assertIsNone(err)
        self.assertEqual(res, {"decision": "decline"})

        res, err = asb.handle_server_request(
            "item/fileChange/requestApproval",
            {},
            mode="workspace",
            approval_policy="never",
        )
        self.assertIsNone(err)
        self.assertEqual(res, {"decision": "decline"})

        res, err = asb.handle_server_request(
            "execCommandApproval", {}, mode="workspace", approval_policy="never"
        )
        self.assertIsNone(err)
        self.assertIsInstance(res, dict)
        self.assertIn("denied", res["decision"])
        self.assertIn("rejection", res["decision"]["denied"])

        res, err = asb.handle_server_request(
            "applyPatchApproval", {}, mode="workspace", approval_policy="never"
        )
        self.assertIsNone(err)
        self.assertIsInstance(res, dict)
        self.assertIn("denied", res["decision"])
        self.assertIn("rejection", res["decision"]["denied"])

        # workspace mode returns empty permissions (NEVER echoes back requested permissions)
        res, err = asb.handle_server_request(
            "item/permissions/requestApproval",
            {"permissions": req_perms},
            mode="workspace",
            approval_policy="never",
        )
        self.assertIsNone(err)
        self.assertEqual(res, {"permissions": {}, "scope": "turn"})

        # User input never hangs and returns schema-valid answers map
        res, err = asb.handle_server_request(
            "item/tool/requestUserInput",
            {"questions": [{"id": "q_auth", "header": "Auth", "question": "Which mode?"}]},
            mode="yolo",
        )
        self.assertIsNone(err)
        self.assertIn("q_auth", res["answers"])
        self.assertIn("need_parent_input", res["answers"]["q_auth"]["answers"][0])

        # MCP elicitation declines cleanly
        res, err = asb.handle_server_request("mcpServer/elicitation/request", {}, mode="yolo")
        self.assertIsNone(err)
        self.assertEqual(res, {"action": "decline"})

        # Dynamic tool call fails cleanly
        res, err = asb.handle_server_request("item/tool/call", {}, mode="yolo")
        self.assertIsNone(err)
        self.assertFalse(res["success"])
        self.assertIn("errorMessage", res)

        # Unknown method returns JSON-RPC -32601
        res, err = asb.handle_server_request("nonexistent/method", {}, mode="yolo")
        self.assertIsNone(res)
        self.assertEqual(err[0], -32601)

    def test_resolve_control_socket_path_macos_104_byte_guard(self) -> None:
        short_dir = Path("/tmp/j1")
        short_path = asb.resolve_control_socket_path(short_dir, "cdx-short-1")
        self.assertEqual(short_path, short_dir / "control.sock")

        short_run_path = asb.resolve_control_socket_path(
            short_dir, "cdx-short-1", run_id="run-r2"
        )
        self.assertEqual(short_run_path, short_dir / "control-run-r2.sock")

        long_dir = Path("/tmp/" + "very-long-directory-segment-" * 5 + "job")
        real_long_dir = os.path.realpath(str(long_dir))
        self.assertGreater(len(str(long_dir / "control.sock").encode("utf-8")), 96)
        job_id = "cdx-20261215-120000-abcdef"
        fallback = asb.resolve_control_socket_path(long_dir, job_id)
        expected_digest = hashlib.sha256(
            f"{real_long_dir}:{job_id}".encode("utf-8")
        ).hexdigest()[:16]
        self.assertEqual(fallback, Path(f"/tmp/agy2codex-ctl-{expected_digest}.sock"))
        self.assertLessEqual(len(str(fallback).encode("utf-8")), asb.MAX_UNIX_SOCK_PATH_BYTES)

        run_id = "run-round-2-xyz"
        fallback_run = asb.resolve_control_socket_path(long_dir, job_id, run_id=run_id)
        expected_run_digest = hashlib.sha256(
            f"{real_long_dir}:{job_id}:{run_id}".encode("utf-8")
        ).hexdigest()[:16]
        self.assertEqual(
            fallback_run, Path(f"/tmp/agy2codex-ctl-{expected_run_digest}.sock")
        )
        self.assertNotEqual(fallback_run, fallback)
        self.assertLessEqual(
            len(str(fallback_run).encode("utf-8")), asb.MAX_UNIX_SOCK_PATH_BYTES
        )

        # Distinct temp job_dirs with identical (job_id, run_id) MUST NOT collide in /tmp!
        with (
            tempfile.TemporaryDirectory(prefix="agy2codex-sock-a-" + "x" * 60) as td_a,
            tempfile.TemporaryDirectory(prefix="agy2codex-sock-b-" + "y" * 60) as td_b,
        ):
            dir_a = Path(td_a) / "job"
            dir_b = Path(td_b) / "job"
            sock_a = asb.resolve_control_socket_path(dir_a, job_id, run_id=run_id)
            sock_b = asb.resolve_control_socket_path(dir_b, job_id, run_id=run_id)
            self.assertEqual(sock_a.parent, Path("/tmp"))
            self.assertEqual(sock_b.parent, Path("/tmp"))
            self.assertNotEqual(sock_a, sock_b)
            sock_a_norun = asb.resolve_control_socket_path(dir_a, job_id)
            sock_b_norun = asb.resolve_control_socket_path(dir_b, job_id)
            self.assertNotEqual(sock_a_norun, sock_b_norun)

    def test_validate_disabled_plugin_ids_tristate_and_blanks(self) -> None:
        self.assertIsNone(asb.validate_disabled_plugin_ids(None))
        self.assertEqual(asb.validate_disabled_plugin_ids([]), [])
        self.assertEqual(
            asb.validate_disabled_plugin_ids(["plugin.a", "plugin.b"]),
            ["plugin.a", "plugin.b"],
        )
        for bad in ([""], ["   "], ["plugin.a", "\t\n"], "not-a-list", [123]):
            with self.assertRaises(ValueError):
                asb.validate_disabled_plugin_ids(bad)  # type: ignore[arg-type]

    def test_normalizer_strict_thread_turn_isolation_and_early_buffering(self) -> None:
        norm = asb.NotificationNormalizer(
            round_num=1,
            expected_thread_id="thr-A",
            defer_until_bound=True,
        )
        # Early notifications arrive while turn/start is in flight:
        # 1) Turn B (foreign) emits final_answer and completes
        norm.handle_notification(
            "item/completed",
            {
                "threadId": "thr-A",
                "turnId": "turn-B",
                "item": {
                    "type": "agentMessage",
                    "id": "msg-B",
                    "phase": "final_answer",
                    "text": "TURN_B_SECRET",
                },
            },
        )
        norm.handle_notification(
            "turn/completed",
            {
                "threadId": "thr-A",
                "turn": {"id": "turn-B", "items": [], "status": "completed"},
            },
        )
        # 2) Different thread emits final_answer
        norm.handle_notification(
            "item/completed",
            {
                "threadId": "thr-OTHER",
                "turnId": "turn-A",
                "item": {
                    "type": "agentMessage",
                    "id": "msg-other",
                    "phase": "final_answer",
                    "text": "OTHER_THREAD_SECRET",
                },
            },
        )
        # 3) Our turn A starts and completes early with empty items
        norm.handle_notification(
            "turn/started",
            {"threadId": "thr-A", "turn": {"id": "turn-A", "items": [], "status": "inProgress"}},
        )
        norm.handle_notification(
            "turn/completed",
            {"threadId": "thr-A", "turn": {"id": "turn-A", "items": [], "status": "completed"}},
        )

        # Now turn/start returns turn-A -> bind strictly to (thr-A, turn-A)
        _, comp = norm.bind_turn("thr-A", "turn-A")
        self.assertIsNotNone(comp)
        assert comp is not None
        self.assertEqual(comp["turnId"], "turn-A")
        self.assertEqual(comp["status"], "completed")
        # Phase MUST be "finalizing" (NOT "completed") before exit verification
        self.assertEqual(norm.snapshot_status()[1], "finalizing")
        # Turn A had no final answer of its own -> MUST NOT leak Turn B or OTHER thread!
        self.assertIsNone(norm.get_final_assistant_message("thr-A", "turn-A"))
        self.assertIsNone(norm.get_final_assistant_message())
        norm.close()

    def test_normalizer_excludes_commentary_and_partial_answer(self) -> None:
        norm = asb.NotificationNormalizer(
            round_num=1,
            expected_thread_id="thr-1",
            defer_until_bound=True,
        )
        norm.bind_turn("thr-1", "turn-1")

        # Deltas + completed items for commentary and partial_answer must be excluded
        norm.handle_notification(
            "item/started",
            {
                "threadId": "thr-1",
                "turnId": "turn-1",
                "item": {"type": "agentMessage", "id": "m-comm", "phase": "commentary"},
            },
        )
        norm.handle_notification(
            "item/agentMessage/delta",
            {"threadId": "thr-1", "turnId": "turn-1", "itemId": "m-comm", "delta": "Thinking aloud"},
        )
        norm.handle_notification(
            "item/completed",
            {
                "threadId": "thr-1",
                "turnId": "turn-1",
                "item": {
                    "type": "agentMessage",
                    "id": "m-comm",
                    "phase": "commentary",
                    "text": "Thinking aloud",
                },
            },
        )
        norm.handle_notification(
            "item/agentMessage/delta",
            {"threadId": "thr-1", "turnId": "turn-1", "itemId": "m-part", "delta": "Partial draft"},
        )
        norm.handle_notification(
            "item/completed",
            {
                "threadId": "thr-1",
                "turnId": "turn-1",
                "item": {
                    "type": "agentMessage",
                    "id": "m-part",
                    "phase": "partial_answer",
                    "text": "Partial draft",
                },
            },
        )
        self.assertIsNone(norm.get_final_assistant_message())

        # turn/completed items with commentary/partial_answer also excluded
        norm.handle_notification(
            "turn/completed",
            {
                "threadId": "thr-1",
                "turn": {
                    "id": "turn-1",
                    "status": "completed",
                    "items": [
                        {"type": "agentMessage", "id": "m-c2", "phase": "commentary", "text": "Nope"},
                        {"type": "agentMessage", "id": "m-p2", "phase": "partial_answer", "text": "Still nope"},
                    ],
                },
            },
        )
        self.assertIsNone(norm.get_final_assistant_message())
        norm.close()

    def test_normalizer_malformed_turn_completed_fails_protocol_error(self) -> None:
        for bad_params in (
            {},
            {"threadId": "thr-1", "turn": {}},
            {"threadId": "thr-1", "turn": {"id": "turn-1"}},
            {"threadId": "thr-1", "turn": {"id": "turn-1", "items": [], "status": "bogus"}},
            {"threadId": "thr-1", "turn": {"id": "turn-1", "items": [], "status": "inProgress"}},
            {"threadId": "thr-1"},
            {"turn": {"id": "turn-1", "items": [], "status": "completed"}},
            # R3 P0 #5: v2 Turn requires `items` array; missing or non-list MUST fail!
            {"threadId": "thr-1", "turn": {"id": "turn-1", "status": "completed"}},
            {"threadId": "thr-1", "turn": {"id": "turn-1", "status": "interrupted"}},
            {"threadId": "thr-1", "turn": {"id": "turn-1", "status": "failed"}},
            {"threadId": "thr-1", "turn": {"id": "turn-1", "status": "completed", "items": None}},
            {"threadId": "thr-1", "turn": {"id": "turn-1", "status": "completed", "items": {}}},
            {"threadId": "thr-1", "turn": {"id": "turn-1", "status": "completed", "items": "bad"}},
        ):
            norm = asb.NotificationNormalizer(
                round_num=1,
                expected_thread_id="thr-1",
                defer_until_bound=True,
            )
            norm.bind_turn("thr-1", "turn-1")
            changed, comp = norm.handle_notification("turn/completed", bad_params)
            self.assertTrue(changed, f"Expected failure for {bad_params!r}")
            self.assertIsNotNone(comp, f"Expected completed_turn error dict for {bad_params!r}")
            assert comp is not None
            self.assertEqual(comp["status"], "failed", f"Must not default to completed: {bad_params!r}")
            self.assertTrue(comp.get("protocolError"))
            self.assertIs(comp.get("confirmedTerminal"), False)
            self.assertEqual(norm.snapshot_status()[1], "failed")
            norm.close()

    def test_control_server_run_id_validation_and_inode_safe_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sock_path = Path(td) / "control-run-a.sock"
            seen: List[Dict[str, Any]] = []

            def _handler(req: Dict[str, Any]) -> Dict[str, Any]:
                seen.append(req)
                return {"ok": True, "echo": req.get("cmd")}

            srv1 = asb.JobControlServer(sock_path, _handler, run_id="run-a")
            srv1.start()
            try:
                # Missing runId rejected
                r_missing = asb.send_control_command(
                    sock_path, {"cmd": "steer", "message": "hi"}
                )
                self.assertFalse(r_missing["ok"])
                self.assertEqual(r_missing["code"], "stale_run_id")

                # Wrong runId rejected on both steer and interrupt
                r_wrong_steer = asb.send_control_command(
                    sock_path, {"cmd": "steer", "runId": "run-old", "message": "hi"}
                )
                self.assertFalse(r_wrong_steer["ok"])
                self.assertEqual(r_wrong_steer["code"], "stale_run_id")

                r_wrong_int = asb.send_control_command(
                    sock_path, {"cmd": "interrupt", "runId": "run-old"}
                )
                self.assertFalse(r_wrong_int["ok"])
                self.assertEqual(r_wrong_int["code"], "stale_run_id")

                # Handler was NEVER invoked for rejected requests
                self.assertEqual(seen, [])

                # Matching runId accepted
                r_ok = asb.send_control_command(
                    sock_path, {"cmd": "steer", "runId": "run-a", "message": "hi"}
                )
                self.assertTrue(r_ok["ok"])
                self.assertEqual(len(seen), 1)

                # Simulate a replacement socket bound at the same path (new inode):
                # srv1.stop() MUST NOT unlink srv2's socket!
                srv1_ino = srv1.owned_inode
                sock_path.unlink()
                srv2 = asb.JobControlServer(sock_path, _handler, run_id="run-b")
                srv2.start()
                try:
                    self.assertNotEqual(srv1_ino, srv2.owned_inode)
                    srv1.stop()
                    # srv2's socket must still exist and serve requests!
                    self.assertTrue(sock_path.exists())
                    r_srv2 = asb.send_control_command(
                        sock_path, {"cmd": "ping", "runId": "run-b"}
                    )
                    self.assertTrue(r_srv2["ok"])
                finally:
                    srv2.stop()
                self.assertFalse(sock_path.exists())
            finally:
                srv1.stop()

    def test_control_server_unlinks_socket_when_chmod_fails_after_bind(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sock_path = Path(td) / "control-chmod-fail.sock"
            real_chmod = os.chmod

            def _failing_chmod(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
                if os.fspath(path) == os.fspath(sock_path):
                    raise OSError(errno.EPERM, "simulated chmod failure")
                return real_chmod(path, mode, *args, **kwargs)

            srv = asb.JobControlServer(sock_path, lambda _req: {"ok": True}, run_id="run-chmod")
            with mock.patch.object(os, "chmod", side_effect=_failing_chmod):
                with self.assertRaises(asb.AppServerTransportError):
                    srv.start()

            # Socket bound right before chmod failed MUST have been unlinked immediately!
            self.assertFalse(sock_path.exists())
            self.assertFalse(os.path.islink(os.fspath(sock_path)))
            self.assertIsNone(srv.socket_owner_stat)

    def test_control_server_socket_owner_stat_and_unlink_owned_socket(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            job_dir = Path(td) / "job-1"
            job_dir.mkdir()
            sock_path = job_dir / "control-run-orphan.sock"

            srv = asb.JobControlServer(sock_path, lambda _req: {"ok": True}, run_id="run-orphan")
            srv.start()
            try:
                st = os.lstat(os.fspath(sock_path))
                self.assertEqual(
                    srv.socket_owner_stat,
                    {"dev": st.st_dev, "ino": st.st_ino},
                )
                # Simulate hard crash: close server socket without unlinking file
                srv._stop_event.set()
                if srv._srv_sock is not None:
                    srv._srv_sock.close()
                    srv._srv_sock = None
                if srv._thread is not None:
                    srv._thread.join(timeout=2.0)
                srv._owned_dev = None
                srv._owned_ino = None
                srv._bound_stat = None
            finally:
                srv.stop()

            self.assertTrue(sock_path.exists())

            # Wrong dev/ino rejected
            self.assertFalse(asb.unlink_owned_socket(sock_path, st.st_dev, st.st_ino + 1))
            self.assertFalse(asb.unlink_owned_socket(sock_path, True, st.st_ino))  # type: ignore[arg-type]
            self.assertTrue(sock_path.exists())

            # Mismatched job_dir / job_id / run_id rejected
            self.assertFalse(
                asb.unlink_owned_socket(
                    sock_path,
                    st.st_dev,
                    st.st_ino,
                    job_dir=job_dir,
                    job_id="cdx-1",
                    run_id="run-different",
                )
            )
            self.assertTrue(sock_path.exists())

            # Symlink pointing to the real socket MUST NOT be unlinked
            link_path = job_dir / "control-run-link.sock"
            link_path.symlink_to(sock_path)
            self.assertFalse(asb.unlink_owned_socket(link_path, st.st_dev, st.st_ino))
            self.assertTrue(os.path.islink(os.fspath(link_path)))
            self.assertTrue(sock_path.exists())
            link_path.unlink()

            # Matching path + type + (dev, ino) unlinks cleanly!
            self.assertTrue(
                asb.unlink_owned_socket(
                    sock_path,
                    st.st_dev,
                    st.st_ino,
                    job_dir=job_dir,
                    job_id="cdx-1",
                    run_id="run-orphan",
                )
            )
            self.assertFalse(sock_path.exists())

            # Regular file named control.sock MUST NOT be unlinked even with matching (dev, ino)
            reg = job_dir / "control.sock"
            reg.write_text("not a socket", encoding="utf-8")
            reg_st = os.lstat(os.fspath(reg))
            self.assertFalse(asb.unlink_owned_socket(reg, reg_st.st_dev, reg_st.st_ino))
            self.assertTrue(reg.is_file())

            # Non-control socket filename MUST NOT be unlinked even with matching (dev, ino)
            other_sock_path = job_dir / "random.sock"
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.bind(os.fspath(other_sock_path))
                ost = os.lstat(os.fspath(other_sock_path))
                self.assertFalse(asb.unlink_owned_socket(other_sock_path, ost.st_dev, ost.st_ino))
                self.assertTrue(other_sock_path.exists())
            finally:
                s.close()
                if other_sock_path.exists():
                    other_sock_path.unlink()

            # /tmp/agy2codex-ctl-<16hex>.sock fallback path unlinks cleanly when owned
            tmp_sock = Path(f"/tmp/agy2codex-ctl-{hashlib.sha256(f'orphan:{os.getpid()}'.encode()).hexdigest()[:16]}.sock")
            if tmp_sock.exists():
                tmp_sock.unlink()
            s2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s2.bind(os.fspath(tmp_sock))
                tst = os.lstat(os.fspath(tmp_sock))
                self.assertTrue(asb.unlink_owned_socket(tmp_sock, tst.st_dev, tst.st_ino))
                self.assertFalse(tmp_sock.exists())
            finally:
                s2.close()
                if tmp_sock.exists():
                    tmp_sock.unlink()

    def test_normalizer_exec_compat_and_delta_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            rev = td_path / "round-1-events.jsonl"
            mev = td_path / "events.jsonl"
            stream = td_path / "stream.jsonl"

            norm = asb.NotificationNormalizer(
                round_num=1,
                round_events_file=rev,
                master_events_file=mev,
                stream_file=stream,
            )
            norm.handle_notification("thread/started", {"thread": {"id": "thr-compat-1"}})
            norm.handle_notification("turn/started", {"threadId": "thr-compat-1", "turn": {"id": "t1"}})
            norm.handle_notification(
                "item/started",
                {
                    "threadId": "thr-compat-1",
                    "turnId": "t1",
                    "item": {"type": "commandExecution", "id": "c1", "command": "/bin/zsh -lc 'npm test'"},
                },
            )
            norm.handle_notification(
                "item/completed",
                {
                    "threadId": "thr-compat-1",
                    "turnId": "t1",
                    "item": {
                        "type": "fileChange",
                        "id": "f1",
                        "changes": [{"path": "/repo/src/index.ts", "kind": "update"}],
                    },
                },
            )
            # Commentary followed by delta-only final item
            norm.handle_notification(
                "item/agentMessage/delta",
                {"threadId": "thr-compat-1", "turnId": "t1", "itemId": "m_delta", "delta": '{"status":'},
            )
            norm.handle_notification(
                "item/agentMessage/delta",
                {"threadId": "thr-compat-1", "turnId": "t1", "itemId": "m_delta", "delta": '"done"}'},
            )
            self.assertEqual(norm.get_final_assistant_message(), '{"status":"done"}')

            # Explicit final_answer takes precedence over commentary
            norm.handle_notification(
                "item/completed",
                {
                    "threadId": "thr-compat-1",
                    "turnId": "t1",
                    "item": {"type": "agentMessage", "id": "m_c", "phase": "commentary", "text": "Working..."},
                },
            )
            norm.handle_notification(
                "item/completed",
                {
                    "threadId": "thr-compat-1",
                    "turnId": "t1",
                    "item": {"type": "agentMessage", "id": "m_f", "phase": "final_answer", "text": "FINAL"},
                },
            )
            self.assertEqual(norm.get_final_assistant_message(), "FINAL")
            norm.close()

            # Verify exec-compatible events work with agy2codex.py extractors
            events = [json.loads(ln) for ln in rev.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(dc.extract_thread_id_from_event(events[0]), "thr-compat-1")
            self.assertEqual(dc.extract_last_tool_from_event(events[1]), "thinking")
            self.assertEqual(dc.extract_last_tool_from_event(events[2]), "cmd: npm test")
            self.assertEqual(dc.extract_last_tool_from_event(events[3]), "edit: index.ts")


class TestStdioAppServerIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mock_bin = _write_executable(self.root / "mock-codex", MOCK_CODEX_SCRIPT)
        self.job_dir = self.root / "job"
        self.job_dir.mkdir()
        self.record_file = self.root / "mock_record.jsonl"
        self.schema = json.loads((SRC_DIR / "result.schema.json").read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _read_records(self) -> List[Dict[str, Any]]:
        if not self.record_file.is_file():
            return []
        return [
            json.loads(ln)
            for ln in self.record_file.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]

    def _make_env(self, scenario: str) -> Dict[str, str]:
        env = dict(os.environ)
        env["MOCK_SCENARIO"] = scenario
        env["MOCK_RECORD_FILE"] = str(self.record_file)
        env["ANTIGRAVITY_CSRF_TOKEN"] = "secret-should-be-scrubbed"
        env["ANTIGRAVITY_AGENT"] = "should-be-scrubbed"
        env["KEEP_ME_ENV"] = "kept-value"
        return env

    def _v2_config(self, scenario, **kwargs):
        return asb.AppServerRoundConfig(
            str(self.mock_bin), "cdx-v2", self.job_dir / scenario, 1, str(self.root), "task",
            env=self._make_env(scenario), turn_timeout=3, **kwargs,
        )

    def _v2_rpcs(self, start=0):
        return [r for r in self._read_records()[start:] if r["kind"] == "rpc"]

    def test_gate_c1_approval_never_opens_on_registration_failure(self):
        scopes = []
        original = asb.AppServerClient.set_approval_scope
        def record(client, thread, turn):
            if turn:
                scopes.append((thread, turn))
            return original(client, thread, turn)
        with mock.patch.object(asb.AppServerClient, "set_approval_scope", record):
            result = asb.run_app_server_round(
                self._v2_config("interrupt_me"), on_turn_started=mock.Mock(side_effect=OSError("fenced")))
        self.assertEqual(result.turn_status, "failed")
        self.assertIn("turn/interrupt", [r["method"] for r in self._v2_rpcs()])
        self.assertFalse(scopes)

    def test_gate_c2_reconciliation_reads_current_turn_before_close(self):
        paths, responses = [], []
        caller = threading.current_thread()

        def steer(*_):
            if threading.current_thread() is caller and not responses:
                responses.append(asb.send_control_command(paths[0], {
                    "cmd": "steer", "message": "more", "clientId": "cid",
                }))

        items = [dict(type="userMessage", id="current", clientId="cid")]
        thread = dict(id="thr_mock_001", turns=[
            dict(id="other", items=[dict(items[0], id="wrong")]),
            dict(id="turn_mock_001", items=items),
        ])
        with mock.patch.object(asb.AppServerClient, "thread_read", return_value={"thread": thread}) as read:
            result = asb.run_app_server_round(self._v2_config("delivery_legacy"),
                on_control_socket_ready=lambda path, _: paths.append(path),
                on_progress=steer)
        self.assertTrue(responses[0]["ok"])
        read.assert_called_once()
        self.assertEqual(result.steer_receipts[0]["observedItemId"], "current")
        self.assertEqual(result.steer_receipts[0]["observationOutcome"], "delivered")

    def test_r2_stalled_drain_without_thread_read_is_unverifiable(self):
        client = mock.Mock(_reader_drained=threading.Event(), _eof_event=threading.Event(), _eof_error=None)
        self.assertIs(asb.AppServerClient.drain_notifications(client, 0), False)
        client._eof_event.set()
        self.assertIs(asb.AppServerClient.drain_notifications(client, 0), True)

        paths = []
        def steer(_turn):
            reply = asb.send_control_command(paths[0], {"cmd": "steer", "message": "more", "clientId": "cid"})
            self.assertTrue(reply["ok"])

        original = asb.NotificationNormalizer._observe_item
        def defer_echo(normalizer, key, item, **kwargs):
            if item.get("clientId") == "cid":
                item = dict(item, clientId="other")
            original(normalizer, key, item, **kwargs)

        with mock.patch.object(asb.NotificationNormalizer, "_observe_item", defer_echo), \
                mock.patch.object(asb.AppServerClient, "drain_notifications", return_value=False) as drain, \
                mock.patch.object(asb.AppServerClient, "thread_read", side_effect=asb.AppServerError("timeout")):
            result = asb.run_app_server_round(self._v2_config("delivery_ordered"),
                on_control_socket_ready=lambda path, _: paths.append(path), on_turn_ready=steer)
        self.assertEqual(drain.call_count, 2)
        receipt, = result.steer_receipts
        self.assertEqual((receipt["rpcOutcome"], receipt["observationOutcome"]), ("acked", "unverifiable"))

    def test_p0_steer_partial_read_and_abnormal_eof_cannot_prove_absence(self):
        client = mock.Mock(_reader_drained=threading.Event(), _eof_event=threading.Event(), _eof_error=None)
        client._signal_read_wakeup.side_effect = lambda: asb.AppServerClient._mark_transport_broken(
            client, OSError("writer failed"))
        self.assertFalse(asb.AppServerClient.drain_notifications(client, 0))
        self.assertFalse(asb.AppServerClient.drain_notifications(client, 0))
        client._eof_error = None
        client._closed = client._closing = False
        client._iter_raw_lines.side_effect = OSError("reader failed")
        asb.AppServerClient._reader_loop(client)
        self.assertFalse(asb.AppServerClient.drain_notifications(client, 0))

        for status, echoed, expected in (("inProgress", "other", "unverifiable"),
                                         (None, "other", "unverifiable"),
                                         ("inProgress", "cid", "delivered"),
                                         ("completed", "other", "not_observed")):
            paths = []
            def steer(_turn):
                reply = asb.send_control_command(paths[0], {"cmd": "steer", "message": "more", "clientId": "cid"})
                self.assertTrue(reply["ok"])

            item = dict(type="userMessage", id="current", clientId=echoed)
            turn = dict(id="turn_mock_001", status=status, items=[item])
            read = {"thread": dict(id="thr_mock_001", turns=[turn])}
            with self.subTest(status=status, echoed=echoed), \
                    mock.patch.object(asb.AppServerClient, "thread_read", return_value=read), \
                    mock.patch.object(asb.AppServerClient, "drain_notifications", return_value=status is None):
                result = asb.run_app_server_round(self._v2_config("delivery_legacy"),
                    on_control_socket_ready=lambda path, _: paths.append(path), on_turn_ready=steer)
                receipt, = result.steer_receipts
                self.assertEqual((receipt["rpcOutcome"], receipt["observationOutcome"]), ("acked", expected))

    def test_p0_fork_rejects_conflict_from_either_rpc_before_submit(self):
        original = asb.AppServerClient.thread_read
        def empty_child(client, tid, **kwargs):
            if tid == "source":
                return original(client, tid, **kwargs)
            return {"thread": {"id": tid, "turns": []}}

        for scenario, read in (("fork_ok", empty_child), ("fork_read", original)):
            cfg = self._v2_config(scenario, session_op="fork", fork_source_thread_id="source",
                                  fork_last_turn_id="a")
            with self.subTest(scenario=scenario), \
                    mock.patch.object(asb.AppServerClient, "thread_read", autospec=True, side_effect=read) as calls:
                result = asb.run_app_server_round(cfg)
                self.assertIn("prefix", result.error_message)
                self.assertEqual(calls.call_count, 1 if scenario == "fork_ok" else 2)
                self.assertNotIn("turn/start", [r["method"] for r in self._v2_rpcs()])

    def test_r2_fork_rejects_extra_turn_after_explicit_boundary(self):
        cfg = self._v2_config("fork_ok", session_op="fork", fork_source_thread_id="source",
                              fork_last_turn_id="a")
        result = asb.run_app_server_round(cfg)
        self.assertFalse(result.ok)
        self.assertNotIn("turn/start", [r["method"] for r in self._v2_rpcs()])
        self.assertIn("prefix", result.error_message)

    def test_gate_c3_truncated_child_history_is_unknown(self):
        cfg = self._v2_config("fork_partial", session_op="fork", fork_source_thread_id="source")
        result = asb.run_app_server_round(cfg)
        self.assertTrue(result.ok, result.error_message)
        self.assertIsNone(result.pre_submit_turn_ids)
        self.assertEqual([r["params"]["threadId"] for r in self._v2_rpcs()
                          if r["method"] == "thread/read"], ["source", "child"])

    def test_gate_c4_invalid_variant_is_never_method_rejection(self):
        for message in ("invalid request: unknown variant output_text, expected input_text",
                        "unknown variant thread/inject_items", "parameter error: unknown method"):
            self.assertFalse(asb.is_confirmed_unknown_method_error(asb.AppServerRpcError(-32600, message)))

    def test_v2_steer_wire_outcomes_and_shutdown_order(self):
        cases = [
            ("ordered", "acked", "delivered"),
            ("item_first", "acked", "delivered"),
            ("turn_first", "acked", "delivered"),
            ("legacy", "acked", "unverifiable"),
            ("timeout", "rpc_timeout", "unverifiable"),
            ("disconnect", "disconnected", "unverifiable"),
            ("rejected", "rejected", "not_observed"),
        ]
        for case, rpc, observation in cases:
            with self.subTest(case=case):
                cfg = self._v2_config("delivery_" + case, rpc_timeout=1)
                replies, paths, order = [], [], []
                start = len(self._read_records())
                original_handler = asb.JobControlServer._handle_connection
                original_stop = asb.JobControlServer.stop
                original_close = asb.AppServerClient.close
                original_normalizer_close = asb.NotificationNormalizer.close
                stopping = threading.Event()

                def handler(server, conn):
                    original_handler(server, conn)
                    if stopping.wait(timeout=3):
                        order.append("handler")

                def stop(server):
                    order.append("stop")
                    stopping.set()
                    original_stop(server)
                    order.append("joined")

                def close(client, **kwargs):
                    order.append("client")
                    return original_close(client, **kwargs)

                def close_normalizer(normalizer):
                    order.append("normalizer")
                    original_normalizer_close(normalizer)

                def steer(_turn):
                    key = "clientUserMessageId" if case == "ordered" else "clientId"
                    replies.append(asb.send_control_command(
                        paths[0], {"cmd": "steer", "message": "more", key: " cid "},
                    ))

                with mock.patch.object(asb.JobControlServer, "_handle_connection", handler), \
                     mock.patch.object(asb.JobControlServer, "stop", stop), \
                     mock.patch.object(asb.AppServerClient, "close", close), \
                     mock.patch.object(asb.NotificationNormalizer, "close", close_normalizer):
                    result = asb.run_app_server_round(
                        cfg, on_control_socket_ready=lambda sp, stat: paths.append(sp),
                        on_turn_ready=steer,
                    )
                self.assertEqual(order, ["stop", "handler", "joined", "normalizer", "client"])
                self.assertEqual(len(replies), 1, result.error_message)
                reply = replies[0]
                self.assertEqual(reply["ok"], rpc == "acked")
                self.assertEqual(reply["rpcOutcome"], rpc)
                self.assertEqual(reply["clientId"], "cid")
                self.assertIn("observationOutcome", reply)
                if case in ("item_first", "turn_first"):
                    self.assertEqual(reply["observationOutcome"], "delivered")
                self.assertEqual(result.steer_count, int(rpc == "acked"))
                self.assertEqual(len(result.steer_receipts), 1)
                receipt = result.steer_receipts[0]
                self.assertEqual((receipt["rpcOutcome"], receipt["observationOutcome"]), (rpc, observation))
                self.assertEqual(receipt["clientId"], "cid")
                wire = next(r for r in self._v2_rpcs(start) if r["method"] == "turn/steer")
                self.assertEqual(wire["params"]["clientUserMessageId"], "cid")
                events = [json.loads(line) for line in (cfg.job_dir / "stream.jsonl").read_text().splitlines()]
                self.assertTrue(any(e["type"] == "steer" for e in events))
                delivery = [e for e in events if e["type"] == "steer.delivery"]
                self.assertEqual(delivery[-1]["observationOutcome"], observation)
                self.assertEqual(delivery[-1]["rpcOutcome"], rpc)
                if observation == "delivered":
                    self.assertEqual(delivery[-1]["itemId"], "user1")

    def test_v2_two_inflight_steers_do_not_block_live_interrupt(self):
        cfg = self._v2_config("delivery_busy", steer_write_timeout=1.5)
        paths, writes = [], []
        ready, saturated = threading.Event(), threading.Event()
        original = asb.AppServerClient.turn_steer

        def steer(client, *args, **kwargs):
            writes.append(kwargs["_write_timeout"])
            return original(client, *args, **kwargs)

        with mock.patch.object(asb.AppServerClient, "turn_steer", steer), ThreadPoolExecutor(3) as pool:
            running = pool.submit(
                asb.run_app_server_round, cfg,
                on_control_socket_ready=lambda sp, _: paths.append(sp),
                on_turn_started=lambda _: ready.set(),
                on_progress=lambda _, phase, usage: saturated.set() if usage else None,
            )
            self.assertTrue(ready.wait(timeout=3))
            req = {"cmd": "steer", "message": "go"}
            pending = [pool.submit(asb.send_control_command, paths[0], req) for _ in range(2)]
            self.assertTrue(saturated.wait(timeout=2))
            start = time.monotonic()
            self.assertEqual(asb.send_control_command(paths[0], req)["code"], "steer_busy")
            self.assertTrue(asb.send_control_command(paths[0], {"cmd": "ping"})["ok"])
            interrupted = asb.send_control_command(paths[0], {"cmd": "interrupt", "requireTerminal": True})
            self.assertLess(time.monotonic() - start, 2)
            self.assertTrue(interrupted["terminal"])
            self.assertEqual(writes, [1.5, 1.5])
            self.assertEqual(len({f.result()["clientId"] for f in pending}), 2)
            result = running.result(timeout=5)
            self.assertEqual(result.turn_status, "interrupted")
            self.assertEqual(result.steer_count, 2)
            self.assertEqual([r["observationOutcome"] for r in result.steer_receipts],
                             ["unverifiable", "unverifiable"])

    def test_v2_registration_failure_before_handshake(self):
        for alias in ("on_control_socket_started", "on_control_socket_ready"):
            cfg = self._v2_config(alias)
            callback = mock.Mock(side_effect=RuntimeError("registration unavailable"))
            result = asb.run_app_server_round(cfg, **{alias: callback})
            callback.assert_called_once()
            self.assertEqual(result.turn_status, "failed")
            self.assertTrue(result.turn_confirmed_terminal)
            self.assertIn("registration unavailable", result.error_message)
            self.assertFalse(result.control_socket_path.exists())
        self.assertFalse(self._v2_rpcs())

    def test_v2_turn_registration_revoke_and_interrupt(self):
        for scenario, terminal in (("interrupt_me", True), ("interrupt_hangs", False)):
            start = len(self._read_records())
            cfg = self._v2_config(scenario, rpc_timeout=0.5)
            scopes = []
            original = asb.AppServerClient.turn_interrupt
            def interrupt(client, *args, **kwargs):
                scopes.append(client.get_approval_scope())
                return original(client, *args, **kwargs)
            with mock.patch.object(asb.AppServerClient, "turn_interrupt", interrupt):
                result = asb.run_app_server_round(
                    cfg, on_turn_started=mock.Mock(side_effect=OSError("manifest failed")),
                )
            self.assertEqual(scopes, [(None, None)])
            self.assertEqual(self._v2_rpcs(start)[-1]["method"], "turn/interrupt")
            self.assertEqual(result.turn_status, "failed")
            self.assertIn("manifest failed", result.error_message)
            self.assertIn("interrupt", result.error_message.lower())
            self.assertEqual(result.turn_confirmed_terminal, terminal)
            self.assertFalse(result.result_written)

    def test_v2_interrupt_fences_subsequent_steer(self):
        cfg = self._v2_config("interrupt_hangs", rpc_timeout=1, run_id="test")
        cfg.turn_timeout = 0.15
        replies, paths = [], []
        def on_turn(_):
            for cmd in ("interrupt", "steer"):
                replies.append(asb.send_control_command(paths[0], {
                    "cmd": cmd, "runId": "test", "waitTimeout": 0, "message": "hello",
                }))
        asb.run_app_server_round(cfg, on_control_socket_started=lambda sp, _: paths.append(sp),
                                 on_turn_ready=on_turn)
        self.assertTrue(replies[0]["ok"])
        self.assertEqual(replies[1]["code"], "turn_interrupting")
        self.assertNotIn("turn/steer", [r["method"] for r in self._v2_rpcs()])

    def test_v2_progress_failure_preserves_context_and_compaction(self):
        baseline = dict(inputTokens=10, cachedInputTokens=0, outputTokens=2,
                        reasoningOutputTokens=0, totalTokens=12)
        cfg = self._v2_config("compaction", session_op="resume", thread_id="src",
                              baseline_token_usage=baseline)
        progress = mock.Mock(side_effect=OSError("UI unavailable"))
        result = asb.run_app_server_round(cfg, on_progress=progress)
        self.assertTrue(progress.called)
        self.assertTrue(result.ok, result.error_message)
        self.assertEqual(result.compaction_count, 1)
        self.assertEqual(result.context_window_fill_pct, round(1500 / 200000 * 100, 1))
        self.assertEqual(result.last_input_fill_pct, 0.6)
        self.assertEqual(result.round_token_usage["totalTokens"], 2988)

    def test_v2_inject_success_fallback_and_uncertainty(self):
        items = asb.build_inject_items_payload([{"role": "user", "text": "background"}])
        for case in ("ok", "unknown", "variant", "missing_fallback", "invalid", "timeout", "disconnect"):
            with self.subTest(case=case):
                start = len(self._read_records())
                cfg = self._v2_config(
                    "inject_" + case, session_op="handoff_inject", rpc_timeout=0.6,
                    handoff_inject_items=items,
                    handoff_inline_fallback_text=None if case == "missing_fallback" else "context",
                )
                result = asb.run_app_server_round(cfg)
                rpcs = self._v2_rpcs(start)[2:]
                fallback = case == "unknown"
                submitted = fallback or case == "ok"
                self.assertEqual([r["method"] for r in rpcs],
                                 ["thread/start", "thread/inject_items"] + (["turn/start"] if submitted else []))
                self.assertEqual(rpcs[1]["params"], {"threadId": "thr_mock_001", "items": items})
                self.assertEqual(result.inject_uncertain, case in ("timeout", "disconnect"))
                self.assertEqual(result.inject_fallback_used, fallback)
                self.assertTrue(result.turn_confirmed_terminal)
                self.assertEqual(result.turn_status, "completed" if submitted else "failed")
                if submitted:
                    self.assertEqual(rpcs[2]["params"]["input"][0]["text"],
                                     "context\n\ntask" if fallback else "task")
                stream = (cfg.job_dir / "stream.jsonl").read_text()
                self.assertEqual("handoff.inject_fallback" in stream, fallback)

    def test_v2_new_session_validation_before_spawn(self):
        for fields in (dict(session_op="fork", fork_source_thread_id=" "),
                       dict(session_op="handoff_inject", handoff_inject_items=[]),
                       dict(session_op="handoff_inject", handoff_inject_items=[1]),
                       dict(session_op="resume"), dict(session_op="unknown")):
            with self.assertRaises(ValueError):
                asb.run_app_server_round(self._v2_config("invalid", **fields))
        self.assertFalse(self._read_records())

    def test_v2_fork_rejects_wrong_source_active_or_reused_thread(self):
        for scenario, requested in (("fork_ok", "active"), ("fork_ok", "missing"),
                                    ("fork_active_only", None), ("fork_wrong", None),
                                    ("fork_malformed", None), ("fork_same", "a")):
            start = len(self._read_records())
            cfg = self._v2_config(scenario, session_op="fork", fork_source_thread_id="source",
                                  fork_last_turn_id=requested)
            result = asb.run_app_server_round(cfg)
            self.assertEqual(result.turn_status, "failed")
            self.assertTrue(result.turn_confirmed_terminal)
            self.assertEqual([r["method"] for r in self._v2_rpcs(start)[2:]],
                             ["thread/read"] + (["thread/fork"] if scenario == "fork_same" else []))

    def test_v2_fork_freezes_history_before_submit_and_preserves_unknown(self):
        for scenario in ("fork_ok", "fork_read", "fork_empty", "fork_missing"):
            with self.subTest(scenario=scenario):
                start = len(self._read_records())
                cfg = self._v2_config(
                    scenario, session_op="fork", fork_source_thread_id="source",
                    effort="high", model="m", service_tier="priority", output_schema=self.schema,
                    disabled_plugin_ids=["off"], config_overrides={"key": True},
                    developer_instructions="rule", ephemeral=True,
                )
                captured = []
                def submit(tid, ids, send):
                    captured.append((tid, ids, [r["method"] for r in self._v2_rpcs(start)]))
                    send()
                result = asb.run_app_server_round(cfg, send_turn_start_under_lock=submit)
                self.assertTrue(result.ok, result.error_message)
                self.assertEqual(result.forked_from_thread_id, "source")
                self.assertEqual(result.forked_last_turn_id, "b")
                self.assertIsNone(result.round_token_usage)
                known = scenario in ("fork_ok", "fork_read")
                self.assertEqual(result.pre_submit_turn_ids, ["a", "b"] if known else None)
                expected = ["thread/read", "thread/fork", "thread/read"]
                self.assertEqual(captured, [("child", ("a", "b") if known else None,
                                             ["initialize", "initialized"] + expected)])
                rpcs = self._v2_rpcs(start)[2:]
                self.assertEqual([r["method"] for r in rpcs], expected + ["turn/start"])
                self.assertEqual(rpcs[0]["params"], {"threadId": "source", "includeTurns": True})
                fork = rpcs[1]["params"]
                self.assertEqual(fork["lastTurnId"], "b")
                self.assertEqual(fork["developerInstructions"], "rule")
                self.assertEqual(fork["config"], {"key": True})
                self.assertFalse(fork["ephemeral"])
                turn = rpcs[-1]["params"]
                self.assertEqual(turn["threadId"], "child")
                self.assertEqual(turn["sandboxPolicy"], {"type": "dangerFullAccess"})
                self.assertEqual(turn["disabledPluginIds"], ["off"])
                self.assertEqual(turn["outputSchema"], self.schema)
                self.assertEqual(turn["effort"], "high")
                self.assertEqual(turn["serviceTier"], "priority")
                if not known:
                    with mock.patch.object(asb, "AppServerClient") as factory:
                        factory.return_value.thread_read.return_value = {"thread": {
                            "id": "child", "status": {"type": "idle"},
                            "turns": [{"id": "a", "status": "completed", "items": []}],
                        }}
                        probe = asb.probe_unix_turn_status(
                            "unix:///tmp/test.sock", "child", submit_uncertain=True,
                            pre_submit_turn_ids=result.pre_submit_turn_ids,
                        )
                    self.assertFalse(probe["terminal"])
                    self.assertEqual(probe["reason"], "in_flight_submit_baseline_unknown")

    def test_happy_round_start_schema_plugins_images_and_stream(self) -> None:
        img_path = self.root / "shot.png"
        img_path.write_bytes(b"\x89PNG\r\n")

        seen_thread: List[Tuple[str, Optional[int], Optional[Path]]] = []
        seen_turn: List[str] = []
        seen_progress: List[Tuple[Optional[str], str, Optional[Dict[str, Any]]]] = []

        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-happy-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Implement feature X",
            mode="yolo",
            model="gpt-6.3-astra",
            effort="high",
            service_tier="default",
            images=(str(img_path),),
            output_schema=self.schema,
            disabled_plugin_ids=["plugin.noisy"],
            developer_instructions="Batch reads and avoid ad-hoc /tmp harnesses.",
            env=self._make_env("happy_full"),
        )
        res = asb.run_app_server_round(
            cfg,
            on_thread_started=lambda tid, pid, sp: seen_thread.append((tid, pid, sp)),
            on_turn_started=lambda turn_id: seen_turn.append(turn_id),
            on_progress=lambda tool, phase, usage: seen_progress.append((tool, phase, usage)),
        )

        self.assertEqual(res.turn_status, "completed")
        self.assertEqual(res.thread_id, "thr_mock_001")
        self.assertEqual(res.turn_id, "turn_mock_001")
        self.assertTrue(res.result_written)
        self.assertIsNotNone(res.result_file)
        assert res.result_file is not None
        self.assertTrue(res.result_file.is_file())
        parsed_res = json.loads(res.result_file.read_text(encoding="utf-8"))
        self.assertEqual(parsed_res["status"], "done")
        self.assertEqual(parsed_res["files_changed"], ["src/foo.py"])

        # Callbacks fired
        self.assertEqual(len(seen_thread), 1)
        self.assertEqual(seen_thread[0][0], "thr_mock_001")
        self.assertIsNotNone(seen_thread[0][1])
        self.assertEqual(seen_turn, ["turn_mock_001"])
        self.assertGreater(len(seen_progress), 0)

        # Control socket was cleaned up after round exit
        self.assertIsNotNone(res.control_socket_path)
        assert res.control_socket_path is not None
        self.assertFalse(res.control_socket_path.exists())

        # All phase timings populated
        for key in (
            "spawnedAt",
            "initializedAt",
            "threadReadyAt",
            "turnStartedAt",
            "firstEventAt",
            "turnCompletedAt",
            "processExitedAt",
        ):
            self.assertIsNotNone(res.timings.get(key), f"Missing timing key: {key}")

        # Verify protocol messages sent to mock server
        recs = self._read_records()
        startup = next(r for r in recs if r["kind"] == "startup")
        self.assertIsNone(startup["env_csrf"])
        self.assertIsNone(startup["env_agent"])
        self.assertEqual(startup["env_keep"], "kept-value")

        rpcs = [r for r in recs if r["kind"] == "rpc"]
        methods = [r["method"] for r in rpcs]
        self.assertEqual(
            methods[:5],
            ["initialize", "initialized", "thread/start", "turn/start"],
        )
        init_params = rpcs[0]["params"]
        self.assertEqual(init_params["clientInfo"]["name"], "agy2codex")
        self.assertTrue(init_params["capabilities"]["experimentalApi"])

        thread_params = rpcs[2]["params"]
        self.assertEqual(
            thread_params["developerInstructions"],
            "Batch reads and avoid ad-hoc /tmp harnesses.",
        )

        turn_params = rpcs[3]["params"]
        self.assertEqual(turn_params["outputSchema"], self.schema)
        self.assertEqual(turn_params["disabledPluginIds"], ["plugin.noisy"])
        self.assertEqual(turn_params["effort"], "high")
        self.assertEqual(turn_params["serviceTier"], "default")
        self.assertEqual(turn_params["sandboxPolicy"], {"type": "dangerFullAccess"})
        self.assertEqual(turn_params["input"][0], {"type": "text", "text": "Implement feature X"})
        self.assertEqual(turn_params["input"][1]["type"], "localImage")
        self.assertEqual(turn_params["input"][1]["path"], str(img_path))

        # Verify rich stream.jsonl events
        stream_events = [
            json.loads(ln)
            for ln in (self.job_dir / "stream.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        stream_types = [e["type"] for e in stream_events]
        for expected_type in (
            "thread.started",
            "turn.started",
            "turn.plan.updated",
            "item.started",
            "command.output_delta",
            "turn.diff.updated",
            "token_usage.updated",
            "agent_message.delta",
            "item.completed",
            "turn.completed",
        ):
            self.assertIn(expected_type, stream_types, f"Missing stream event: {expected_type}")
        self.assertIsNotNone(res.latest_diff)
        self.assertIn("+new", res.latest_diff or "")
        self.assertIsNotNone(res.latest_plan)
        self.assertEqual(res.token_usage["total"]["totalTokens"], 3000)

    def test_thread_resume_round_2(self) -> None:
        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-resume-01",
            job_dir=self.job_dir,
            round_num=2,
            cwd=str(self.root),
            prompt_text="Proceed with Option A",
            mode="workspace",
            thread_id="thr_existing_777",
            model="gpt-6.3-astra",
            env=self._make_env("resume"),
        )
        res = asb.run_app_server_round(cfg)
        self.assertEqual(res.turn_status, "completed")
        self.assertEqual(res.thread_id, "thr_existing_777")
        self.assertTrue(res.result_written)

        rpcs = [r for r in self._read_records() if r["kind"] == "rpc"]
        methods = [r["method"] for r in rpcs]
        self.assertEqual(methods[:4], ["initialize", "initialized", "thread/resume", "turn/start"])
        self.assertEqual(rpcs[2]["params"]["threadId"], "thr_existing_777")
        self.assertEqual(rpcs[2]["params"]["sandbox"], "workspace-write")
        self.assertEqual(rpcs[3]["params"]["sandboxPolicy"]["type"], "workspaceWrite")

    def test_live_steer_ping_stale_turn_and_no_active_turn(self) -> None:
        sock_ready = threading.Event()
        turn_ready = threading.Event()
        sock_holder: List[Path] = []
        result_holder: List[asb.AppServerRoundResult] = []

        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-steer-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Start task",
            env=self._make_env("steer_and_wait"),
        )

        def _runner() -> None:
            r = asb.run_app_server_round(
                cfg,
                on_thread_started=lambda _tid, _pid, sp: (
                    sock_holder.append(sp) if sp else None,
                    sock_ready.set(),
                ),
                on_turn_started=lambda _turn_id: turn_ready.set(),
            )
            result_holder.append(r)

        t = threading.Thread(target=_runner)
        t.start()

        self.assertTrue(sock_ready.wait(timeout=5.0))
        self.assertTrue(turn_ready.wait(timeout=5.0))
        sock_path = sock_holder[0]

        # Check 0600 permissions
        mode_bits = stat.S_IMODE(sock_path.stat().st_mode)
        self.assertEqual(mode_bits, 0o600)

        # 1. Ping
        ping_resp = asb.send_control_command(sock_path, {"cmd": "ping"})
        self.assertTrue(ping_resp["ok"])
        self.assertEqual(ping_resp["jobId"], "cdx-steer-01")
        self.assertEqual(ping_resp["threadId"], "thr_mock_001")
        self.assertEqual(ping_resp["activeTurnId"], "turn_mock_001")

        # 2. Stale expectedTurnId rejection
        stale_resp = asb.send_control_command(
            sock_path,
            {
                "cmd": "steer",
                "message": "wrong turn",
                "expectedTurnId": "turn_stale_999",
            },
        )
        self.assertFalse(stale_resp["ok"])
        self.assertIn("Stale expectedTurnId", stale_resp["error"])

        # 3. Valid live steer (uses activeTurnId automatically)
        ok_resp = asb.send_control_command(
            sock_path,
            {"cmd": "steer", "message": "Also update docs"},
        )
        self.assertTrue(ok_resp["ok"])
        self.assertEqual(ok_resp["turnId"], "turn_mock_001")

        t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(len(result_holder), 1)
        res = result_holder[0]
        self.assertEqual(res.turn_status, "completed")
        self.assertEqual(res.steer_count, 1)
        self.assertTrue(res.result_written)
        self.assertFalse(sock_path.exists())

        # Verify steer ack + rejection logged to stream.jsonl
        stream_events = [
            json.loads(ln)
            for ln in (self.job_dir / "stream.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        steer_events = [e for e in stream_events if e["type"] == "steer"]
        self.assertEqual(len(steer_events), 2)
        self.assertFalse(steer_events[0]["ok"])
        self.assertTrue(steer_events[1]["ok"])
        self.assertEqual(steer_events[1]["message"], "Also update docs")

    def test_control_server_steer_no_active_turn_rejection(self) -> None:
        # Exercise real run_app_server_round handler before turn/start has begun
        early_steer_replies: List[Dict[str, Any]] = []

        def _on_thread_started(_tid: str, _pid: Optional[int], sp: Optional[Path]) -> None:
            assert sp is not None
            early_steer_replies.append(
                asb.send_control_command(sp, {"cmd": "steer", "message": "too early"})
            )

        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-no-turn-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Normal task",
            env=self._make_env("happy_full"),
        )
        res = asb.run_app_server_round(cfg, on_thread_started=_on_thread_started)
        self.assertEqual(res.turn_status, "completed")
        self.assertEqual(len(early_steer_replies), 1)
        self.assertFalse(early_steer_replies[0]["ok"])
        self.assertIn("No active turn", early_steer_replies[0]["error"])

        # After round ends, control socket is unlinked and unreachable
        assert res.control_socket_path is not None
        with self.assertRaises(asb.AppServerTransportError):
            asb.send_control_command(res.control_socket_path, {"cmd": "ping"})

    def test_live_interrupt_produces_interrupted_and_no_result_file(self) -> None:
        sock_ready = threading.Event()
        turn_ready = threading.Event()
        sock_holder: List[Path] = []
        result_holder: List[asb.AppServerRoundResult] = []

        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-int-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Long running task",
            env=self._make_env("interrupt_me"),
        )

        def _runner() -> None:
            result_holder.append(
                asb.run_app_server_round(
                    cfg,
                    on_thread_started=lambda _tid, _pid, sp: (
                        sock_holder.append(sp) if sp else None,
                        sock_ready.set(),
                    ),
                    on_turn_started=lambda _turn_id: turn_ready.set(),
                )
            )

        t = threading.Thread(target=_runner)
        t.start()
        self.assertTrue(sock_ready.wait(timeout=5.0))
        self.assertTrue(turn_ready.wait(timeout=5.0))

        int_resp = asb.send_control_command(sock_holder[0], {"cmd": "interrupt"})
        self.assertTrue(int_resp["ok"])

        t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        res = result_holder[0]
        self.assertEqual(res.turn_status, "interrupted")
        self.assertFalse(res.result_written)
        assert res.result_file is not None
        self.assertFalse(res.result_file.exists())

    def test_approvals_and_request_user_input_never_hang(self) -> None:
        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-appr-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Do work that triggers approvals",
            mode="yolo",
            env=self._make_env("approvals_and_user_input"),
        )
        res = asb.run_app_server_round(cfg)
        self.assertEqual(res.turn_status, "completed")
        self.assertTrue(res.result_written)

        recs = self._read_records()
        replies = next(r for r in recs if r["kind"] == "server_request_replies")
        self.assertEqual(replies["r1"]["result"], {"decision": "accept"})
        self.assertEqual(replies["r2"]["result"], {"decision": "accept"})
        self.assertEqual(replies["r3"]["result"], {"decision": "approved"})
        self.assertEqual(replies["r4"]["result"], {"decision": "approved"})
        self.assertIn("q1", replies["r5"]["result"]["answers"])
        self.assertEqual(replies["r6"]["result"], {"action": "decline"})
        self.assertEqual(replies["r7"]["error"]["code"], -32601)
        self.assertEqual(
            replies["r8"]["result"],
            {
                "permissions": {
                    "network": {"enabled": True},
                    "fileSystem": {"write": ["/etc/hosts"]},
                },
                "scope": "turn",
            },
        )

    def test_approvals_in_workspace_mode_decline_and_grant_empty_permissions(self) -> None:
        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-appr-ws-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Do work that triggers approvals in workspace mode",
            mode="workspace",
            env=self._make_env("approvals_and_user_input"),
        )
        res = asb.run_app_server_round(cfg)
        self.assertEqual(res.turn_status, "completed")
        self.assertTrue(res.result_written)

        recs = self._read_records()
        replies = next(r for r in recs if r["kind"] == "server_request_replies")
        self.assertEqual(replies["r1"]["result"], {"decision": "decline"})
        self.assertEqual(replies["r2"]["result"], {"decision": "decline"})
        self.assertIn("denied", replies["r3"]["result"]["decision"])
        self.assertIn("denied", replies["r4"]["result"]["decision"])
        self.assertIn("q1", replies["r5"]["result"]["answers"])
        self.assertEqual(replies["r6"]["result"], {"action": "decline"})
        self.assertEqual(replies["r7"]["error"]["code"], -32601)
        self.assertEqual(
            replies["r8"]["result"],
            {"permissions": {}, "scope": "turn"},
        )

    def test_approvals_in_readonly_mode_decline_and_grant_empty_permissions(self) -> None:
        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-appr-ro-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Read-only audit that triggers approvals",
            mode="readonly",
            env=self._make_env("approvals_and_user_input"),
        )
        res = asb.run_app_server_round(cfg)
        self.assertEqual(res.turn_status, "completed")
        self.assertTrue(res.result_written)

        recs = self._read_records()
        thread_start_req = next(
            r for r in recs if r.get("kind") == "rpc" and r.get("method") == "thread/start"
        )
        self.assertEqual(thread_start_req["params"]["sandbox"], "read-only")
        self.assertEqual(thread_start_req["params"]["approvalPolicy"], "never")

        turn_start_req = next(
            r for r in recs if r.get("kind") == "rpc" and r.get("method") == "turn/start"
        )
        self.assertEqual(turn_start_req["params"]["sandboxPolicy"], {"type": "readOnly"})
        self.assertEqual(turn_start_req["params"]["approvalPolicy"], "never")

        replies = next(r for r in recs if r["kind"] == "server_request_replies")
        self.assertEqual(replies["r1"]["result"], {"decision": "decline"})
        self.assertEqual(replies["r2"]["result"], {"decision": "decline"})
        self.assertIn("denied", replies["r3"]["result"]["decision"])
        self.assertIn("denied", replies["r4"]["result"]["decision"])
        self.assertIn("q1", replies["r5"]["result"]["answers"])
        self.assertEqual(replies["r6"]["result"], {"action": "decline"})
        self.assertEqual(replies["r7"]["error"]["code"], -32601)
        self.assertEqual(
            replies["r8"]["result"],
            {"permissions": {}, "scope": "turn"},
        )

    def test_crash_after_complete_exit_42_fails_and_no_result_file(self) -> None:
        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-crash-after-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Complete then crash 42",
            env=self._make_env("crash_after_complete"),
        )
        res = asb.run_app_server_round(cfg)
        self.assertEqual(res.turn_status, "failed")
        self.assertFalse(res.ok)
        self.assertEqual(res.exit_code, 42)
        self.assertFalse(res.result_written)
        assert res.result_file is not None
        self.assertFalse(res.result_file.exists())
        self.assertIn("42", res.error_message or "")
        self.assertEqual(res.phase, "failed")

    def test_delayed_exit_stays_in_finalizing_until_exit_zero(self) -> None:
        seen_phases: List[str] = []
        progress_lock = threading.Lock()
        finalizing_seen = threading.Event()
        result_file_existed_during_finalizing: List[bool] = []
        ping_phase_during_finalizing: List[Optional[str]] = []
        sock_holder: List[Path] = []
        result_file = self.job_dir / "round-1-result.json"

        def _on_progress(_tool: Optional[str], phase: str, _usage: Optional[Dict[str, Any]]) -> None:
            with progress_lock:
                seen_phases.append(phase)
                if phase == "finalizing" and not finalizing_seen.is_set():
                    finalizing_seen.set()
                    result_file_existed_during_finalizing.append(result_file.exists())
                    if sock_holder:
                        try:
                            pr = asb.send_control_command(sock_holder[0], {"cmd": "ping"}, timeout=1.0)
                            ping_phase_during_finalizing.append(pr.get("phase"))
                        except Exception:
                            pass

        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-delay-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Delayed exit test",
            run_id="run-delay-1",
            close_grace_timeout=3.0,
            env=self._make_env("delayed_exit_after_complete"),
        )
        res = asb.run_app_server_round(
            cfg,
            on_thread_started=lambda _tid, _pid, sp: sock_holder.append(sp) if sp else None,
            on_progress=_on_progress,
        )
        self.assertTrue(finalizing_seen.is_set())
        self.assertEqual(result_file_existed_during_finalizing, [False])
        self.assertEqual(ping_phase_during_finalizing, ["finalizing"])
        self.assertIn("finalizing", seen_phases)
        self.assertEqual(seen_phases[-1], "completed")
        self.assertTrue(res.ok)
        self.assertEqual(res.exit_code, 0)
        self.assertTrue(res.result_written)
        self.assertTrue(result_file.is_file())
        self.assertEqual(res.phase, "completed")

    def test_integration_empty_turn_completed_fails_without_result_file(self) -> None:
        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-empty-turn-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Empty turn completed",
            env=self._make_env("empty_turn_completed"),
        )
        res = asb.run_app_server_round(cfg)
        self.assertEqual(res.turn_status, "failed")
        self.assertFalse(res.ok)
        self.assertTrue(res.protocol_error)
        self.assertFalse(res.turn_confirmed_terminal)
        self.assertFalse(res.result_written)
        assert res.result_file is not None
        self.assertFalse(res.result_file.exists())
        self.assertIn("Malformed turn/completed", res.error_message or "")

    def test_approvals_isolate_foreign_thread_and_foreign_turn_in_yolo_mode(self) -> None:
        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-foreign-appr-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Isolate foreign approvals",
            mode="yolo",
            env=self._make_env("foreign_approvals"),
        )
        res = asb.run_app_server_round(cfg)
        self.assertEqual(res.turn_status, "completed")
        self.assertTrue(res.ok)
        self.assertTrue(res.result_written)

        recs = self._read_records()
        replies = next(r for r in recs if r["kind"] == "foreign_approval_replies")
        self.assertEqual(replies["f_cmd"]["result"], {"decision": "decline"})
        self.assertEqual(replies["f_fc"]["result"], {"decision": "decline"})
        self.assertEqual(replies["f_perm"]["result"], {"permissions": {}, "scope": "turn"})
        self.assertEqual(replies["f_turn"]["result"], {"decision": "decline"})
        self.assertEqual(replies["missing_turn"]["result"], {"decision": "decline"})
        self.assertIn("denied", replies["f_v1_exec"]["result"]["decision"])
        self.assertIn("denied", replies["u_v1_patch"]["result"]["decision"])
        # Matching own thread/turn approvals are still accepted in yolo mode
        self.assertEqual(replies["own_cmd"]["result"], {"decision": "accept"})
        self.assertEqual(replies["own_v1"]["result"], {"decision": "approved"})

    def test_stdio_close_drains_large_trailing_stdout_after_stdin_eof_without_kill(self) -> None:
        seen_sock_stats: List[Tuple[Path, Optional[Dict[str, int]]]] = []
        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-burst-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Emit >160KB trailing stdout after stdin EOF",
            close_grace_timeout=3.0,
            env=self._make_env("trailing_stdout_burst_on_eof"),
        )
        res = asb.run_app_server_round(
            cfg,
            on_control_socket_started=lambda sp, st: seen_sock_stats.append((sp, st)),
        )
        self.assertEqual(res.turn_status, "completed")
        self.assertTrue(res.ok)
        self.assertEqual(res.exit_code, 0)
        self.assertTrue(res.result_written)
        self.assertEqual(res.phase, "completed")
        # Also verify control_socket_stat callback + result attribute were populated
        self.assertEqual(len(seen_sock_stats), 1)
        self.assertIsInstance(seen_sock_stats[0][1], dict)
        self.assertIsNotNone(res.control_socket_stat)
        assert res.control_socket_stat is not None
        self.assertIn("dev", res.control_socket_stat)
        self.assertIn("ino", res.control_socket_stat)

    def test_integration_foreign_turn_final_answer_not_leaked(self) -> None:
        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-foreign-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Must not leak turn B",
            env=self._make_env("foreign_turn_leak"),
        )
        res = asb.run_app_server_round(cfg)
        self.assertEqual(res.turn_status, "completed")
        self.assertIsNone(res.final_message)
        self.assertFalse(res.result_written)
        assert res.result_file is not None
        self.assertFalse(res.result_file.exists())

    def test_disabled_plugin_ids_tristate_none_vs_empty_list_vs_blank(self) -> None:
        # 1. None -> omits disabledPluginIds key completely
        cfg_none = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-plug-none",
            job_dir=self.job_dir / "none",
            round_num=1,
            cwd=str(self.root),
            prompt_text="Preserve plugins",
            disabled_plugin_ids=None,
            env=self._make_env("happy_full"),
        )
        res_none = asb.run_app_server_round(cfg_none)
        self.assertTrue(res_none.ok)
        rpcs = [r for r in self._read_records() if r["kind"] == "rpc" and r["method"] == "turn/start"]
        self.assertNotIn("disabledPluginIds", rpcs[-1]["params"])

        # 2. [] -> explicitly sends "disabledPluginIds": [] to clear list
        self.record_file.unlink()
        cfg_clear = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-plug-clear",
            job_dir=self.job_dir / "clear",
            round_num=2,
            cwd=str(self.root),
            prompt_text="Clear plugins",
            disabled_plugin_ids=[],
            env=self._make_env("happy_full"),
        )
        res_clear = asb.run_app_server_round(cfg_clear)
        self.assertTrue(res_clear.ok)
        rpcs_clear = [r for r in self._read_records() if r["kind"] == "rpc" and r["method"] == "turn/start"]
        self.assertIn("disabledPluginIds", rpcs_clear[-1]["params"])
        self.assertEqual(rpcs_clear[-1]["params"]["disabledPluginIds"], [])

        # 3. Blank plugin ID -> ValueError
        cfg_blank = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-plug-blank",
            job_dir=self.job_dir / "blank",
            round_num=3,
            cwd=str(self.root),
            prompt_text="Bad plugins",
            disabled_plugin_ids=["valid.id", "   "],
            env=self._make_env("happy_full"),
        )
        with self.assertRaises(ValueError):
            asb.run_app_server_round(cfg_blank)

    def test_interrupt_rpc_failure_returns_ok_false_and_honest_terminal_flag(self) -> None:
        # 1. Server returns JSON-RPC error on turn/interrupt -> IPC MUST return ok=False
        sock_ready = threading.Event()
        turn_ready = threading.Event()
        sock_holder: List[Path] = []
        result_holder: List[asb.AppServerRoundResult] = []

        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id=f"cdx-interr-01-{uuid.uuid4().hex[:8]}",
            job_dir=self.job_dir / "interr",
            round_num=1,
            cwd=str(self.root),
            prompt_text="Interrupt fails",
            run_id="run-interr-1",
            turn_timeout=0.6,
            env=self._make_env("interrupt_rpc_error"),
        )
        t = threading.Thread(
            target=lambda: result_holder.append(
                asb.run_app_server_round(
                    cfg,
                    on_thread_started=lambda _tid, _pid, sp: (
                        sock_holder.append(sp) if sp else None,
                        sock_ready.set(),
                    ),
                    on_turn_started=lambda _tid: turn_ready.set(),
                )
            )
        )
        t.start()
        self.assertTrue(sock_ready.wait(timeout=5.0))
        self.assertTrue(turn_ready.wait(timeout=5.0))

        # Wrong runId rejected first
        bad_run = asb.send_control_command(
            sock_holder[0], {"cmd": "interrupt", "runId": "run-wrong"}
        )
        self.assertFalse(bad_run["ok"])
        self.assertEqual(bad_run["code"], "stale_run_id")

        # Wrong expectedTurnId rejected locally before RPC
        bad_turn = asb.send_control_command(
            sock_holder[0],
            {"cmd": "interrupt", "runId": "run-interr-1", "expectedTurnId": "turn_wrong"},
        )
        self.assertFalse(bad_turn["ok"])
        self.assertEqual(bad_turn["code"], "stale_turn_id")

        # Valid interrupt hits server RPC error -> ok MUST be False!
        err_resp = asb.send_control_command(
            sock_holder[0],
            {"cmd": "interrupt", "runId": "run-interr-1", "expectedTurnId": "turn_mock_001"},
        )
        self.assertFalse(err_resp["ok"])
        self.assertFalse(err_resp["interrupted"])
        self.assertFalse(err_resp["terminal"])
        self.assertIn("Remote daemon failed to interrupt", err_resp["error"])

        t.join(timeout=5.0)
        self.assertFalse(t.is_alive())

        # 2. Server accepts turn/interrupt but does not reach terminal state quickly
        sock_ready2 = threading.Event()
        turn_ready2 = threading.Event()
        sock_holder2: List[Path] = []
        cfg2 = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id=f"cdx-inthang-01-{uuid.uuid4().hex[:8]}",
            job_dir=self.job_dir / "inthang",
            round_num=1,
            cwd=str(self.root),
            prompt_text="Interrupt hangs",
            run_id="run-inthang-1",
            turn_timeout=0.7,
            env=self._make_env("interrupt_hangs"),
        )
        t2 = threading.Thread(
            target=lambda: asb.run_app_server_round(
                cfg2,
                on_thread_started=lambda _tid, _pid, sp: (
                    sock_holder2.append(sp) if sp else None,
                    sock_ready2.set(),
                ),
                on_turn_started=lambda _tid: turn_ready2.set(),
            )
        )
        t2.start()
        self.assertTrue(sock_ready2.wait(timeout=5.0))
        self.assertTrue(turn_ready2.wait(timeout=5.0))

        non_term = asb.send_control_command(
            sock_holder2[0],
            {
                "cmd": "interrupt",
                "runId": "run-inthang-1",
                "waitTimeout": 0.15,
                "requireTerminal": True,
            },
        )
        self.assertFalse(non_term["ok"])
        self.assertTrue(non_term["interrupted"])
        self.assertFalse(non_term["terminal"])
        t2.join(timeout=5.0)
        self.assertFalse(t2.is_alive())

    def test_large_payload_full_write_not_truncated(self) -> None:
        blob = "A" * (300 * 1024)  # 300 KB > 64 KB pipe buffer
        with asb.AppServerClient(
            codex_bin=str(self.mock_bin),
            listen_url="stdio://",
            cwd=str(self.root),
            env=self._make_env("happy_full"),
        ) as client:
            client.initialize()
            resp = client.request("echo/large", {"blob": blob}, timeout=10.0)
            self.assertEqual(resp, {"length": len(blob)})

    def test_blocked_write_respects_timeout_and_close_does_not_deadlock(self) -> None:
        huge_blob = "X" * (512 * 1024)  # 512 KB >> pipe buffer

        # 1. Single end-to-end deadline triggers AppServerTimeoutError when peer stops reading
        with asb.AppServerClient(
            codex_bin=str(self.mock_bin),
            listen_url="stdio://",
            cwd=str(self.root),
            env=self._make_env("stop_reading_after_init"),
        ) as client:
            client.initialize(timeout=5.0)
            time.sleep(0.05)  # let mock enter sleep on initialized
            t0 = time.monotonic()
            with self.assertRaises(asb.AppServerTimeoutError):
                client.request("echo/large", {"blob": huge_blob}, timeout=0.3)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.0)

        # 2. close() aborts a concurrently blocked write without deadlocking on _write_lock
        client2 = asb.AppServerClient(
            codex_bin=str(self.mock_bin),
            listen_url="stdio://",
            cwd=str(self.root),
            env=self._make_env("stop_reading_after_init"),
        )
        client2.initialize(timeout=5.0)
        time.sleep(0.05)
        write_errors: List[Exception] = []

        def _writer() -> None:
            try:
                client2.request("echo/large", {"blob": huge_blob}, timeout=10.0)
            except Exception as exc:
                write_errors.append(exc)

        wt = threading.Thread(target=_writer)
        wt.start()
        time.sleep(0.1)
        t_close_start = time.monotonic()
        client2.close(terminate_timeout=0.3)
        close_elapsed = time.monotonic() - t_close_start
        wt.join(timeout=2.0)
        self.assertFalse(wt.is_alive())
        self.assertLess(close_elapsed, 3.0)
        self.assertEqual(len(write_errors), 1)
        self.assertIsInstance(write_errors[0], asb.AppServerTransportError)

    def test_disk_full_log_write_does_not_hang_completion(self) -> None:
        class _EnospcFile:
            def write(self, _data: str) -> int:
                raise OSError(errno.ENOSPC, "No space left on device")

            def flush(self) -> None:
                raise OSError(errno.ENOSPC, "No space left on device")

            def close(self) -> None:
                pass

        orig_open_append = asb.NotificationNormalizer._open_append

        def _failing_open(self_norm: asb.NotificationNormalizer, path: Optional[Path]) -> Any:
            if path is not None:
                return _EnospcFile()
            return orig_open_append(self_norm, path)

        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-enospc-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Disk full during log write",
            turn_timeout=5.0,
            env=self._make_env("happy_full"),
        )
        with mock.patch.object(asb.NotificationNormalizer, "_open_append", _failing_open):
            res = asb.run_app_server_round(cfg)

        self.assertEqual(res.turn_status, "completed")
        self.assertTrue(res.ok)
        self.assertTrue(res.result_written)
        self.assertGreater(len(res.io_errors), 0)

    def test_fatal_notification_callback_error_wakes_and_fails_cleanly(self) -> None:
        orig_handle = asb.NotificationNormalizer.handle_notification

        def _exploding_handle(self_norm: asb.NotificationNormalizer, method: str, params: Any) -> Any:
            if method == "turn/completed":
                raise RuntimeError("simulated fatal callback boom")
            return orig_handle(self_norm, method, params)

        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-cbboom-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Callback explodes",
            turn_timeout=10.0,
            env=self._make_env("happy_full"),
        )
        t0 = time.monotonic()
        with mock.patch.object(
            asb.NotificationNormalizer, "handle_notification", _exploding_handle
        ):
            res = asb.run_app_server_round(cfg)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 4.0)
        self.assertEqual(res.turn_status, "failed")
        self.assertFalse(res.ok)
        self.assertFalse(res.result_written)
        self.assertIn("simulated fatal callback boom", res.error_message or "")

    def test_thread_resume_and_turn_steer_strict_response_validation(self) -> None:
        # 1. thread/resume returning {} MUST raise AppServerError
        with asb.AppServerClient(
            codex_bin=str(self.mock_bin),
            listen_url="stdio://",
            cwd=str(self.root),
            env=self._make_env("resume_empty_resp"),
        ) as client:
            client.initialize()
            with self.assertRaises(asb.AppServerError):
                client.thread_resume("thr_expected_1")

        # 2. thread/resume returning mismatched thread.id MUST raise AppServerError
        with asb.AppServerClient(
            codex_bin=str(self.mock_bin),
            listen_url="stdio://",
            cwd=str(self.root),
            env=self._make_env("resume_mismatch_resp"),
        ) as client:
            client.initialize()
            with self.assertRaises(asb.AppServerError):
                client.thread_resume("thr_expected_1")

        # 3. turn/steer returning {} MUST raise AppServerError
        with asb.AppServerClient(
            codex_bin=str(self.mock_bin),
            listen_url="stdio://",
            cwd=str(self.root),
            env=self._make_env("steer_empty_resp"),
        ) as client:
            client.initialize()
            with self.assertRaises(asb.AppServerError):
                client.turn_steer("thr_1", "turn_1", asb.build_user_input("go"))

        # 4. turn/steer returning mismatched turnId MUST raise AppServerError
        with asb.AppServerClient(
            codex_bin=str(self.mock_bin),
            listen_url="stdio://",
            cwd=str(self.root),
            env=self._make_env("steer_mismatch_resp"),
        ) as client:
            client.initialize()
            with self.assertRaises(asb.AppServerError):
                client.turn_steer("thr_1", "turn_1", asb.build_user_input("go"))

    def test_failed_turn_error_handling(self) -> None:
        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-fail-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Trigger failure",
            env=self._make_env("turn_failed"),
        )
        res = asb.run_app_server_round(cfg)
        self.assertEqual(res.turn_status, "failed")
        self.assertFalse(res.result_written)
        assert res.result_file is not None
        self.assertFalse(res.result_file.exists())
        self.assertIn("Model quota exceeded", res.error_message or "")

    def test_server_crash_mid_turn_handled_cleanly(self) -> None:
        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-crash-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Trigger crash",
            env=self._make_env("server_crash"),
        )
        res = asb.run_app_server_round(cfg)
        self.assertEqual(res.turn_status, "failed")
        self.assertFalse(res.result_written)
        self.assertEqual(res.exit_code, 42)
        self.assertIn("exited unexpectedly", (res.error_message or "").lower())

    def test_external_stop_interrupts_gracefully(self) -> None:
        stopped_flag = threading.Event()
        turn_ready = threading.Event()
        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id="cdx-extstop-01",
            job_dir=self.job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Will be taken over externally",
            poll_interval=0.05,
            env=self._make_env("external_stop"),
        )

        def _flip_stop() -> None:
            if turn_ready.wait(timeout=5.0):
                time.sleep(0.05)
                stopped_flag.set()

        t = threading.Thread(target=_flip_stop, daemon=True)
        t.start()
        res = asb.run_app_server_round(
            cfg,
            on_turn_started=lambda _tid: turn_ready.set(),
            is_externally_stopped=stopped_flag.is_set,
        )
        self.assertIn(res.turn_status, ("interrupted", "stopped"))
        self.assertFalse(res.result_written)

    def test_model_list_pagination_and_long_control_socket_path(self) -> None:
        # 1. Test AppServerClient.model_list pagination directly
        with asb.AppServerClient(
            codex_bin=str(self.mock_bin),
            listen_url="stdio://",
            cwd=str(self.root),
            env=self._make_env("happy_full"),
        ) as client:
            init_resp = client.initialize()
            self.assertEqual(init_resp["platformOs"], "macos")
            models = client.model_list()
            self.assertEqual([m["id"] for m in models], ["gpt-6.3-astra", "gpt-6.2-sol"])

        # 2. Test long job_dir > 96 bytes actually binds in /tmp and unlinks on exit
        deep_dir = self.root / ("nested-segment-" * 7) / "job"
        deep_dir.mkdir(parents=True, exist_ok=True)
        self.assertGreater(len(str(deep_dir / "control.sock").encode("utf-8")), 96)

        cfg = asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id=f"cdx-longpath-{uuid.uuid4().hex[:8]}",
            job_dir=deep_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Test long socket fallback",
            env=self._make_env("happy_full"),
        )
        seen_sock: List[Path] = []
        res = asb.run_app_server_round(
            cfg,
            on_thread_started=lambda _tid, _pid, sp: seen_sock.append(sp) if sp else None,
        )
        self.assertEqual(res.turn_status, "completed")
        self.assertEqual(len(seen_sock), 1)
        self.assertTrue(str(seen_sock[0]).startswith("/tmp/agy2codex-ctl-"))
        self.assertFalse(seen_sock[0].exists())


class TestUnixDaemonTransport(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        # Keep unix socket path short for macOS 104-byte limit
        self.sock_path = Path(
            f"/tmp/agy2codex-test-daemon-{os.getpid()}-{int(time.time() * 1000) % 100000}.sock"
        )
        self.server = _MockUnixAppServer(self.sock_path)
        self.server.start()

    def tearDown(self) -> None:
        self.server.stop()
        self.tmp.cleanup()

    def test_unix_transport_client_and_round_runner(self) -> None:
        listen_url = f"unix://{self.sock_path}"
        with asb.AppServerClient(listen_url=listen_url) as client:
            self.assertIsNone(client.pid)
            init_resp = client.initialize()
            self.assertEqual(init_resp["userAgent"], "codex-unix-mock/0.177.4")
            models = client.model_list()
            self.assertEqual(len(models), 1)
            self.assertEqual(models[0]["id"], "gpt-6.3-astra")

        job_dir = self.root / "unix-job"
        cfg = asb.AppServerRoundConfig(
            codex_bin=None,
            job_id="cdx-unix-01",
            job_dir=job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="Run over unix daemon",
            listen_url=listen_url,
        )
        res = asb.run_app_server_round(cfg)
        self.assertEqual(res.turn_status, "completed")
        self.assertTrue(res.ok)
        self.assertIsNone(res.exit_code)
        self.assertEqual(res.thread_id, "thr_unix_999")
        self.assertEqual(res.turn_id, "turn_unix_001")
        self.assertTrue(res.result_written)
        self.assertTrue(res.turn_confirmed_terminal)
        assert res.result_file is not None
        parsed = json.loads(res.result_file.read_text(encoding="utf-8"))
        self.assertEqual(parsed["summary"], "Completed via unix daemon")

    def test_probe_unix_turn_status_active_completed_and_unreachable(self) -> None:
        listen_url = f"unix://{self.sock_path}"
        self.server.threads["thr_active"] = {
            "id": "thr_active",
            "status": {"type": "active", "activeFlags": []},
            "turns": [{"id": "turn_1", "items": [], "status": "inProgress"}],
        }
        self.server.threads["thr_done"] = {
            "id": "thr_done",
            "status": {"type": "idle"},
            "turns": [
                {"id": "turn_1", "items": [], "status": "completed"},
                {"id": "turn_2", "items": [], "status": "interrupted"},
            ],
        }

        # Active in-progress turn -> NOT terminal
        st_active = asb.probe_unix_turn_status(
            listen_url, "thr_active", "turn_1", timeout=3.0
        )
        self.assertTrue(st_active["ok"])
        self.assertTrue(st_active["reachable"])
        self.assertTrue(st_active["turnFound"])
        self.assertTrue(st_active["active"])
        self.assertFalse(st_active["terminal"])
        self.assertEqual(st_active["turnStatus"], "inProgress")

        # Completed turn -> terminal
        st_done = asb.probe_unix_turn_status(
            listen_url, "thr_done", "turn_1", timeout=3.0
        )
        self.assertTrue(st_done["ok"])
        self.assertTrue(st_done["turnFound"])
        self.assertFalse(st_done["active"])
        self.assertTrue(st_done["terminal"])
        self.assertEqual(st_done["turnStatus"], "completed")

        # Interrupted turn -> terminal
        st_int = asb.probe_unix_turn_status(
            listen_url, "thr_done", "turn_2", timeout=3.0
        )
        self.assertTrue(st_int["ok"])
        self.assertTrue(st_int["terminal"])
        self.assertEqual(st_int["turnStatus"], "interrupted")

        # Missing thread -> reachable=True, ok=False, terminal=False
        st_missing = asb.probe_unix_turn_status(
            listen_url, "thr_nonexistent", "turn_1", timeout=3.0
        )
        self.assertFalse(st_missing["ok"])
        self.assertTrue(st_missing["reachable"])
        self.assertFalse(st_missing["terminal"])

        # Unreachable socket -> reachable=False, ok=False, terminal=False
        st_unreach = asb.probe_unix_turn_status(
            "unix:///tmp/agy2codex-definitely-does-not-exist.sock",
            "thr_active",
            "turn_1",
            timeout=1.0,
        )
        self.assertFalse(st_unreach["ok"])
        self.assertFalse(st_unreach["reachable"])
        self.assertFalse(st_unreach["terminal"])

    def test_unix_lost_turn_start_response_and_on_turn_submitting(self) -> None:
        listen_url = f"unix://{self.sock_path}"

        # 1. If on_turn_submitting raises, abort BEFORE sending turn/start with turn_confirmed_terminal=True
        def _fail_submitting(_tid: str) -> None:
            raise RuntimeError("failed persisting pending state")

        cfg_abort = asb.AppServerRoundConfig(
            codex_bin=None,
            job_id="cdx-unix-abort-01",
            job_dir=self.root / "unix-abort",
            round_num=1,
            cwd=str(self.root),
            prompt_text="Should abort before turn/start",
            listen_url=listen_url,
        )
        res_abort = asb.run_app_server_round(cfg_abort, on_turn_submitting=_fail_submitting)
        self.assertEqual(res_abort.turn_status, "failed")
        self.assertTrue(res_abort.turn_confirmed_terminal)
        self.assertIsNone(res_abort.turn_id)
        self.assertNotIn("turn/start", [r["method"] for r in self.server.records])

        # 2. Lost turn/start response (daemon accepts turn/start then disconnects) -> turn_confirmed_terminal=False!
        submitting_tids: List[str] = []
        self.server.records.clear()
        self.server.drop_on_turn_start = True
        try:
            cfg_drop = asb.AppServerRoundConfig(
                codex_bin=None,
                job_id="cdx-unix-drop-01",
                job_dir=self.root / "unix-drop",
                round_num=1,
                cwd=str(self.root),
                prompt_text="Daemon drops after accepting turn/start",
                listen_url=listen_url,
            )
            res_drop = asb.run_app_server_round(
                cfg_drop,
                on_turn_submitting=lambda tid: submitting_tids.append(tid),
            )
        finally:
            self.server.drop_on_turn_start = False

        self.assertEqual(submitting_tids, ["thr_unix_999"])
        self.assertEqual(res_drop.turn_status, "failed")
        self.assertEqual(res_drop.thread_id, "thr_unix_999")
        self.assertIsNone(res_drop.turn_id)
        self.assertFalse(res_drop.turn_confirmed_terminal)

        # Subsequent probe with turn_id=None MUST see the active turn and return terminal=False!
        probe_after = asb.probe_unix_turn_status(listen_url, "thr_unix_999", turn_id=None)
        self.assertTrue(probe_after["ok"])
        self.assertTrue(probe_after["active"])
        self.assertFalse(probe_after["terminal"])

        # 3. Explicit JSON-RPC error rejecting turn/start -> turn_confirmed_terminal=True!
        self.server.reject_turn_start_rpc_error = True
        try:
            cfg_rpc_err = asb.AppServerRoundConfig(
                codex_bin=None,
                job_id="cdx-unix-rpcerr-01",
                job_dir=self.root / "unix-rpcerr",
                round_num=1,
                cwd=str(self.root),
                prompt_text="Daemon rejects turn/start cleanly",
                listen_url=listen_url,
            )
            res_rpc_err = asb.run_app_server_round(cfg_rpc_err)
        finally:
            self.server.reject_turn_start_rpc_error = False

        self.assertEqual(res_rpc_err.turn_status, "failed")
        self.assertTrue(res_rpc_err.turn_confirmed_terminal)

    def test_probe_unix_turn_status_unknown_turn_id_and_stale_turn_protection(self) -> None:
        listen_url = f"unix://{self.sock_path}"
        self.server.threads["thr_active_no_turns"] = {
            "id": "thr_active_no_turns",
            "status": {"type": "active", "activeFlags": []},
            "turns": [],
        }
        self.server.threads["thr_idle_with_inprogress"] = {
            "id": "thr_idle_with_inprogress",
            "status": {"type": "idle"},
            "turns": [
                {"id": "turn_old", "items": [], "status": "completed"},
                {"id": "turn_new", "items": [], "status": "inProgress"},
            ],
        }
        self.server.threads["thr_active_old_done_new_running"] = {
            "id": "thr_active_old_done_new_running",
            "status": {"type": "active", "activeFlags": []},
            "turns": [
                {"id": "turn_old", "items": [], "status": "completed"},
                {"id": "turn_new", "items": [], "status": "inProgress"},
            ],
        }
        self.server.threads["thr_idle_nonterminal"] = {
            "id": "thr_idle_nonterminal",
            "status": {"type": "idle"},
            "turns": [
                {"id": "turn_old", "items": [], "status": "completed"},
                {"id": "turn_pending", "items": [], "status": "pending"},
            ],
        }
        self.server.threads["thr_idle_all_done"] = {
            "id": "thr_idle_all_done",
            "status": {"type": "idle"},
            "turns": [
                {"id": "turn_1", "items": [], "status": "completed"},
                {"id": "turn_2", "items": [], "status": "failed"},
            ],
        }
        self.server.threads["thr_missing_status"] = {
            "id": "thr_missing_status",
            "turns": [{"id": "turn_1", "items": [], "status": "completed"}],
        }
        self.server.threads["thr_unrecognized_status"] = {
            "id": "thr_unrecognized_status",
            "status": {"type": "futureUnknownState"},
            "turns": [{"id": "turn_1", "items": [], "status": "completed"}],
        }

        # turn_id=None on active thread -> active=True, terminal=False
        p1 = asb.probe_unix_turn_status(listen_url, "thr_active_no_turns", turn_id=None)
        self.assertTrue(p1["ok"])
        self.assertTrue(p1["active"])
        self.assertFalse(p1["terminal"])

        # turn_id=None on idle thread with an inProgress turn -> active=True, terminal=False
        p2 = asb.probe_unix_turn_status(listen_url, "thr_idle_with_inprogress", turn_id=None)
        self.assertTrue(p2["ok"])
        self.assertTrue(p2["active"])
        self.assertFalse(p2["terminal"])

        # Stale turn_id="turn_old" (completed) while turn_new is inProgress -> active=True, terminal=False!
        p3 = asb.probe_unix_turn_status(
            listen_url, "thr_active_old_done_new_running", turn_id="turn_old"
        )
        self.assertTrue(p3["ok"])
        self.assertTrue(p3["active"])
        self.assertFalse(p3["terminal"])

        p3_idle = asb.probe_unix_turn_status(
            listen_url, "thr_idle_with_inprogress", turn_id="turn_old"
        )
        self.assertTrue(p3_idle["ok"])
        self.assertTrue(p3_idle["active"])
        self.assertFalse(p3_idle["terminal"])

        # Non-terminal turn status ("pending") -> active=True, terminal=False
        p4 = asb.probe_unix_turn_status(listen_url, "thr_idle_nonterminal", turn_id=None)
        self.assertTrue(p4["ok"])
        self.assertTrue(p4["active"])
        self.assertFalse(p4["terminal"])

        # Unambiguously idle thread with zero in-progress/non-terminal turns -> terminal=True
        p5 = asb.probe_unix_turn_status(listen_url, "thr_idle_all_done", turn_id=None)
        self.assertTrue(p5["ok"])
        self.assertFalse(p5["active"])
        self.assertTrue(p5["terminal"])

        # Missing thread.status -> invalid_thread_schema, ok=False, protocolError=True, terminal=False
        p6 = asb.probe_unix_turn_status(listen_url, "thr_missing_status", turn_id=None)
        self.assertFalse(p6["ok"])
        self.assertTrue(p6["protocolError"])
        self.assertEqual(p6["error"], "invalid_thread_schema")
        self.assertFalse(p6["terminal"])

        # Unrecognized thread.status -> invalid_thread_schema, protocolError=True, terminal=False
        p7 = asb.probe_unix_turn_status(listen_url, "thr_unrecognized_status", turn_id=None)
        self.assertFalse(p7["ok"])
        self.assertTrue(p7["protocolError"])
        self.assertEqual(p7["error"], "invalid_thread_schema")
        self.assertIsNone(p7["active"])
        self.assertFalse(p7["terminal"])
        p7_known = asb.probe_unix_turn_status(listen_url, "thr_unrecognized_status", turn_id="turn_1")
        self.assertFalse(p7_known["ok"])
        self.assertTrue(p7_known["protocolError"])
        self.assertEqual(p7_known["error"], "invalid_thread_schema")
        self.assertFalse(p7_known["terminal"])

    def test_probe_unix_turn_status_strict_v2_schema_turns_and_items(self) -> None:
        listen_url = f"unix://{self.sock_path}"
        # 1. Idle thread missing `turns` array -> MUST NOT prove terminal=True!
        self.server.threads["thr_missing_turns"] = {
            "id": "thr_missing_turns",
            "status": {"type": "idle"},
        }
        p_miss_turns = asb.probe_unix_turn_status(
            listen_url, "thr_missing_turns", turn_id=None
        )
        self.assertFalse(p_miss_turns["ok"])
        self.assertTrue(p_miss_turns["reachable"])
        self.assertTrue(p_miss_turns["protocolError"])
        self.assertEqual(p_miss_turns["error"], "invalid_thread_schema")
        self.assertFalse(p_miss_turns["terminal"])

        # 2. Non-list `turns` -> invalid_thread_schema
        self.server.threads["thr_bad_turns_type"] = {
            "id": "thr_bad_turns_type",
            "status": {"type": "idle"},
            "turns": {"id": "turn_1"},
        }
        p_bad_turns = asb.probe_unix_turn_status(
            listen_url, "thr_bad_turns_type", turn_id=None
        )
        self.assertFalse(p_bad_turns["ok"])
        self.assertTrue(p_bad_turns["protocolError"])
        self.assertEqual(p_bad_turns["error"], "invalid_thread_schema")
        self.assertFalse(p_bad_turns["terminal"])

        # 3. Turn missing required `items` array -> invalid_thread_schema (both known & unknown turn_id)
        self.server.threads["thr_turn_missing_items"] = {
            "id": "thr_turn_missing_items",
            "status": {"type": "idle"},
            "turns": [{"id": "turn_1", "status": "completed"}],
        }
        for q_turn in (None, "turn_1"):
            p_no_items = asb.probe_unix_turn_status(
                listen_url, "thr_turn_missing_items", turn_id=q_turn
            )
            self.assertFalse(p_no_items["ok"])
            self.assertTrue(p_no_items["protocolError"])
            self.assertEqual(p_no_items["error"], "invalid_thread_schema")
            self.assertFalse(p_no_items["terminal"])

        # 4. Turn with non-list `items` -> invalid_thread_schema
        self.server.threads["thr_turn_bad_items"] = {
            "id": "thr_turn_bad_items",
            "status": {"type": "idle"},
            "turns": [{"id": "turn_1", "status": "completed", "items": "not-a-list"}],
        }
        p_bad_items = asb.probe_unix_turn_status(
            listen_url, "thr_turn_bad_items", turn_id="turn_1"
        )
        self.assertFalse(p_bad_items["ok"])
        self.assertTrue(p_bad_items["protocolError"])
        self.assertEqual(p_bad_items["error"], "invalid_thread_schema")
        self.assertFalse(p_bad_items["terminal"])

        # 5. Corrupt thread.status object -> invalid_thread_schema
        self.server.threads["thr_corrupt_status"] = {
            "id": "thr_corrupt_status",
            "status": {"type": "active", "activeFlags": "not-a-list"},
            "turns": [],
        }
        p_corrupt_st = asb.probe_unix_turn_status(
            listen_url, "thr_corrupt_status", turn_id=None
        )
        self.assertFalse(p_corrupt_st["ok"])
        self.assertTrue(p_corrupt_st["protocolError"])
        self.assertEqual(p_corrupt_st["error"], "invalid_thread_schema")
        self.assertFalse(p_corrupt_st["terminal"])

    def test_unix_turn_completed_missing_items_fails_unconfirmed(self) -> None:
        listen_url = f"unix://{self.sock_path}"
        self.server.turn_completed_missing_items = True
        try:
            cfg = asb.AppServerRoundConfig(
                codex_bin=None,
                job_id="cdx-unix-noitems-01",
                job_dir=self.root / "unix-noitems",
                round_num=1,
                cwd=str(self.root),
                prompt_text="Trigger turn/completed missing items",
                listen_url=listen_url,
            )
            res = asb.run_app_server_round(cfg)
        finally:
            self.server.turn_completed_missing_items = False

        self.assertEqual(res.turn_status, "failed")
        self.assertTrue(res.protocol_error)
        self.assertFalse(res.turn_confirmed_terminal)
        self.assertFalse(res.result_written)

    def test_stop_during_start_fence_and_in_flight_interrupt(self) -> None:
        listen_url = f"unix://{self.sock_path}"

        # Case A: External stop flips BEFORE on_turn_submitting -> never calls on_turn_submitting or turn/start
        stopped_a = threading.Event()
        submitting_a: List[str] = []
        started_a: List[str] = []
        self.server.records.clear()
        cfg_a = asb.AppServerRoundConfig(
            codex_bin=None,
            job_id="cdx-stop-fence-a",
            job_dir=self.root / "stop-fence-a",
            round_num=1,
            cwd=str(self.root),
            prompt_text="Stop before submitting",
            listen_url=listen_url,
        )
        res_a = asb.run_app_server_round(
            cfg_a,
            on_thread_started=lambda _tid, _pid, _sp: stopped_a.set(),
            on_turn_submitting=lambda tid: submitting_a.append(tid),
            on_turn_started=lambda tid: started_a.append(tid),
            is_externally_stopped=stopped_a.is_set,
        )
        self.assertEqual(res_a.turn_status, "stopped")
        self.assertIsNone(res_a.turn_id)
        self.assertTrue(res_a.turn_confirmed_terminal)
        self.assertEqual(submitting_a, [])
        self.assertEqual(started_a, [])
        self.assertNotIn("turn/start", [r["method"] for r in self.server.records])

        # Case B: External stop flips AFTER on_turn_submitting returns, BEFORE turn/start -> never sends turn/start!
        stopped_b = threading.Event()
        submitting_b: List[str] = []
        started_b: List[str] = []
        self.server.records.clear()

        def _on_submitting_then_stop(tid: str) -> None:
            submitting_b.append(tid)
            stopped_b.set()

        cfg_b = asb.AppServerRoundConfig(
            codex_bin=None,
            job_id="cdx-stop-fence-b",
            job_dir=self.root / "stop-fence-b",
            round_num=1,
            cwd=str(self.root),
            prompt_text="Stop right after submitting callback",
            listen_url=listen_url,
        )
        res_b = asb.run_app_server_round(
            cfg_b,
            on_turn_submitting=_on_submitting_then_stop,
            on_turn_started=lambda tid: started_b.append(tid),
            is_externally_stopped=stopped_b.is_set,
        )
        self.assertEqual(res_b.turn_status, "stopped")
        self.assertIsNone(res_b.turn_id)
        self.assertTrue(res_b.turn_confirmed_terminal)
        self.assertEqual(submitting_b, ["thr_unix_999"])
        self.assertEqual(started_b, [])
        self.assertNotIn("turn/start", [r["method"] for r in self.server.records])

        # Case C: External stop flips DURING turn/start RPC flight -> STILL calls on_turn_started,
        # immediately interrupts turn, waits for confirmed terminal turn/completed -> turn_confirmed_terminal=True!
        stopped_c = threading.Event()
        started_c: List[str] = []
        self.server.records.clear()
        self.server.wait_for_interrupt = True
        self.server.ignore_interrupt = False
        self.server.on_turn_start_hook = stopped_c.set
        try:
            cfg_c = asb.AppServerRoundConfig(
                codex_bin=None,
                job_id="cdx-stop-fence-c",
                job_dir=self.root / "stop-fence-c",
                round_num=1,
                cwd=str(self.root),
                prompt_text="Stop during turn/start flight (confirmed interrupt)",
                listen_url=listen_url,
                poll_interval=0.02,
            )
            res_c = asb.run_app_server_round(
                cfg_c,
                on_turn_started=lambda tid: started_c.append(tid),
                is_externally_stopped=stopped_c.is_set,
            )
        finally:
            self.server.wait_for_interrupt = False
            self.server.on_turn_start_hook = None

        self.assertEqual(started_c, ["turn_unix_001"])
        self.assertEqual(res_c.turn_id, "turn_unix_001")
        self.assertEqual(res_c.turn_status, "interrupted")
        self.assertTrue(res_c.turn_confirmed_terminal)
        self.assertFalse(res_c.result_written)
        methods_c = [r["method"] for r in self.server.records]
        self.assertIn("turn/start", methods_c)
        self.assertIn("turn/interrupt", methods_c)

        # Case D: External stop flips DURING turn/start RPC flight, daemon ignores interrupt ->
        # STILL calls on_turn_started, sends interrupt, and reports turn_confirmed_terminal=False!
        stopped_d = threading.Event()
        started_d: List[str] = []
        self.server.records.clear()
        self.server.wait_for_interrupt = True
        self.server.ignore_interrupt = True
        self.server.on_turn_start_hook = stopped_d.set
        try:
            cfg_d = asb.AppServerRoundConfig(
                codex_bin=None,
                job_id="cdx-stop-fence-d",
                job_dir=self.root / "stop-fence-d",
                round_num=1,
                cwd=str(self.root),
                prompt_text="Stop during turn/start flight (unconfirmed interrupt)",
                listen_url=listen_url,
                poll_interval=0.02,
            )
            res_d = asb.run_app_server_round(
                cfg_d,
                on_turn_started=lambda tid: started_d.append(tid),
                is_externally_stopped=stopped_d.is_set,
            )
        finally:
            self.server.wait_for_interrupt = False
            self.server.ignore_interrupt = False
            self.server.on_turn_start_hook = None

        self.assertEqual(started_d, ["turn_unix_001"])
        self.assertEqual(res_d.turn_id, "turn_unix_001")
        self.assertEqual(res_d.turn_status, "failed")
        self.assertFalse(res_d.turn_confirmed_terminal)
        self.assertIn("turn/interrupt", [r["method"] for r in self.server.records])

    def test_unix_malformed_turn_completed_never_confirms_stoppage_or_interrupt_terminal(self) -> None:
        listen_url = f"unix://{self.sock_path}"

        # 1. Direct malformed turn/completed ({}) during run -> protocol_error=True, turn_confirmed_terminal=False
        self.server.malformed_turn_completed = True
        try:
            cfg = asb.AppServerRoundConfig(
                codex_bin=None,
                job_id="cdx-unix-malformed-01",
                job_dir=self.root / "unix-malformed",
                round_num=1,
                cwd=str(self.root),
                prompt_text="Trigger malformed turn/completed",
                listen_url=listen_url,
            )
            res = asb.run_app_server_round(cfg)
        finally:
            self.server.malformed_turn_completed = False

        self.assertEqual(res.turn_status, "failed")
        self.assertTrue(res.protocol_error)
        self.assertFalse(res.turn_confirmed_terminal)

        # 2. Live JobControlServer interrupt receiving malformed turn/completed ({}) MUST report terminal=False!
        self.server.malformed_on_interrupt = True
        sock_ready = threading.Event()
        turn_ready = threading.Event()
        sock_holder: List[Path] = []
        result_holder: List[asb.AppServerRoundResult] = []
        try:
            cfg2 = asb.AppServerRoundConfig(
                codex_bin=None,
                job_id=f"cdx-unix-malformed-int-{uuid.uuid4().hex[:8]}",
                job_dir=self.root / "unix-malformed-int",
                round_num=1,
                cwd=str(self.root),
                prompt_text="Interrupt gets malformed turn/completed",
                run_id="run-mal-int",
                listen_url=listen_url,
            )
            t = threading.Thread(
                target=lambda: result_holder.append(
                    asb.run_app_server_round(
                        cfg2,
                        on_thread_started=lambda _tid, _pid, sp: (
                            sock_holder.append(sp) if sp else None,
                            sock_ready.set(),
                        ),
                        on_turn_started=lambda _tid: turn_ready.set(),
                    )
                )
            )
            t.start()
            self.assertTrue(sock_ready.wait(timeout=5.0))
            self.assertTrue(turn_ready.wait(timeout=5.0))

            int_resp = asb.send_control_command(
                sock_holder[0],
                {
                    "cmd": "interrupt",
                    "runId": "run-mal-int",
                    "expectedTurnId": "turn_unix_001",
                    "requireTerminal": True,
                    "waitTimeout": 2.0,
                },
            )
            self.assertFalse(int_resp["ok"])
            self.assertTrue(int_resp["interrupted"])
            self.assertFalse(int_resp["terminal"])
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
        finally:
            self.server.malformed_on_interrupt = False

        self.assertEqual(len(result_holder), 1)
        self.assertEqual(result_holder[0].turn_status, "failed")
        self.assertTrue(result_holder[0].protocol_error)
        self.assertFalse(result_holder[0].turn_confirmed_terminal)

    def test_probe_unix_turn_status_uses_read_only_and_declines_approvals(self) -> None:
        listen_url = f"unix://{self.sock_path}"
        self.server.threads["thr_probe_appr"] = {
            "id": "thr_probe_appr",
            "status": {"type": "idle"},
            "turns": [{"id": "turn_1", "items": [], "status": "completed"}],
        }
        self.server.server_request_replies.clear()
        self.server.send_probe_approval = True
        try:
            st = asb.probe_unix_turn_status(listen_url, "thr_probe_appr", "turn_1", timeout=5.0)
        finally:
            self.server.send_probe_approval = False

        self.assertTrue(st["ok"])
        self.assertTrue(st["terminal"])
        self.assertEqual(len(self.server.server_request_replies), 1)
        rep = self.server.server_request_replies[0]
        self.assertEqual(rep["cmd"]["result"], {"decision": "decline"})
        self.assertEqual(rep["perm"]["result"], {"permissions": {}, "scope": "turn"})

    def test_r4_p0_3_probe_unix_turn_status_exact_v2_thread_status_schema(self) -> None:
        listen_url = f"unix://{self.sock_path}"
        # 1. Bare string status ("idle") MUST be rejected as invalid_thread_schema
        self.server.threads["thr_bare_str"] = {
            "id": "thr_bare_str",
            "status": "idle",
            "turns": [],
        }
        p_bare = asb.probe_unix_turn_status(listen_url, "thr_bare_str", turn_id=None)
        self.assertFalse(p_bare["ok"])
        self.assertTrue(p_bare["reachable"])
        self.assertTrue(p_bare["protocolError"])
        self.assertEqual(p_bare["error"], "invalid_thread_schema")
        self.assertFalse(p_bare["terminal"])

        # 2. Padded status.type (" idle ") MUST be rejected (no .strip()!)
        self.server.threads["thr_padded_type"] = {
            "id": "thr_padded_type",
            "status": {"type": " idle "},
            "turns": [],
        }
        p_pad = asb.probe_unix_turn_status(listen_url, "thr_padded_type", turn_id=None)
        self.assertFalse(p_pad["ok"])
        self.assertTrue(p_pad["protocolError"])
        self.assertEqual(p_pad["error"], "invalid_thread_schema")
        self.assertFalse(p_pad["terminal"])

        # 3. Active status missing required activeFlags MUST be rejected as protocolError
        self.server.threads["thr_active_missing_flags"] = {
            "id": "thr_active_missing_flags",
            "status": {"type": "active"},
            "turns": [],
        }
        p_no_flags = asb.probe_unix_turn_status(
            listen_url, "thr_active_missing_flags", turn_id=None
        )
        self.assertFalse(p_no_flags["ok"])
        self.assertTrue(p_no_flags["protocolError"])
        self.assertEqual(p_no_flags["error"], "invalid_thread_schema")
        self.assertFalse(p_no_flags["terminal"])

        # 4. Active status with blank flag string MUST be rejected
        self.server.threads["thr_active_blank_flag"] = {
            "id": "thr_active_blank_flag",
            "status": {"type": "active", "activeFlags": [""]},
            "turns": [],
        }
        p_blank_flag = asb.probe_unix_turn_status(
            listen_url, "thr_active_blank_flag", turn_id=None
        )
        self.assertFalse(p_blank_flag["ok"])
        self.assertTrue(p_blank_flag["protocolError"])
        self.assertEqual(p_blank_flag["error"], "invalid_thread_schema")
        self.assertFalse(p_blank_flag["terminal"])

        # 5. Valid v2 active status with activeFlags -> ok=True, active=True, terminal=False
        self.server.threads["thr_active_valid"] = {
            "id": "thr_active_valid",
            "status": {"type": "active", "activeFlags": ["waitingOnApproval"]},
            "turns": [],
        }
        p_valid_act = asb.probe_unix_turn_status(listen_url, "thr_active_valid", turn_id=None)
        self.assertTrue(p_valid_act["ok"])
        self.assertFalse(p_valid_act["protocolError"])
        self.assertTrue(p_valid_act["active"])
        self.assertFalse(p_valid_act["terminal"])

        # 6. Valid notLoaded & systemError -> ok=True, active=False, terminal=True
        for st_type in ("notLoaded", "systemError"):
            tid = f"thr_{st_type}"
            self.server.threads[tid] = {
                "id": tid,
                "status": {"type": st_type},
                "turns": [],
            }
            p_st = asb.probe_unix_turn_status(listen_url, tid, turn_id=None)
            self.assertTrue(p_st["ok"])
            self.assertFalse(p_st["protocolError"])
            self.assertFalse(p_st["active"])
            self.assertTrue(p_st["terminal"])

    def test_r4_p0_2_in_flight_submit_uncertain_probe_and_send_under_lock(self) -> None:
        listen_url = f"unix://{self.sock_path}"
        # (1) submit_uncertain=True with idle + empty turns -> CANNOT prove stopped!
        self.server.threads["thr_unc_empty"] = {
            "id": "thr_unc_empty",
            "status": {"type": "idle"},
            "turns": [],
        }
        p_empty = asb.probe_unix_turn_status(
            listen_url,
            "thr_unc_empty",
            turn_id=None,
            pre_submit_turn_ids=[],
            submit_uncertain=True,
        )
        self.assertTrue(p_empty["ok"])
        self.assertFalse(p_empty["terminal"])
        self.assertEqual(p_empty["reason"], "in_flight_submit_unconfirmed")
        self.assertEqual(p_empty["error"], "in_flight_submit_unconfirmed")

        # (2) submit_uncertain=True with only pre-existing turn IDs -> STILL unconfirmed!
        self.server.threads["thr_unc_old_only"] = {
            "id": "thr_unc_old_only",
            "status": {"type": "idle"},
            "turns": [{"id": "turn_old_1", "status": "completed", "items": []}],
        }
        p_old = asb.probe_unix_turn_status(
            listen_url,
            "thr_unc_old_only",
            turn_id=None,
            pre_submit_turn_ids=["turn_old_1"],
            submit_uncertain=True,
        )
        self.assertTrue(p_old["ok"])
        self.assertFalse(p_old["terminal"])
        self.assertEqual(p_old["reason"], "in_flight_submit_unconfirmed")

        # (3) submit_uncertain=True once NEW turn appears in completed/interrupted state -> terminal=True!
        for term_st in ("completed", "interrupted"):
            self.server.threads["thr_unc_old_only"] = {
                "id": "thr_unc_old_only",
                "status": {"type": "idle"},
                "turns": [
                    {"id": "turn_old_1", "status": "completed", "items": []},
                    {"id": f"turn_new_{term_st}", "status": term_st, "items": []},
                ],
            }
            p_done = asb.probe_unix_turn_status(
                listen_url,
                "thr_unc_old_only",
                turn_id=None,
                pre_submit_turn_ids=["turn_old_1"],
                submit_uncertain=True,
            )
            self.assertTrue(p_done["ok"])
            self.assertTrue(p_done["terminal"])
            self.assertIsNone(p_done["reason"])

        # (4) run_app_server_round send_turn_start_under_lock abort BEFORE send -> clean confirmed stop
        self.server.records.clear()
        job_dir_a = self.root / "job-r4p02-abort"
        cfg_a = asb.AppServerRoundConfig(
            codex_bin=None,
            job_id=f"cdx-r4p02-abort-{uuid.uuid4().hex[:8]}",
            job_dir=job_dir_a,
            round_num=1,
            cwd=str(self.root),
            prompt_text="should abort before turn/start",
            mode="yolo",
            listen_url=listen_url,
            run_id="r1-abort",
        )

        def _abort_before_send(_tid: str, _pre_ids: Sequence[str], _send_fn: Callable[[], None]) -> None:
            raise asb.AppServerTurnStartAbortedError("stopped before send")

        res_a = asb.run_app_server_round(cfg_a, send_turn_start_under_lock=_abort_before_send)
        self.assertEqual(res_a.turn_status, "stopped")
        self.assertTrue(res_a.turn_confirmed_terminal)
        self.assertFalse(res_a.turn_submit_uncertain)
        self.assertFalse(any(r.get("method") == "turn/start" for r in self.server.records))

        # (5) Explicit JSON-RPC rejection on turn/start -> clears uncertain & confirms terminal
        rejected_calls: List[Exception] = []
        self.server.reject_turn_start_rpc_error = True
        try:
            job_dir_b = self.root / "job-r4p02-reject"
            cfg_b = asb.AppServerRoundConfig(
                codex_bin=None,
                job_id=f"cdx-r4p02-reject-{uuid.uuid4().hex[:8]}",
                job_dir=job_dir_b,
                round_num=1,
                cwd=str(self.root),
                prompt_text="rejected turn",
                mode="yolo",
                listen_url=listen_url,
                run_id="r1-reject",
            )
            res_b = asb.run_app_server_round(
                cfg_b,
                send_turn_start_under_lock=lambda _tid, _pre, fn: fn(),
                on_turn_submit_rejected=rejected_calls.append,
            )
        finally:
            self.server.reject_turn_start_rpc_error = False
        self.assertEqual(len(rejected_calls), 1)
        self.assertEqual(res_b.turn_status, "failed")
        self.assertTrue(res_b.turn_confirmed_terminal)
        self.assertFalse(res_b.turn_submit_uncertain)

        # (6) Socket drops AFTER turn/start bytes sent, BEFORE turnId response -> uncertain=True!
        self.server.drop_on_turn_start = True
        try:
            job_dir_c = self.root / "job-r4p02-drop"
            cfg_c = asb.AppServerRoundConfig(
                codex_bin=None,
                job_id=f"cdx-r4p02-drop-{uuid.uuid4().hex[:8]}",
                job_dir=job_dir_c,
                round_num=1,
                cwd=str(self.root),
                prompt_text="dropped after send",
                mode="yolo",
                listen_url=listen_url,
                run_id="r1-drop",
            )
            res_c = asb.run_app_server_round(
                cfg_c,
                send_turn_start_under_lock=lambda _tid, _pre, fn: fn(),
            )
        finally:
            self.server.drop_on_turn_start = False
        self.assertIsNone(res_c.turn_id)
        self.assertFalse(res_c.turn_confirmed_terminal)
        self.assertTrue(res_c.turn_submit_uncertain)

    def test_r5_p1_3_active_flags_v2_enum_validation(self) -> None:
        listen_url = f"unix://{self.sock_path}"
        # Non-v2 flag value MUST be rejected with protocolError=True
        self.server.threads["thr_bad_flag"] = {
            "id": "thr_bad_flag",
            "status": {"type": "active", "activeFlags": ["notInV2"]},
            "turns": [],
        }
        p_bad = asb.probe_unix_turn_status(listen_url, "thr_bad_flag", turn_id=None)
        self.assertFalse(p_bad["ok"])
        self.assertFalse(p_bad["terminal"])
        self.assertTrue(p_bad["protocolError"])
        self.assertEqual(p_bad["error"], "invalid_thread_schema")

        # Mixed valid + non-v2 flag value MUST also be rejected
        self.server.threads["thr_mixed_flag"] = {
            "id": "thr_mixed_flag",
            "status": {"type": "active", "activeFlags": ["waitingOnApproval", "notInV2"]},
            "turns": [],
        }
        p_mixed = asb.probe_unix_turn_status(listen_url, "thr_mixed_flag", turn_id=None)
        self.assertFalse(p_mixed["ok"])
        self.assertFalse(p_mixed["terminal"])
        self.assertTrue(p_mixed["protocolError"])
        self.assertEqual(p_mixed["error"], "invalid_thread_schema")

        # Exact v2 enum flags MUST be accepted (active=True, terminal=False)
        self.server.threads["thr_v2_flags"] = {
            "id": "thr_v2_flags",
            "status": {
                "type": "active",
                "activeFlags": ["waitingOnApproval", "waitingOnUserInput"],
            },
            "turns": [],
        }
        p_ok = asb.probe_unix_turn_status(listen_url, "thr_v2_flags", turn_id=None)
        self.assertTrue(p_ok["ok"])
        self.assertFalse(p_ok["protocolError"])
        self.assertTrue(p_ok["active"])
        self.assertFalse(p_ok["terminal"])

    def test_r5_p0_2_unknown_baseline_on_resume_missing_turns(self) -> None:
        listen_url = f"unix://{self.sock_path}"

        # (1) probe_unix_turn_status with submit_uncertain=True and pre_submit_turn_ids=None
        #     MUST NOT treat pre-existing completed turn as proof of terminal stop!
        self.server.threads["thr_unk_base"] = {
            "id": "thr_unk_base",
            "status": {"type": "idle"},
            "turns": [{"id": "turn_old_1", "status": "completed", "items": []}],
        }
        p_unk = asb.probe_unix_turn_status(
            listen_url,
            "thr_unk_base",
            turn_id=None,
            pre_submit_turn_ids=None,
            submit_uncertain=True,
        )
        self.assertTrue(p_unk["ok"])
        self.assertFalse(p_unk["terminal"])
        self.assertIsNone(p_unk["active"])
        self.assertEqual(p_unk["reason"], "in_flight_submit_baseline_unknown")
        self.assertEqual(p_unk["error"], "in_flight_submit_baseline_unknown")

        # (2) thread/resume omits turns AND thread/read fallback unavailable (thread not in server.threads)
        #     -> pre_submit_turn_ids MUST stay None (NEVER []), and drop on turn/start stays unconfirmed!
        tid_missing = "thr_resume_missing_turns"
        self.server.resume_threads[tid_missing] = {"id": tid_missing, "cwd": str(self.root)}
        self.server.threads.pop(tid_missing, None)
        observed_pre_args: List[Optional[Tuple[str, ...]]] = []

        def _capture_send(_tid: str, pre_ids: Optional[Sequence[str]], fn: Callable[[], None]) -> None:
            observed_pre_args.append(tuple(pre_ids) if pre_ids is not None else None)
            fn()

        self.server.drop_on_turn_start = True
        try:
            cfg_m = asb.AppServerRoundConfig(
                codex_bin=None,
                job_id=f"cdx-r5p02-missing-{uuid.uuid4().hex[:8]}",
                job_dir=self.root / "job-r5p02-missing",
                round_num=2,
                cwd=str(self.root),
                prompt_text="resume with missing turns",
                mode="yolo",
                thread_id=tid_missing,
                listen_url=listen_url,
                run_id="r2-missing",
            )
            res_m = asb.run_app_server_round(cfg_m, send_turn_start_under_lock=_capture_send)
        finally:
            self.server.drop_on_turn_start = False

        self.assertEqual(observed_pre_args, [None])
        self.assertIsNone(res_m.pre_submit_turn_ids)
        self.assertTrue(res_m.turn_submit_uncertain)
        self.assertFalse(res_m.turn_confirmed_terminal)

        # (3) thread/resume omits turns, BUT thread/read fallback succeeds with exact baseline!
        tid_fb = "thr_resume_fallback_ok"
        self.server.resume_threads[tid_fb] = {"id": tid_fb, "cwd": str(self.root)}
        self.server.threads[tid_fb] = {
            "id": tid_fb,
            "status": {"type": "idle"},
            "turns": [{"id": "turn_old_fb_1", "status": "completed", "items": []}],
        }
        observed_fb_args: List[Optional[Tuple[str, ...]]] = []

        def _capture_fb(_tid: str, pre_ids: Optional[Sequence[str]], fn: Callable[[], None]) -> None:
            observed_fb_args.append(tuple(pre_ids) if pre_ids is not None else None)
            fn()

        self.server.drop_on_turn_start = True
        try:
            cfg_fb = asb.AppServerRoundConfig(
                codex_bin=None,
                job_id=f"cdx-r5p02-fb-{uuid.uuid4().hex[:8]}",
                job_dir=self.root / "job-r5p02-fb",
                round_num=2,
                cwd=str(self.root),
                prompt_text="resume with fallback turns",
                mode="yolo",
                thread_id=tid_fb,
                listen_url=listen_url,
                run_id="r2-fb",
            )
            res_fb = asb.run_app_server_round(cfg_fb, send_turn_start_under_lock=_capture_fb)
        finally:
            self.server.drop_on_turn_start = False

        self.assertEqual(observed_fb_args, [("turn_old_fb_1",)])
        self.assertEqual(res_fb.pre_submit_turn_ids, ["turn_old_fb_1"])
        self.assertTrue(res_fb.turn_submit_uncertain)
        self.assertFalse(res_fb.turn_confirmed_terminal)

    def test_r4_p0_1_stdio_spawn_under_lock_runs_before_handshake_and_aborts_cleanly(self) -> None:
        job_dir = self.root / "job-r4p01-stdio"
        cfg = asb.AppServerRoundConfig(
            codex_bin=str(FAKE_CODEX_BIN) if "FAKE_CODEX_BIN" in globals() else sys.executable,
            job_id=f"cdx-r4p01-stdio-{uuid.uuid4().hex[:8]}",
            job_dir=job_dir,
            round_num=1,
            cwd=str(self.root),
            prompt_text="abort before spawn",
            mode="yolo",
            listen_url="stdio://",
            run_id="r1-abort-spawn",
        )
        spawn_invoked = {"called": False}

        def _abort_spawn(spawn_fn: Callable[[], Any]) -> Any:
            spawn_invoked["called"] = True
            raise asb.AppServerSpawnAbortedError("aborted before Popen")

        with mock.patch.object(subprocess, "Popen") as popen_mock:
            res = asb.run_app_server_round(cfg, spawn_under_lock=_abort_spawn)
        self.assertTrue(spawn_invoked["called"])
        self.assertEqual(popen_mock.call_count, 0)
        self.assertEqual(res.turn_status, "stopped")
        self.assertTrue(res.turn_confirmed_terminal)


class TestManagedGitWorktree(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = _make_git_repo(self.root / "repo")
        self.delegations_dir = self.root / "delegations"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_create_and_remove_managed_worktree(self) -> None:
        wt_path = asb.create_managed_worktree(
            self.repo, self.delegations_dir, "cdx-wt-01"
        )
        self.assertEqual(
            wt_path, (self.delegations_dir / "worktrees" / "cdx-wt-01").resolve()
        )
        self.assertTrue(wt_path.is_dir())
        self.assertTrue((wt_path / "README.md").is_file())

        # Verify detached HEAD matches repo HEAD
        repo_head = subprocess.check_output(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"], text=True
        ).strip()
        wt_head = subprocess.check_output(
            ["git", "-C", str(wt_path), "rev-parse", "HEAD"], text=True
        ).strip()
        self.assertEqual(repo_head, wt_head)

        # Duplicate target raises WorktreeError
        with self.assertRaises(asb.WorktreeError):
            asb.create_managed_worktree(self.repo, self.delegations_dir, "cdx-wt-01")

        # Removal cleans clean worktree safely with force=False default
        removed, reason = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-wt-01", wt_path
        )
        self.assertTrue(removed)
        self.assertEqual(reason, "removed")
        self.assertFalse(wt_path.exists())

    def test_create_managed_worktree_rejects_symlinks(self) -> None:
        other_dir = self.root / "other-dir"
        other_dir.mkdir()
        self.delegations_dir.mkdir(parents=True, exist_ok=True)

        # Symlink at worktrees root rejected
        wt_root_link = self.delegations_dir / "worktrees"
        wt_root_link.symlink_to(other_dir)
        with self.assertRaises(asb.WorktreeError):
            asb.create_managed_worktree(self.repo, self.delegations_dir, "cdx-sym-1")
        wt_root_link.unlink()

        # Symlink at target path rejected (even dangling symlink!)
        wt_root_link.mkdir()
        (wt_root_link / "cdx-sym-2").symlink_to(self.root / "nonexistent-target")
        with self.assertRaises(asb.WorktreeError):
            asb.create_managed_worktree(self.repo, self.delegations_dir, "cdx-sym-2")

    def test_remove_managed_worktree_refuses_dirty_by_default_and_allows_force(self) -> None:
        wt_path = asb.create_managed_worktree(
            self.repo, self.delegations_dir, "cdx-dirty-01"
        )
        # Untracked file makes worktree dirty
        untracked = wt_path / "unique_edits.txt"
        untracked.write_text("precious user work\n", encoding="utf-8")

        removed, reason = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-dirty-01", wt_path
        )
        self.assertFalse(removed)
        self.assertEqual(reason, "dirty_worktree")
        self.assertTrue(wt_path.is_dir())
        self.assertEqual(untracked.read_text(encoding="utf-8"), "precious user work\n")

        # Modified tracked file also refused when force=False
        untracked.unlink()
        (wt_path / "README.md").write_text("modified content\n", encoding="utf-8")
        removed2, reason2 = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-dirty-01", wt_path, force=False
        )
        self.assertFalse(removed2)
        self.assertEqual(reason2, "dirty_worktree")
        self.assertTrue(wt_path.is_dir())

        # Explicit force=True removes dirty worktree
        removed3, reason3 = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-dirty-01", wt_path, force=True
        )
        self.assertTrue(removed3)
        self.assertEqual(reason3, "removed")
        self.assertFalse(wt_path.exists())

    def test_remove_managed_worktree_rejects_symlink_to_sibling_worktree(self) -> None:
        wt_a = asb.create_managed_worktree(self.repo, self.delegations_dir, "cdx-job-a")
        wt_b = asb.create_managed_worktree(self.repo, self.delegations_dir, "cdx-job-b")
        (wt_b / "important.txt").write_text("do not delete B\n", encoding="utf-8")

        # Replace A with a symlink pointing to sibling B
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "remove", "--force", str(wt_a)],
            check=True,
        )
        wt_a.symlink_to(wt_b)

        removed, reason = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-job-a", wt_a, force=True
        )
        self.assertFalse(removed)
        self.assertEqual(reason, "symlink_rejected")
        # Also test with trailing slash (POSIX islink trap!)
        removed_slash, reason_slash = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-job-a", f"{wt_a}/", force=True
        )
        self.assertFalse(removed_slash)
        self.assertEqual(reason_slash, "symlink_rejected")
        # Sibling B must remain completely intact!
        self.assertTrue(wt_b.is_dir())
        self.assertEqual((wt_b / "important.txt").read_text(encoding="utf-8"), "do not delete B\n")

    def test_remove_managed_worktree_rejects_path_mismatch_and_unregistered(self) -> None:
        wt_b = asb.create_managed_worktree(self.repo, self.delegations_dir, "cdx-job-b")

        # Mismatched job_id vs path
        removed, reason = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-job-a", wt_b
        )
        self.assertFalse(removed)
        self.assertEqual(reason, "path_mismatch")
        self.assertTrue(wt_b.is_dir())

        # Unregistered plain directory at expected path is NOT deleted
        unreg = self.delegations_dir.resolve() / "worktrees" / "cdx-unreg"
        unreg.mkdir(parents=True)
        (unreg / "keep.txt").write_text("keep me\n", encoding="utf-8")
        removed_u, reason_u = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-unreg", unreg, force=True
        )
        self.assertFalse(removed_u)
        self.assertEqual(reason_u, "unregistered_worktree")
        self.assertTrue((unreg / "keep.txt").is_file())

    def test_remove_managed_worktree_prunes_missing_registered_and_no_rmtree_on_failure(self) -> None:
        import shutil as _shutil

        # 1. Missing on disk but registered -> targeted remove ONLY (never repo-wide prune!)
        wt_miss = asb.create_managed_worktree(self.repo, self.delegations_dir, "cdx-miss-1")
        wt_other_offline = asb.create_managed_worktree(
            self.repo, self.delegations_dir, "cdx-offline-sibling"
        )
        wt_locked = asb.create_managed_worktree(self.repo, self.delegations_dir, "cdx-locked-1")
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "lock", str(wt_locked)],
            check=True,
        )

        _shutil.rmtree(str(wt_miss))
        _shutil.rmtree(str(wt_other_offline))
        _shutil.rmtree(str(wt_locked))

        removed, reason = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-miss-1", wt_miss
        )
        self.assertTrue(removed)
        self.assertEqual(reason, "removed")

        # Verify target disappeared while sibling offline worktree and locked worktree remain registered!
        reg_after, err_after = asb._list_registered_worktrees(self.repo.resolve(), timeout=10.0)
        self.assertIsNone(err_after)
        assert reg_after is not None
        self.assertNotIn(wt_miss.resolve(), reg_after)
        self.assertIn(wt_other_offline.resolve(), reg_after)
        self.assertIn(wt_locked.resolve(), reg_after)

        # Locked missing worktree MUST refuse upfront and report worktree_locked!
        removed_locked, reason_locked = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-locked-1", wt_locked
        )
        self.assertFalse(removed_locked)
        self.assertEqual(reason_locked, "worktree_locked")
        reg_locked, _ = asb._list_registered_worktrees(self.repo.resolve(), timeout=10.0)
        assert reg_locked is not None
        self.assertIn(wt_locked.resolve(), reg_locked)

        # 2. If git worktree remove times out or fails, MUST NOT rmtree the directory!
        wt_keep = asb.create_managed_worktree(self.repo, self.delegations_dir, "cdx-keep-1")
        real_run = subprocess.run

        def _fake_timeout(cmd: List[str], *args: Any, **kwargs: Any) -> Any:
            if "worktree" in cmd and "remove" in cmd:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=1.0)
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=_fake_timeout):
            ok_rm, rm_reason = asb.remove_managed_worktree(
                self.repo, self.delegations_dir, "cdx-keep-1", wt_keep
            )
        self.assertFalse(ok_rm)
        self.assertEqual(rm_reason, "git_worktree_remove_timeout")
        # Directory MUST still exist intact!
        self.assertTrue(wt_keep.is_dir())
        self.assertTrue((wt_keep / "README.md").is_file())

        # 3. If git worktree remove returns 0 but worktree is still registered in porcelain list -> False!
        wt_fake_rm = asb.create_managed_worktree(self.repo, self.delegations_dir, "cdx-stillreg-1")
        real_list = asb._list_registered_worktrees

        def _list_always_includes(repo_path: Path, timeout: float) -> Tuple[Optional[set], Optional[str]]:
            regs, err = real_list(repo_path, timeout)
            if regs is not None:
                regs.add(wt_fake_rm.resolve())
            return regs, err

        with mock.patch.object(asb, "_list_registered_worktrees", side_effect=_list_always_includes):
            ok_still, reason_still = asb.remove_managed_worktree(
                self.repo, self.delegations_dir, "cdx-stillreg-1", wt_fake_rm
            )
        self.assertFalse(ok_still)
        self.assertEqual(reason_still, "worktree_still_registered")

    def test_validate_managed_worktree_path(self) -> None:
        wt_ok = asb.create_managed_worktree(self.repo, self.delegations_dir, "cdx-val-ok")
        ok, reason = asb.validate_managed_worktree_path(
            self.repo, self.delegations_dir, "cdx-val-ok", wt_ok
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")

        # Symlink replacing worktree directory pointing to main repo -> rejected BEFORE resolving!
        wt_link = asb.create_managed_worktree(self.repo, self.delegations_dir, "cdx-val-link")
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "remove", "--force", str(wt_link)],
            check=True,
        )
        wt_link.symlink_to(self.repo)
        ok_sym, reason_sym = asb.validate_managed_worktree_path(
            self.repo, self.delegations_dir, "cdx-val-link", wt_link
        )
        self.assertFalse(ok_sym)
        self.assertEqual(reason_sym, "symlink_rejected")
        ok_sym_slash, reason_sym_slash = asb.validate_managed_worktree_path(
            self.repo, self.delegations_dir, "cdx-val-link", f"{wt_link}/"
        )
        self.assertFalse(ok_sym_slash)
        self.assertEqual(reason_sym_slash, "symlink_rejected")
        wt_link.unlink()

        # Path traversal / mismatch -> path_mismatch
        ok_mis, reason_mis = asb.validate_managed_worktree_path(
            self.repo, self.delegations_dir, "cdx-other-id", wt_ok
        )
        self.assertFalse(ok_mis)
        self.assertEqual(reason_mis, "path_mismatch")

        # Missing worktree -> worktree_missing
        ok_miss, reason_miss = asb.validate_managed_worktree_path(
            self.repo,
            self.delegations_dir,
            "cdx-missing",
            self.delegations_dir.resolve() / "worktrees" / "cdx-missing",
        )
        self.assertFalse(ok_miss)
        self.assertEqual(reason_miss, "worktree_missing")

        # Worktree belonging to a DIFFERENT repo at the expected path -> rejected!
        other_repo = _make_git_repo(self.root / "other-repo")
        wt_other_repo = asb.create_managed_worktree(
            other_repo, self.delegations_dir, "cdx-other-repo"
        )
        ok_unreg, reason_unreg = asb.validate_managed_worktree_path(
            self.repo, self.delegations_dir, "cdx-other-repo", wt_other_repo
        )
        self.assertFalse(ok_unreg)
        self.assertEqual(reason_unreg, "unregistered_worktree")

        # Even if a foreign git repo were somehow listed in worktree list, common-dir check catches it!
        with mock.patch.object(
            asb,
            "_list_registered_worktrees",
            return_value=({wt_other_repo.resolve()}, None),
        ):
            ok_cd, reason_cd = asb.validate_managed_worktree_path(
                self.repo, self.delegations_dir, "cdx-other-repo", wt_other_repo
            )
        self.assertFalse(ok_cd)
        self.assertEqual(reason_cd, "git_common_dir_mismatch")

    def test_remove_managed_worktree_refuses_unreferenced_detached_commits_and_allows_referenced(self) -> None:
        wt_det = asb.create_managed_worktree(self.repo, self.delegations_dir, "cdx-detach-1")
        # Create a clean commit on detached HEAD (working tree is clean, but commit is unreferenced!)
        (wt_det / "feature.txt").write_text("precious committed work\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt_det), "add", "feature.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(wt_det), "commit", "-qm", "detached commit"],
            check=True,
        )
        # Confirm working tree is clean
        st_out = subprocess.check_output(
            ["git", "-C", str(wt_det), "status", "--porcelain"], text=True
        ).strip()
        self.assertEqual(st_out, "")

        # Non-force removal MUST REFUSE because HEAD is not reachable from any branch or tag!
        removed, reason = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-detach-1", wt_det, force=False
        )
        self.assertFalse(removed)
        self.assertEqual(reason, "unreferenced_detached_commits")
        self.assertTrue(wt_det.is_dir())
        self.assertTrue((wt_det / "feature.txt").is_file())

        # Tagging the detached commit in repo_root makes it reachable -> non-force removal succeeds!
        wt_head = subprocess.check_output(
            ["git", "-C", str(wt_det), "rev-parse", "HEAD"], text=True
        ).strip()
        subprocess.run(
            ["git", "-C", str(self.repo), "tag", "keep-detached-1", wt_head],
            check=True,
        )
        removed2, reason2 = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-detach-1", wt_det, force=False
        )
        self.assertTrue(removed2)
        self.assertEqual(reason2, "removed")
        self.assertFalse(wt_det.exists())

        # Explicit force=True still removes unreferenced detached worktree when requested
        wt_det2 = asb.create_managed_worktree(self.repo, self.delegations_dir, "cdx-detach-2")
        (wt_det2 / "feature2.txt").write_text("force removable\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt_det2), "add", "feature2.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(wt_det2), "commit", "-qm", "detached commit 2"],
            check=True,
        )
        removed3, reason3 = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-detach-2", wt_det2, force=True
        )
        self.assertTrue(removed3)
        self.assertEqual(reason3, "removed")
        self.assertFalse(wt_det2.exists())

    def test_missing_dir_unreferenced_detached_head_and_locked_preserved(self) -> None:
        import shutil as _shutil

        # 1. Create detached worktree, commit unique work, then delete directory on disk
        wt_det = asb.create_managed_worktree(self.repo, self.delegations_dir, "cdx-miss-det-1")
        (wt_det / "unique_commit.txt").write_text("must not be GCd\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt_det), "add", "unique_commit.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(wt_det), "commit", "-qm", "unreferenced missing-dir commit"],
            check=True,
        )
        detached_sha = subprocess.check_output(
            ["git", "-C", str(wt_det), "rev-parse", "HEAD"], text=True
        ).strip()
        _shutil.rmtree(str(wt_det))
        self.assertFalse(wt_det.exists())

        # Porcelain parser preserves path, head, branch, detached, locked, prunable
        wts, wt_err = asb._list_git_worktrees(self.repo.resolve(), timeout=10.0)
        self.assertIsNone(wt_err)
        assert wts is not None
        meta = wts.get(wt_det.resolve())
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertEqual(meta["path"], wt_det.resolve())
        self.assertEqual(meta["head"], detached_sha)
        self.assertIsNone(meta["branch"])
        self.assertTrue(meta["detached"])
        self.assertFalse(meta["locked"])
        self.assertTrue(meta["prunable"])

        # Both dry-run inspection and real non-force removal MUST refuse and preserve registration!
        insp_ok, insp_reason = asb.inspect_managed_worktree_for_cleanup(
            self.repo, self.delegations_dir, "cdx-miss-det-1", wt_det
        )
        self.assertFalse(insp_ok)
        self.assertEqual(insp_reason, "unreferenced_detached_commits")

        rm_ok, rm_reason = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-miss-det-1", wt_det, force=False
        )
        self.assertFalse(rm_ok)
        self.assertEqual(rm_reason, "unreferenced_detached_commits")

        # Verify Git registration is still intact so detached commit cannot be GC'd
        wts_still, _ = asb._list_git_worktrees(self.repo.resolve(), timeout=10.0)
        assert wts_still is not None
        self.assertIn(wt_det.resolve(), wts_still)

        # Missing or invalid porcelain HEAD on missing dir -> also refused!
        for bad_head in (None, "", "0" * 40, "not-a-valid-sha"):
            fake_map = {
                wt_det.resolve(): {
                    "path": wt_det.resolve(),
                    "head": bad_head,
                    "branch": None,
                    "detached": True,
                    "locked": False,
                    "prunable": True,
                }
            }
            with mock.patch.object(asb, "_list_git_worktrees", return_value=(fake_map, None)):
                ok_bad, reason_bad = asb.inspect_managed_worktree_for_cleanup(
                    self.repo, self.delegations_dir, "cdx-miss-det-1", wt_det
                )
                self.assertFalse(ok_bad)
                self.assertEqual(reason_bad, "unreferenced_detached_commits")

        # Once the detached commit is referenced by a tag, both inspection and removal succeed!
        subprocess.run(
            ["git", "-C", str(self.repo), "tag", "keep-missing-1", detached_sha],
            check=True,
        )
        insp_ok2, insp_reason2 = asb.inspect_managed_worktree_for_cleanup(
            self.repo, self.delegations_dir, "cdx-miss-det-1", wt_det
        )
        self.assertTrue(insp_ok2)
        self.assertEqual(insp_reason2, "ok")

        rm_ok2, rm_reason2 = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-miss-det-1", wt_det, force=False
        )
        self.assertTrue(rm_ok2)
        self.assertEqual(rm_reason2, "removed")
        wts_after, _ = asb._list_git_worktrees(self.repo.resolve(), timeout=10.0)
        assert wts_after is not None
        self.assertNotIn(wt_det.resolve(), wts_after)

        # 2. Locked worktree (both present on disk and missing on disk) -> refused as worktree_locked!
        wt_lock_present = asb.create_managed_worktree(
            self.repo, self.delegations_dir, "cdx-lock-present"
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "lock", "--reason", "offline", str(wt_lock_present)],
            check=True,
        )
        wts_lp, _ = asb._list_git_worktrees(self.repo.resolve(), timeout=10.0)
        assert wts_lp is not None
        self.assertTrue(wts_lp[wt_lock_present.resolve()]["locked"])

        ok_lp_i, r_lp_i = asb.inspect_managed_worktree_for_cleanup(
            self.repo, self.delegations_dir, "cdx-lock-present", wt_lock_present
        )
        self.assertFalse(ok_lp_i)
        self.assertEqual(r_lp_i, "worktree_locked")

        ok_lp_r, r_lp_r = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-lock-present", wt_lock_present, force=False
        )
        self.assertFalse(ok_lp_r)
        self.assertEqual(r_lp_r, "worktree_locked")

        # Delete locked worktree directory on disk -> STILL refused as worktree_locked!
        _shutil.rmtree(str(wt_lock_present))
        ok_lm_i, r_lm_i = asb.inspect_managed_worktree_for_cleanup(
            self.repo, self.delegations_dir, "cdx-lock-present", wt_lock_present
        )
        self.assertFalse(ok_lm_i)
        self.assertEqual(r_lm_i, "worktree_locked")
        ok_lm_r, r_lm_r = asb.remove_managed_worktree(
            self.repo, self.delegations_dir, "cdx-lock-present", wt_lock_present, force=False
        )
        self.assertFalse(ok_lm_r)
        self.assertEqual(r_lm_r, "worktree_locked")
        wts_lm, _ = asb._list_git_worktrees(self.repo.resolve(), timeout=10.0)
        assert wts_lm is not None
        self.assertIn(wt_lock_present.resolve(), wts_lm)

    def test_inspect_managed_worktree_for_cleanup_uses_no_optional_locks_and_preserves_index(self) -> None:
        wt_ro = asb.create_managed_worktree(self.repo, self.delegations_dir, "cdx-ro-idx-1")
        # Locate the worktree's git index file
        wt_git_dir = Path(
            subprocess.check_output(
                ["git", "--no-optional-locks", "-C", str(wt_ro), "rev-parse", "--git-dir"],
                text=True,
            ).strip()
        )
        if not wt_git_dir.is_absolute():
            wt_git_dir = (wt_ro / wt_git_dir).resolve()
        idx_file = wt_git_dir / "index"
        self.assertTrue(idx_file.is_file())

        # Bump tracked file mtime without changing contents (normal `git status` would rewrite index!)
        readme = wt_ro / "README.md"
        old_stat = readme.stat()
        os.utime(readme, (old_stat.st_atime + 60, old_stat.st_mtime + 60))
        idx_before = idx_file.stat()

        recorded_cmds: List[List[str]] = []
        real_run = subprocess.run

        def _spy_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(cmd, list) and cmd and cmd[0] == "git":
                recorded_cmds.append(list(cmd))
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=_spy_run):
            ok_ro, reason_ro = asb.inspect_managed_worktree_for_cleanup(
                self.repo, self.delegations_dir, "cdx-ro-idx-1", wt_ro
            )

        self.assertTrue(ok_ro)
        self.assertEqual(reason_ro, "ok")
        self.assertGreaterEqual(len(recorded_cmds), 4)
        for git_cmd in recorded_cmds:
            self.assertEqual(
                git_cmd[:2],
                ["git", "--no-optional-locks"],
                f"Read-only inspection ran git without --no-optional-locks: {git_cmd!r}",
            )

        # Verify Git index was NOT touched or rewritten by inspect_managed_worktree_for_cleanup!
        idx_after = idx_file.stat()
        self.assertEqual(idx_before.st_ino, idx_after.st_ino)
        self.assertEqual(idx_before.st_mtime_ns, idx_after.st_mtime_ns)

        # Dirty check parity
        (wt_ro / "dirty.txt").write_text("untracked\n", encoding="utf-8")
        ok_dirty, reason_dirty = asb.inspect_managed_worktree_for_cleanup(
            self.repo, self.delegations_dir, "cdx-ro-idx-1", wt_ro
        )
        self.assertFalse(ok_dirty)
        self.assertEqual(reason_dirty, "dirty_worktree")

    def test_create_managed_worktree_non_git_fails(self) -> None:
        non_git = self.root / "not-a-repo"
        non_git.mkdir()
        with self.assertRaises(asb.WorktreeError):
            asb.create_managed_worktree(non_git, self.delegations_dir, "cdx-wt-fail")

    def test_targeted_force_remove_preserves_missing_sibling_on_fallback(self):
        sibling = asb.create_managed_worktree(self.repo, self.delegations_dir, "sibling")
        sibling.rename(self.root / "moved")
        real_run = subprocess.run
        for permanent in (False, True):
            job = "stuck" if permanent else "target"
            target = asb.create_managed_worktree(self.repo, self.delegations_dir, job)
            calls = []
            def fail_remove(cmd, *args, **kwargs):
                calls.append(cmd)
                if "worktree" in cmd and "remove" in cmd and (permanent or target.exists()):
                    return subprocess.CompletedProcess(cmd, 128, "", "simulated failure")
                return real_run(cmd, *args, **kwargs)
            with mock.patch.object(subprocess, "run", side_effect=fail_remove), \
                 mock.patch.object(asb, "prune_repo_worktrees") as prune:
                result = asb.remove_managed_worktree(
                    self.repo, self.delegations_dir, job, target, force=True, prune_repo=False,
                )
            prune.assert_not_called()
            self.assertEqual(result, (False, "worktree_still_registered") if permanent else (True, "removed"))
            self.assertFalse(any("prune" in cmd for cmd in calls))
            self.assertTrue(any(cmd[-2:] == ["unlock", str(target)] for cmd in calls))
            registered, err = asb._list_registered_worktrees(self.repo.resolve(), timeout=10)
            self.assertIsNone(err)
            self.assertIn(sibling, registered)
            self.assertEqual(target in registered, permanent)

    def test_force_remove_falls_back_to_rmtree_and_prune_on_git_remove_failure(self) -> None:
        wt_path = asb.create_managed_worktree(
            self.repo, self.delegations_dir, "cdx-force-fallback"
        )
        # Simulate nested build cache with read-only files + nested .git dir
        cache_dir = wt_path / ".build" / "checkouts" / "dep"
        cache_dir.mkdir(parents=True)
        (cache_dir / ".git").mkdir()
        ro_file = cache_dir / "artifact.o"
        ro_file.write_text("binary-cache\n", encoding="utf-8")
        os.chmod(str(ro_file), 0o444)
        os.chmod(str(cache_dir), 0o555)

        real_run = subprocess.run

        def _fail_wt_remove(cmd: List[str], *args: Any, **kwargs: Any) -> Any:
            if isinstance(cmd, list) and "worktree" in cmd and "remove" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 128, "", "fatal: working trees containing submodules cannot be moved or removed"
                )
            return real_run(cmd, *args, **kwargs)

        try:
            # force=False MUST refuse without rmtree
            ok_nf, reason_nf = asb.remove_managed_worktree(
                self.repo, self.delegations_dir, "cdx-force-fallback", wt_path, force=False
            )
            self.assertFalse(ok_nf)
            self.assertEqual(reason_nf, "dirty_worktree")
            self.assertTrue(wt_path.is_dir())

            # force=True falls back to bounded rmtree + git worktree prune cleanly
            with mock.patch.object(subprocess, "run", side_effect=_fail_wt_remove):
                ok_f, reason_f = asb.remove_managed_worktree(
                    self.repo, self.delegations_dir, "cdx-force-fallback", wt_path, force=True, prune_repo=True
                )
            self.assertTrue(ok_f, reason_f)
            self.assertEqual(reason_f, "removed")
            self.assertFalse(wt_path.exists())
            reg_after, err_after = asb._list_registered_worktrees(
                self.repo.resolve(), timeout=10.0
            )
            self.assertIsNone(err_after)
            assert reg_after is not None
            self.assertNotIn(wt_path.resolve(), reg_after)
        finally:
            if cache_dir.exists():
                os.chmod(str(cache_dir), 0o755)
            if ro_file.exists():
                os.chmod(str(ro_file), 0o644)

    def test_deleted_repo_root_falls_back_to_repo_common_dir_and_dotgit(self) -> None:
        main_git_dir = (self.repo / ".git").resolve()

        # Simulate Swarm temporary linked worktree as repoRoot, which delegates two Codex worktrees
        swarm_wt = self.root / "swarm-workspace"
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "add", "--detach", str(swarm_wt), "HEAD"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        wt_with_common = asb.create_managed_worktree(
            swarm_wt, self.delegations_dir, "cdx-delroot-common"
        )
        wt_legacy = asb.create_managed_worktree(
            swarm_wt, self.delegations_dir, "cdx-delroot-legacy"
        )
        (wt_with_common / "dirty1.txt").write_text("dirty1\n", encoding="utf-8")
        (wt_legacy / "dirty2.txt").write_text("dirty2\n", encoding="utf-8")

        # Delete the Swarm workspace dir so manifest.repoRoot no longer exists!
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "remove", "--force", str(swarm_wt)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertFalse(swarm_wt.exists())

        # Case A: repoCommonDir present -> inspect & remove succeed via --git-dir=main_git_dir
        ok_insp_a, reason_insp_a = asb.inspect_managed_worktree_for_cleanup(
            swarm_wt,
            self.delegations_dir,
            "cdx-delroot-common",
            wt_with_common,
            force=True,
            repo_common_dir=main_git_dir,
        )
        self.assertTrue(ok_insp_a, reason_insp_a)
        ok_rm_a, reason_rm_a = asb.remove_managed_worktree(
            swarm_wt,
            self.delegations_dir,
            "cdx-delroot-common",
            wt_with_common,
            force=True,
            repo_common_dir=main_git_dir,
        )
        self.assertTrue(ok_rm_a, reason_rm_a)
        self.assertFalse(wt_with_common.exists())

        # Case B: legacy manifest (repoCommonDir=None) -> discovers main_git_dir from <workDir>/.git
        ok_insp_b_nf, reason_insp_b_nf = asb.inspect_managed_worktree_for_cleanup(
            swarm_wt,
            self.delegations_dir,
            "cdx-delroot-legacy",
            wt_legacy,
            force=False,
            repo_common_dir=None,
        )
        self.assertFalse(ok_insp_b_nf)
        self.assertEqual(reason_insp_b_nf, "dirty_worktree")

        ok_rm_b, reason_rm_b = asb.remove_managed_worktree(
            swarm_wt,
            self.delegations_dir,
            "cdx-delroot-legacy",
            wt_legacy,
            force=True,
            repo_common_dir=None,
        )
        self.assertTrue(ok_rm_b, reason_rm_b)
        self.assertFalse(wt_legacy.exists())

        # Verify main repo worktree list is completely tidy
        reg_after, _ = asb._list_registered_worktrees(self.repo.resolve(), timeout=10.0)
        assert reg_after is not None
        self.assertNotIn(wt_with_common.resolve(), reg_after)
        self.assertNotIn(wt_legacy.resolve(), reg_after)

    def test_deleted_parent_repo_force_fallback_and_nested_repo_case(self) -> None:
        import shutil as _shutil

        # Case 1: Nested git repo inside outer self.repo whose nested .git is later deleted
        nested_repo = _make_git_repo(self.repo / "subproj")
        wt_nested = asb.create_managed_worktree(
            nested_repo, self.delegations_dir, "cdx-nested-gone"
        )
        (wt_nested / "cache.bin").write_text("cached\n", encoding="utf-8")
        # Delete the nested .git directory (outer self.repo/.git still exists!)
        _shutil.rmtree(str(nested_repo / ".git"))

        # force=False MUST refuse
        ok_nf, _ = asb.remove_managed_worktree(
            nested_repo, self.delegations_dir, "cdx-nested-gone", wt_nested, force=False
        )
        self.assertFalse(ok_nf)
        self.assertTrue(wt_nested.is_dir())

        # force=True inspects and safely removes via bounded rmtree
        ok_i, r_i = asb.inspect_managed_worktree_for_cleanup(
            nested_repo, self.delegations_dir, "cdx-nested-gone", wt_nested, force=True
        )
        self.assertTrue(ok_i, r_i)
        ok_f, r_f = asb.remove_managed_worktree(
            nested_repo, self.delegations_dir, "cdx-nested-gone", wt_nested, force=True
        )
        self.assertTrue(ok_f, r_f)
        self.assertFalse(wt_nested.exists())

        # Case 2: Entire standalone parent repo deleted
        temp_repo = _make_git_repo(self.root / "ephemeral-repo")
        wt_eph = asb.create_managed_worktree(
            temp_repo, self.delegations_dir, "cdx-eph-gone"
        )
        _shutil.rmtree(str(temp_repo))
        ok_eph_nf, _ = asb.remove_managed_worktree(
            temp_repo, self.delegations_dir, "cdx-eph-gone", wt_eph, force=False
        )
        self.assertFalse(ok_eph_nf)
        self.assertTrue(wt_eph.is_dir())

        ok_eph_f, r_eph_f = asb.remove_managed_worktree(
            temp_repo, self.delegations_dir, "cdx-eph-gone", wt_eph, force=True
        )
        self.assertTrue(ok_eph_f, r_eph_f)
        self.assertFalse(wt_eph.exists())

    def test_remove_orphan_worktree_dir_prunes_parent_and_rejects_symlinks(self) -> None:
        wt_orphan = asb.create_managed_worktree(
            self.repo, self.delegations_dir, "cdx-orphan-01"
        )
        (wt_orphan / "scratch.txt").write_text("orphan\n", encoding="utf-8")

        ok_rm, reason_rm, common = asb.remove_orphan_worktree_dir(
            self.delegations_dir, "cdx-orphan-01"
        )
        self.assertTrue(ok_rm, reason_rm)
        self.assertEqual(common, (self.repo / ".git").resolve())
        self.assertFalse(wt_orphan.exists())
        reg_after, _ = asb._list_registered_worktrees(self.repo.resolve(), timeout=10.0)
        assert reg_after is not None
        self.assertNotIn(wt_orphan.resolve(), reg_after)

        # Symlink orphan MUST be rejected without deleting target
        target_dir = self.root / "do-not-delete"
        target_dir.mkdir()
        (target_dir / "keep.txt").write_text("safe\n", encoding="utf-8")
        sym_orphan = self.delegations_dir.resolve() / "worktrees" / "cdx-orphan-sym"
        sym_orphan.symlink_to(target_dir)
        ok_sym, reason_sym, _ = asb.remove_orphan_worktree_dir(
            self.delegations_dir, "cdx-orphan-sym"
        )
        self.assertFalse(ok_sym)
        self.assertEqual(reason_sym, "symlink_rejected")
        self.assertTrue((target_dir / "keep.txt").is_file())

    def test_p0_2_force_rmtree_handles_0000_subdir_and_0555_dir_with_symlink(self) -> None:
        wt_path = asb.create_managed_worktree(
            self.repo, self.delegations_dir, "cdx-p02-perms"
        )
        outside = self.root / "outside-symlink-target"
        outside.mkdir()
        outside_file = outside / "precious.txt"
        outside_file.write_text("do not modify or delete\n", encoding="utf-8")
        os.chmod(str(outside_file), 0o444)

        # (a) Unreadable 0o000 cache subdir containing an inner file
        unreadable_dir = wt_path / ".build" / "unreadable_dir"
        unreadable_dir.mkdir(parents=True)
        (unreadable_dir / "inner.o").write_text("obj\n", encoding="utf-8")
        os.chmod(str(unreadable_dir), 0o000)

        # (b) Read-only 0o555 cache subdir containing a symlink pointing outside the worktree
        ro_dir = wt_path / ".build" / "ro_framework"
        ro_dir.mkdir(parents=True)
        (ro_dir / "link_out").symlink_to(outside_file)
        os.chmod(str(ro_dir), 0o555)

        real_run = subprocess.run

        def _fail_wt_remove(cmd: List[str], *args: Any, **kwargs: Any) -> Any:
            if isinstance(cmd, list) and "worktree" in cmd and "remove" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 128, "", "fatal: forced fallback test"
                )
            return real_run(cmd, *args, **kwargs)

        try:
            with mock.patch.object(subprocess, "run", side_effect=_fail_wt_remove):
                ok, reason = asb.remove_managed_worktree(
                    self.repo, self.delegations_dir, "cdx-p02-perms", wt_path, force=True, prune_repo=True
                )
            self.assertTrue(ok, reason)
            self.assertEqual(reason, "removed")
            self.assertFalse(wt_path.exists())
            reg_after, err_after = asb._list_registered_worktrees(
                self.repo.resolve(), timeout=10.0
            )
            self.assertIsNone(err_after)
            assert reg_after is not None
            self.assertNotIn(wt_path.resolve(), reg_after)
            # External symlink target MUST remain completely untouched (including permissions!)
            self.assertTrue(outside_file.is_file())
            self.assertEqual(outside_file.read_text(encoding="utf-8"), "do not modify or delete\n")
            self.assertEqual(stat.S_IMODE(outside_file.stat().st_mode), 0o444)
        finally:
            if unreadable_dir.exists():
                os.chmod(str(unreadable_dir), 0o755)
            if ro_dir.exists():
                os.chmod(str(ro_dir), 0o755)
            if outside_file.exists():
                os.chmod(str(outside_file), 0o644)


class TestResumeWriterLockRetry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mock_bin = _write_executable(self.root / "mock-codex", MOCK_CODEX_SCRIPT)
        self.job_dir = self.root / "job"
        self.job_dir.mkdir()
        self.schema = json.loads((SRC_DIR / "result.schema.json").read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_env(self, scenario: str = "happy_full") -> Dict[str, str]:
        env = dict(os.environ)
        env["MOCK_SCENARIO"] = scenario
        env["MOCK_RECORD_FILE"] = str(self.root / "mock_record.jsonl")
        return env

    def _make_resume_cfg(
        self,
        job_id: str,
        *,
        delays: Tuple[float, ...] = (0.01, 0.01),
    ) -> asb.AppServerRoundConfig:
        jdir = self.root / job_id
        jdir.mkdir(exist_ok=True)
        return asb.AppServerRoundConfig(
            codex_bin=str(self.mock_bin),
            job_id=job_id,
            job_dir=jdir,
            round_num=2,
            cwd=str(self.root),
            prompt_text="Follow-up round",
            mode="yolo",
            thread_id="thr_mock_001",
            model="gpt-6.3-astra",
            effort="high",
            service_tier="default",
            output_schema=self.schema,
            resume_conflict_retry_delays=delays,
            env=self._make_env("happy_full"),
        )

    def test_transient_active_writer_conflict_recovers_after_retry(self) -> None:
        cfg = self._make_resume_cfg("cdx-retry-ok", delays=(0.01, 0.01, 0.01))
        orig_resume = asb.AppServerClient.thread_resume
        calls = {"n": 0}

        def _flaky_resume(client_self: Any, thread_id: str, *args: Any, **kwargs: Any):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise asb.AppServerRpcError(
                    -32600, f"thread {thread_id} already has an active writer"
                )
            return orig_resume(client_self, thread_id, *args, **kwargs)

        with mock.patch.object(asb.AppServerClient, "thread_resume", new=_flaky_resume):
            res = asb.run_app_server_round(cfg)

        self.assertEqual(calls["n"], 3)
        self.assertEqual(res.turn_status, "completed")
        self.assertTrue(res.ok)
        self.assertEqual(res.thread_id, "thr_mock_001")
        stream_lines = [
            json.loads(ln)
            for ln in (cfg.job_dir / "stream.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        retry_events = [e for e in stream_lines if e.get("type") == "thread.resume_retry"]
        self.assertEqual(len(retry_events), 2)
        self.assertEqual([e["attempt"] for e in retry_events], [1, 2])

    def test_persistent_active_writer_conflict_exhausts_retries_with_diagnostic(self) -> None:
        cfg = self._make_resume_cfg("cdx-retry-fail", delays=(0.01, 0.01))
        calls = {"n": 0}

        def _always_locked(_client_self: Any, thread_id: str, *args: Any, **kwargs: Any):
            calls["n"] += 1
            raise asb.AppServerRpcError(
                -32600, f"thread {thread_id} already has an active writer"
            )

        with mock.patch.object(asb.AppServerClient, "thread_resume", new=_always_locked):
            res = asb.run_app_server_round(cfg)

        self.assertEqual(calls["n"], 3)
        self.assertEqual(res.turn_status, "failed")
        self.assertFalse(res.ok)
        self.assertIsNotNone(res.error_message)
        assert res.error_message is not None
        self.assertIn("already has an active writer", res.error_message)
        self.assertIn("still locked after 3 attempts", res.error_message)
        self.assertIn("Codex", res.error_message)

    def test_active_writer_retry_aborts_immediately_on_external_stop(self) -> None:
        cfg = self._make_resume_cfg("cdx-retry-stop", delays=(3.0, 3.0))
        calls = {"n": 0}
        stopped = {"flag": False}

        def _locked_then_stop(_client_self: Any, thread_id: str, *args: Any, **kwargs: Any):
            calls["n"] += 1
            stopped["flag"] = True
            raise asb.AppServerRpcError(
                -32600, f"thread {thread_id} already has an active writer"
            )

        t0 = time.monotonic()
        with mock.patch.object(asb.AppServerClient, "thread_resume", new=_locked_then_stop):
            res = asb.run_app_server_round(
                cfg, is_externally_stopped=lambda: stopped["flag"]
            )
        elapsed = time.monotonic() - t0

        self.assertEqual(calls["n"], 1)
        self.assertEqual(res.turn_status, "stopped")
        self.assertIsNone(res.error_message)
        self.assertLess(elapsed, 2.0)

    def test_non_conflict_rpc_error_not_retried(self) -> None:
        cfg = self._make_resume_cfg("cdx-retry-other", delays=(0.01, 0.01))
        calls = {"n": 0}

        def _other_rpc_err(_client_self: Any, thread_id: str, *args: Any, **kwargs: Any):
            calls["n"] += 1
            raise asb.AppServerRpcError(-32600, f"thread {thread_id} not found")

        with mock.patch.object(asb.AppServerClient, "thread_resume", new=_other_rpc_err):
            res = asb.run_app_server_round(cfg)

        self.assertEqual(calls["n"], 1)
        self.assertEqual(res.turn_status, "failed")
        self.assertIn("not found", str(res.error_message))


if __name__ == "__main__":
    unittest.main()
