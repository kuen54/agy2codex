#!/usr/bin/env python3
"""Unit and mock-process integration tests for agy2codex."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Tuple
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
BIN_SHIM = REPO_ROOT / "bin" / "agy2codex"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import agy2codex as dc


def _write_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_git_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)
    return root


class TestTomlAndModels(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.codex_home = Path(self.tmp.name) / ".codex"
        self.codex_home.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_toml_top_level_parser_ignores_sections_and_comments(self) -> None:
        cfg = self.codex_home / "config.toml"
        cfg.write_text(
            textwrap.dedent(
                """
                # Top-level comment
                model = "gpt-6.2-sol" # inline comment
                model_reasoning_effort = 'ultra'
                notify = [
                  "/path/to/app",
                  "turn-ended"
                ]
                service_tier = "default"
                flag = true
                count = 42

                [projects."/tmp/foo"]
                model = "wrong-section-model"
                trust_level = "trusted"

                [desktop]
                model_reasoning_effort = "low"
                """
            ).strip()
            + "\n",
            encoding="utf-8",
        )
        parsed = dc.parse_toml_top_level(cfg)
        self.assertEqual(parsed["model"], "gpt-6.2-sol")
        self.assertEqual(parsed["model_reasoning_effort"], "ultra")
        self.assertEqual(parsed["service_tier"], "default")
        self.assertIs(parsed["flag"], True)
        self.assertEqual(parsed["count"], 42)
        self.assertNotIn("trust_level", parsed)

    def test_dynamic_aliases_and_inheritance(self) -> None:
        (self.codex_home / "config.toml").write_text(
            'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "ultra"\n',
            encoding="utf-8",
        )
        cache = {
            "models": [
                {
                    "slug": "gpt-6.9-sol",
                    "display_name": "Hidden Sol",
                    "visibility": "hide",
                    "priority": 0,
                    "default_reasoning_level": "low",
                    "supported_reasoning_levels": [{"effort": "low"}, {"effort": "ultra"}],
                },
                {
                    "slug": "gpt-6.3-astra",
                    "display_name": "GPT-6.3-Astra",
                    "visibility": "list",
                    "priority": 1,
                    "default_reasoning_level": "low",
                    "supported_reasoning_levels": [
                        {"effort": "low"},
                        {"effort": "medium"},
                        {"effort": "high"},
                        {"effort": "ultra"},
                    ],
                },
                {
                    "slug": "gpt-6.2-sol",
                    "display_name": "GPT-6.2-Sol",
                    "visibility": "list",
                    "priority": 2,
                    "default_reasoning_level": "low",
                    "supported_reasoning_levels": [
                        {"effort": "low"},
                        {"effort": "high"},
                        {"effort": "ultra"},
                    ],
                },
                {
                    "slug": "gpt-6.1-terra",
                    "display_name": "GPT-6.1-Terra",
                    "visibility": "list",
                    "priority": 4,
                    "default_reasoning_level": "low",
                    "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}, {"effort": "ultra"}],
                },
                {
                    "slug": "gpt-6-luna",
                    "display_name": "GPT-6-Luna",
                    "visibility": "list",
                    "priority": 8,
                    "default_reasoning_level": "medium",
                    "supported_reasoning_levels": [
                        {"effort": "low"},
                        {"effort": "medium"},
                        {"effort": "high"},
                        {"effort": "max"},
                    ],
                },
                {
                    "slug": "gpt-5.6-luna",
                    "display_name": "GPT-5.6-Luna",
                    "visibility": "list",
                    "priority": 11,
                    "default_reasoning_level": "medium",
                    "supported_reasoning_levels": [{"effort": "low"}, {"effort": "max"}],
                },
            ]
        }
        (self.codex_home / "models_cache.json").write_text(
            json.dumps(cache), encoding="utf-8"
        )

        info = dc.load_models_info(self.codex_home)
        # Hidden gpt-6.9-sol must NOT win the 'sol' alias
        self.assertEqual(info["aliases"]["sol"], "gpt-6.2-sol")
        self.assertEqual(info["aliases"]["astra"], "gpt-6.3-astra")
        self.assertEqual(info["aliases"]["terra"], "gpt-6.1-terra")
        self.assertEqual(info["aliases"]["luna"], "gpt-6-luna")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY2CODEX_DEFAULT_MODEL", None)
            os.environ.pop("DELEGATE_CODEX_DEFAULT_MODEL", None)
            os.environ.pop("AGY2CODEX_DEFAULT_SERVICE_TIER", None)
            os.environ.pop("DELEGATE_CODEX_DEFAULT_SERVICE_TIER", None)
            os.environ.pop("AGY2CODEX_ALLOW_UNKNOWN_MODEL", None)
            os.environ.pop("DELEGATE_CODEX_ALLOW_UNKNOWN_MODEL", None)

            info = dc.load_models_info(self.codex_home)
            self.assertEqual(info["defaultModel"], "gpt-6.3-astra")
            self.assertEqual(info["codexConfigModel"], "gpt-6.2-sol")
            self.assertEqual(info["defaultEffort"], "ultra")
            self.assertEqual(info["defaultServiceTier"], "default")
            self.assertIsNone(info["codexConfigServiceTier"])

            # Omitted --model uses delegate-codex default (gpt-6.3-astra) explicitly via -m,
            # while inheriting config.toml's reasoning effort ('ultra') cleanly.
            res_default = dc.resolve_model_and_effort(None, None, self.codex_home)
            self.assertEqual(res_default["effectiveModel"], "gpt-6.3-astra")
            self.assertEqual(res_default["effectiveEffort"], "ultra")
            self.assertEqual(res_default["cliModel"], "gpt-6.3-astra")
            self.assertIsNone(res_default["cliEffort"])
            self.assertFalse(res_default["inheritedModel"])
            self.assertTrue(res_default["inheritedEffort"])

            # Explicit --model config / inherit falls back to config.toml's model without -m
            for sentinel in ("config", "inherit", "CONFIG"):
                res_cfg = dc.resolve_model_and_effort(sentinel, None, self.codex_home)
                self.assertEqual(res_cfg["effectiveModel"], "gpt-6.2-sol")
                self.assertEqual(res_cfg["effectiveEffort"], "ultra")
                self.assertIsNone(res_cfg["cliModel"])
                self.assertIsNone(res_cfg["cliEffort"])
                self.assertTrue(res_cfg["inheritedModel"])
                self.assertTrue(res_cfg["inheritedEffort"])

            # Explicit alias + effort
            res_astra = dc.resolve_model_and_effort("astra", "high", self.codex_home)
            self.assertEqual(res_astra["effectiveModel"], "gpt-6.3-astra")
            self.assertEqual(res_astra["effectiveEffort"], "high")
            self.assertEqual(res_astra["cliModel"], "gpt-6.3-astra")
            self.assertEqual(res_astra["cliEffort"], "high")

            # Explicit unsupported effort raises ValueError
            with self.assertRaises(ValueError):
                dc.resolve_model_and_effort("luna", "ultra", self.codex_home)

            # Explicit model switch where config default 'ultra' is unsupported clamps cleanly
            res_luna = dc.resolve_model_and_effort("luna", None, self.codex_home)
            self.assertEqual(res_luna["effectiveModel"], "gpt-6-luna")
            self.assertEqual(res_luna["effectiveEffort"], "max")
            self.assertEqual(res_luna["cliEffort"], "max")

            # Unknown model raises ValueError
            with self.assertRaises(ValueError):
                dc.resolve_model_and_effort("nonexistent", None, self.codex_home)

    def test_default_model_env_override_and_effort_clamping(self) -> None:
        (self.codex_home / "config.toml").write_text(
            'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "ultra"\n',
            encoding="utf-8",
        )
        cache = {
            "models": [
                {
                    "slug": "gpt-6.3-astra",
                    "display_name": "GPT-6.3-Astra",
                    "visibility": "list",
                    "priority": 1,
                    "default_reasoning_level": "medium",
                    "supported_reasoning_levels": [
                        {"effort": "low"},
                        {"effort": "medium"},
                        {"effort": "high"},
                        {"effort": "ultra"},
                    ],
                },
                {
                    "slug": "gpt-6.2-sol",
                    "display_name": "GPT-6.2-Sol",
                    "visibility": "list",
                    "priority": 2,
                    "default_reasoning_level": "low",
                    "supported_reasoning_levels": [
                        {"effort": "low"},
                        {"effort": "high"},
                        {"effort": "ultra"},
                    ],
                },
                {
                    "slug": "gpt-6-luna",
                    "display_name": "GPT-6-Luna",
                    "visibility": "list",
                    "priority": 8,
                    "default_reasoning_level": "medium",
                    "supported_reasoning_levels": [
                        {"effort": "low"},
                        {"effort": "medium"},
                        {"effort": "high"},
                        {"effort": "max"},
                    ],
                },
            ]
        }
        (self.codex_home / "models_cache.json").write_text(
            json.dumps(cache), encoding="utf-8"
        )

        # DELEGATE_CODEX_DEFAULT_MODEL=sol overrides default to gpt-6.2-sol with explicit -m
        with mock.patch.dict(os.environ, {"DELEGATE_CODEX_DEFAULT_MODEL": "sol"}, clear=False):
            os.environ.pop("AGY2CODEX_DEFAULT_MODEL", None)
            info = dc.load_models_info(self.codex_home)
            self.assertEqual(info["defaultModel"], "gpt-6.2-sol")
            self.assertEqual(info["codexConfigModel"], "gpt-6.2-sol")
            res = dc.resolve_model_and_effort(None, None, self.codex_home)
            self.assertEqual(res["effectiveModel"], "gpt-6.2-sol")
            self.assertEqual(res["cliModel"], "gpt-6.2-sol")
            self.assertEqual(res["effectiveEffort"], "ultra")
            self.assertIsNone(res["cliEffort"])

        # DELEGATE_CODEX_DEFAULT_MODEL=luna clamps inherited config effort 'ultra' -> 'max'
        with mock.patch.dict(os.environ, {"DELEGATE_CODEX_DEFAULT_MODEL": "luna"}, clear=False):
            os.environ.pop("AGY2CODEX_DEFAULT_MODEL", None)
            info = dc.load_models_info(self.codex_home)
            self.assertEqual(info["defaultModel"], "gpt-6-luna")
            self.assertEqual(info["codexConfigModel"], "gpt-6.2-sol")
            res = dc.resolve_model_and_effort(None, None, self.codex_home)
            self.assertEqual(res["effectiveModel"], "gpt-6-luna")
            self.assertEqual(res["cliModel"], "gpt-6-luna")
            self.assertEqual(res["effectiveEffort"], "max")
            self.assertEqual(res["cliEffort"], "max")
            self.assertIsNotNone(res["adjustedEffortReason"])

        # DELEGATE_CODEX_DEFAULT_MODEL=config or inherit falls back to config.toml without -m
        for sentinel in ("config", "inherit"):
            with mock.patch.dict(os.environ, {"DELEGATE_CODEX_DEFAULT_MODEL": sentinel}, clear=False):
                os.environ.pop("AGY2CODEX_DEFAULT_MODEL", None)
                info = dc.load_models_info(self.codex_home)
                self.assertEqual(info["defaultModel"], "gpt-6.2-sol")
                self.assertEqual(info["codexConfigModel"], "gpt-6.2-sol")
                res = dc.resolve_model_and_effort(None, None, self.codex_home)
                self.assertEqual(res["effectiveModel"], "gpt-6.2-sol")
                self.assertIsNone(res["cliModel"])
                self.assertTrue(res["inheritedModel"])
                self.assertEqual(res["effectiveEffort"], "ultra")
                self.assertIsNone(res["cliEffort"])

        # Unknown env override fails fast when models_cache.json is present
        with mock.patch.dict(os.environ, {"DELEGATE_CODEX_DEFAULT_MODEL": "nonexistent"}, clear=False):
            os.environ.pop("AGY2CODEX_DEFAULT_MODEL", None)
            with self.assertRaises(ValueError):
                dc.resolve_model_and_effort(None, None, self.codex_home)

        # Default gpt-6.3-astra also clamps inherited effort if config.toml specifies an unsupported level
        (self.codex_home / "config.toml").write_text(
            'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "persistent"\n',
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY2CODEX_DEFAULT_MODEL", None)
            os.environ.pop("DELEGATE_CODEX_DEFAULT_MODEL", None)
            res = dc.resolve_model_and_effort(None, None, self.codex_home)
            self.assertEqual(res["effectiveModel"], "gpt-6.3-astra")
            self.assertEqual(res["cliModel"], "gpt-6.3-astra")
            self.assertEqual(res["effectiveEffort"], "ultra")
            self.assertEqual(res["cliEffort"], "ultra")
            self.assertIsNotNone(res["adjustedEffortReason"])

    def test_service_tier_resolution_and_env_override(self) -> None:
        (self.codex_home / "config.toml").write_text(
            'model = "gpt-6.3-astra"\nmodel_reasoning_effort = "high"\nservice_tier = "priority"\n',
            encoding="utf-8",
        )
        cache = {
            "models": [
                {
                    "slug": "gpt-6.3-astra",
                    "display_name": "GPT-6.3-Astra",
                    "visibility": "list",
                    "priority": 1,
                    "default_reasoning_level": "medium",
                    "supported_reasoning_levels": [{"effort": "high"}],
                    "service_tiers": [
                        {"id": "priority", "name": "Fast", "description": "2x speed"}
                    ],
                },
            ]
        }
        (self.codex_home / "models_cache.json").write_text(
            json.dumps(cache), encoding="utf-8"
        )

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY2CODEX_DEFAULT_SERVICE_TIER", None)
            os.environ.pop("DELEGATE_CODEX_DEFAULT_SERVICE_TIER", None)

            # Default must be Fast OFF ("default"), overriding config.toml's "priority"
            info = dc.load_models_info(self.codex_home)
            self.assertEqual(info["defaultServiceTier"], "default")
            self.assertEqual(info["codexConfigServiceTier"], "priority")

            res_default = dc.resolve_service_tier(None, codex_home=self.codex_home)
            self.assertEqual(res_default["effectiveServiceTier"], "default")
            self.assertEqual(res_default["cliServiceTier"], "default")
            self.assertFalse(res_default["inheritedServiceTier"])

            # Opt-in --fast / fast / priority -> "priority"
            for res in (
                dc.resolve_service_tier(None, fast=True, codex_home=self.codex_home),
                dc.resolve_service_tier("fast", codex_home=self.codex_home),
                dc.resolve_service_tier("FAST", codex_home=self.codex_home),
                dc.resolve_service_tier("priority", codex_home=self.codex_home),
            ):
                self.assertEqual(res["effectiveServiceTier"], "priority")
                self.assertEqual(res["cliServiceTier"], "priority")
                self.assertFalse(res["inheritedServiceTier"])

            # --no-fast and standard/default/off/none -> "default"
            for res in (
                dc.resolve_service_tier(None, no_fast=True, codex_home=self.codex_home),
                dc.resolve_service_tier("standard", codex_home=self.codex_home),
                dc.resolve_service_tier("default", codex_home=self.codex_home),
                dc.resolve_service_tier("off", codex_home=self.codex_home),
                dc.resolve_service_tier("none", codex_home=self.codex_home),
            ):
                self.assertEqual(res["effectiveServiceTier"], "default")
                self.assertEqual(res["cliServiceTier"], "default")
                self.assertFalse(res["inheritedServiceTier"])

            # flex -> "flex"
            res_flex = dc.resolve_service_tier("flex", codex_home=self.codex_home)
            self.assertEqual(res_flex["effectiveServiceTier"], "flex")
            self.assertEqual(res_flex["cliServiceTier"], "flex")
            self.assertFalse(res_flex["inheritedServiceTier"])

            # config / inherit -> inherits config.toml without CLI flag
            for sentinel in ("config", "inherit", "CONFIG"):
                res_cfg = dc.resolve_service_tier(sentinel, codex_home=self.codex_home)
                self.assertEqual(res_cfg["effectiveServiceTier"], "priority")
                self.assertIsNone(res_cfg["cliServiceTier"])
                self.assertTrue(res_cfg["inheritedServiceTier"])

            # Conflicting flags or unknown tier raise ValueError
            with self.assertRaises(ValueError):
                dc.resolve_service_tier(None, fast=True, no_fast=True, codex_home=self.codex_home)
            with self.assertRaises(ValueError):
                dc.resolve_service_tier("flex", fast=True, codex_home=self.codex_home)
            with self.assertRaises(ValueError):
                dc.resolve_service_tier("priority", no_fast=True, codex_home=self.codex_home)
            with self.assertRaises(ValueError):
                dc.resolve_service_tier("bogus-tier", codex_home=self.codex_home)

        # DELEGATE_CODEX_DEFAULT_SERVICE_TIER env overrides (legacy fallback)
        with mock.patch.dict(os.environ, {"DELEGATE_CODEX_DEFAULT_SERVICE_TIER": "fast"}, clear=False):
            os.environ.pop("AGY2CODEX_DEFAULT_SERVICE_TIER", None)
            info = dc.load_models_info(self.codex_home)
            self.assertEqual(info["defaultServiceTier"], "priority")
            self.assertEqual(info["codexConfigServiceTier"], "priority")
            res = dc.resolve_service_tier(None, codex_home=self.codex_home)
            self.assertEqual(res["effectiveServiceTier"], "priority")
            self.assertEqual(res["cliServiceTier"], "priority")
            # Explicit --no-fast overrides env fast back to default
            res_nf = dc.resolve_service_tier(None, no_fast=True, codex_home=self.codex_home)
            self.assertEqual(res_nf["effectiveServiceTier"], "default")
            self.assertEqual(res_nf["cliServiceTier"], "default")

        for val, expected in (
            ("priority", "priority"),
            ("flex", "flex"),
            ("standard", "default"),
            ("default", "default"),
            ("off", "default"),
            ("none", "default"),
        ):
            with mock.patch.dict(os.environ, {"DELEGATE_CODEX_DEFAULT_SERVICE_TIER": val}, clear=False):
                os.environ.pop("AGY2CODEX_DEFAULT_SERVICE_TIER", None)
                info = dc.load_models_info(self.codex_home)
                self.assertEqual(info["defaultServiceTier"], expected)
                res = dc.resolve_service_tier(None, codex_home=self.codex_home)
                self.assertEqual(res["effectiveServiceTier"], expected)
                self.assertEqual(res["cliServiceTier"], expected)

        for sentinel in ("config", "inherit"):
            with mock.patch.dict(os.environ, {"DELEGATE_CODEX_DEFAULT_SERVICE_TIER": sentinel}, clear=False):
                os.environ.pop("AGY2CODEX_DEFAULT_SERVICE_TIER", None)
                info = dc.load_models_info(self.codex_home)
                self.assertEqual(info["defaultServiceTier"], "priority")
                res = dc.resolve_service_tier(None, codex_home=self.codex_home)
                self.assertEqual(res["effectiveServiceTier"], "priority")
                self.assertIsNone(res["cliServiceTier"])
                self.assertTrue(res["inheritedServiceTier"])

        with mock.patch.dict(os.environ, {"DELEGATE_CODEX_DEFAULT_SERVICE_TIER": "nonexistent"}, clear=False):
            os.environ.pop("AGY2CODEX_DEFAULT_SERVICE_TIER", None)
            with self.assertRaises(ValueError):
                dc.resolve_service_tier(None, codex_home=self.codex_home)


class TestCommandBuildersAndLineage(unittest.TestCase):
    def test_build_exec_cmd_modes_and_forbidden_flags(self) -> None:
        yolo_cmd = dc.build_codex_exec_cmd(
            codex_bin="/usr/local/bin/codex",
            work_dir="/tmp/repo",
            mode="yolo",
            schema_path=Path("/tmp/schema.json"),
            result_path=Path("/tmp/res.json"),
            cli_model=None,
            cli_effort=None,
            worktree=False,
            is_git_repo=True,
            images=["/tmp/a.png"],
        )
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", yolo_cmd)
        self.assertNotIn("--ephemeral", yolo_cmd)
        self.assertNotIn("--full-auto", yolo_cmd)
        self.assertNotIn("-m", yolo_cmd)
        self.assertIn("-i", yolo_cmd)
        # -i must precede --json so clap never swallows positional '-'
        self.assertLess(yolo_cmd.index("-i"), yolo_cmd.index("--json"))

        ws_cmd = dc.build_codex_exec_cmd(
            codex_bin="/usr/local/bin/codex",
            work_dir="/tmp/repo",
            mode="workspace",
            schema_path=Path("/tmp/schema.json"),
            result_path=Path("/tmp/res.json"),
            cli_model="gpt-6.3-astra",
            cli_effort="high",
            worktree=True,
            is_git_repo=True,
            images=[],
        )
        self.assertIn("--sandbox", ws_cmd)
        self.assertIn("workspace-write", ws_cmd)
        self.assertIn('approval_policy="never"', ws_cmd)
        self.assertIn("--worktree", ws_cmd)
        self.assertIn("-m", ws_cmd)
        self.assertIn("gpt-6.3-astra", ws_cmd)
        self.assertIn('model_reasoning_effort="high"', ws_cmd)
        self.assertNotIn("--ephemeral", ws_cmd)
        self.assertNotIn("--full-auto", ws_cmd)
        self.assertFalse(any("service_tier=" in a for a in ws_cmd))

        tier_cmd = dc.build_codex_exec_cmd(
            codex_bin="/usr/local/bin/codex",
            work_dir="/tmp/repo",
            mode="yolo",
            schema_path=Path("/tmp/schema.json"),
            result_path=Path("/tmp/res.json"),
            cli_model="gpt-6.3-astra",
            cli_effort=None,
            worktree=False,
            is_git_repo=True,
            images=["/tmp/a.png"],
            cli_service_tier="default",
        )
        self.assertIn('service_tier="default"', tier_cmd)
        self.assertLess(tier_cmd.index('service_tier="default"'), tier_cmd.index("-i"))

    def test_build_resume_cmd_workspace_uses_config_sandbox(self) -> None:
        cmd = dc.build_codex_resume_cmd(
            codex_bin="/usr/local/bin/codex",
            thread_id="01999-tid",
            mode="workspace",
            schema_path=Path("/tmp/schema.json"),
            result_path=Path("/tmp/res.json"),
            cli_model=None,
            cli_effort="low",
            is_git_repo=True,
            images=[],
            cli_service_tier="priority",
        )
        self.assertEqual(cmd[:3], ["/usr/local/bin/codex", "exec", "resume"])
        self.assertIn('approval_policy="never"', cmd)
        self.assertIn('sandbox_mode="workspace-write"', cmd)
        self.assertIn('service_tier="priority"', cmd)
        self.assertNotIn("--sandbox", cmd)
        self.assertEqual(cmd[-2:], ["01999-tid", "-"])

    def test_parent_lineage_env_and_fallback(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "ANTIGRAVITY_CONVERSATION_ID": "conv-child-1",
                "ANTIGRAVITY_ROOT_CONVERSATION_ID": "conv-root-0",
            },
            clear=False,
        ):
            p, r = dc.resolve_parent_lineage(None, None)
            self.assertEqual(p, "conv-child-1")
            self.assertEqual(r, "conv-root-0")

            p2, r2 = dc.resolve_parent_lineage("explicit-p", None)
            self.assertEqual(p2, "explicit-p")
            self.assertEqual(r2, "explicit-p")

        with mock.patch.dict(os.environ, {}, clear=True):
            p3, r3 = dc.resolve_parent_lineage("cli-p", "cli-r")
            self.assertEqual(p3, "cli-p")
            self.assertEqual(r3, "cli-r")


class TestRepoLockAndJsonlParsing(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.delegations = Path(self.tmp.name) / "delegations"
        self.delegations.mkdir()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_single_writer_lock_blocks_live_and_recovers_stale(self) -> None:
        # Live holder = current process PID
        dc.acquire_repo_lock(self.delegations, str(self.repo), "job-1", owner_pid=os.getpid())

        with self.assertRaises(dc.RepoLockError) as ctx:
            dc.acquire_repo_lock(self.delegations, str(self.repo), "job-2", owner_pid=os.getpid())
        self.assertEqual(ctx.exception.blocking_job_id, "job-1")

        # Another job cannot release job-1's lock
        self.assertFalse(dc.release_repo_lock(self.delegations, str(self.repo), "job-2"))
        self.assertTrue(dc.release_repo_lock(self.delegations, str(self.repo), "job-1"))

        # Simulate stale lock with guaranteed-dead PID
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        dc.atomic_write_json(
            lock_path,
            {
                "jobId": "job-dead",
                "repoRoot": os.path.realpath(str(self.repo)),
                "ownerPid": 99999999,
                "supervisorPid": 99999999,
                "childPid": None,
                "acquiredAt": dc.now_iso(),
            },
        )
        acquired = dc.acquire_repo_lock(
            self.delegations, str(self.repo), "job-3", owner_pid=os.getpid()
        )
        self.assertEqual(acquired["jobId"], "job-3")
        self.assertEqual(acquired["recoveredStaleFrom"], "job-dead")

    def test_jsonl_event_extractors(self) -> None:
        ev_tid = {"type": "thread.started", "thread_id": "01a2-thread-uuid"}
        self.assertEqual(dc.extract_thread_id_from_event(ev_tid), "01a2-thread-uuid")

        ev_cmd = {
            "type": "item.started",
            "item": {
                "id": "item_1",
                "type": "command_execution",
                "command": '/bin/zsh -lc "swift test --filter CoreTests"',
            },
        }
        self.assertEqual(
            dc.extract_last_tool_from_event(ev_cmd), "cmd: swift test --filter CoreTests"
        )

        ev_file = {
            "type": "item.completed",
            "item": {
                "id": "item_2",
                "type": "file_change",
                "changes": [
                    {"path": "/repo/src/Button.tsx", "kind": "update"},
                    {"path": "/repo/src/Button.css", "kind": "add"},
                ],
            },
        }
        self.assertEqual(dc.extract_last_tool_from_event(ev_file), "edit: Button.tsx (+1)")

        ev_mcp = {
            "type": "item.started",
            "item": {"id": "item_3", "type": "mcp_tool_call", "server": "playwright", "tool": "navigate"},
        }
        self.assertEqual(dc.extract_last_tool_from_event(ev_mcp), "mcp: playwright.navigate")

        ev_reason = {
            "type": "item.updated",
            "item": {"id": "item_4", "type": "reasoning", "text": "Checking diff"},
        }
        self.assertEqual(dc.extract_last_tool_from_event(ev_reason), "thinking: Checking diff")

        ev_err = {"type": "turn.failed", "error": {"message": "Rate limit exceeded"}}
        self.assertEqual(dc.extract_error_from_event(ev_err), "Rate limit exceeded")

    def test_result_validation_4_status_contract(self) -> None:
        for st in ("done", "need_parent_input", "blocked", "failed"):
            ok, parsed, err = dc.validate_result_payload(
                {
                    "status": st,
                    "summary": "ok",
                    "files_changed": [],
                    "verification": [],
                    "question_for_parent": "q?" if st == "need_parent_input" else None,
                    "options": ["A", "B"] if st == "need_parent_input" else [],
                    "blocker_reason": "blocked" if st in ("blocked", "failed") else None,
                }
            )
            self.assertTrue(ok, err)
            self.assertIsNotNone(parsed)

        ok_bad, _, _ = dc.validate_result_payload({"status": "unknown", "summary": "x"})
        self.assertFalse(ok_bad)


class TestMockCodexLifecycle(unittest.TestCase):
    """End-to-end supervisor tests using a fast deterministic fake codex binary."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.delegations = self.root / "delegations"
        self.codex_home = self.root / ".codex"
        self.codex_home.mkdir()
        (self.codex_home / "config.toml").write_text(
            'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "low"\n', encoding="utf-8"
        )
        (self.codex_home / "models_cache.json").write_text(
            json.dumps(
                {
                    "models": [
                        {
                            "slug": "gpt-6.3-astra",
                            "display_name": "GPT-6.3-Astra",
                            "visibility": "list",
                            "priority": 1,
                            "default_reasoning_level": "low",
                            "supported_reasoning_levels": [
                                {"effort": "low"},
                                {"effort": "high"},
                                {"effort": "ultra"},
                                {"effort": "persistent"},
                            ],
                        },
                        {
                            "slug": "gpt-6.2-sol",
                            "display_name": "GPT-6.2-Sol",
                            "visibility": "list",
                            "priority": 2,
                            "default_reasoning_level": "low",
                            "supported_reasoning_levels": [
                                {"effort": "low"},
                                {"effort": "high"},
                                {"effort": "ultra"},
                            ],
                        },
                        {
                            "slug": "gpt-6-luna",
                            "display_name": "GPT-6-Luna",
                            "visibility": "list",
                            "priority": 3,
                            "default_reasoning_level": "medium",
                            "supported_reasoning_levels": [
                                {"effort": "low"},
                                {"effort": "medium"},
                                {"effort": "high"},
                                {"effort": "max"},
                            ],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.repo = _make_git_repo(self.root / "repo")
        self.fake_codex = self._create_fake_codex(self.root / "fake-codex")
        self.base_env = os.environ.copy()
        for k in (
            "AGY2CODEX_DEFAULT_MODEL",
            "DELEGATE_CODEX_DEFAULT_MODEL",
            "AGY2CODEX_DEFAULT_SERVICE_TIER",
            "DELEGATE_CODEX_DEFAULT_SERVICE_TIER",
            "AGY2CODEX_DIR",
            "DELEGATE_CODEX_DIR",
            "AGY2CODEX_ALLOW_UNKNOWN_MODEL",
            "DELEGATE_CODEX_ALLOW_UNKNOWN_MODEL",
        ):
            self.base_env.pop(k, None)
        self.base_env.update(
            {
                "CODEX_BIN": str(self.fake_codex),
                "CODEX_HOME": str(self.codex_home),
                "AGY2CODEX_DIR": str(self.delegations),
                "ANTIGRAVITY_CONVERSATION_ID": "agy-conv-parent",
                "ANTIGRAVITY_ROOT_CONVERSATION_ID": "agy-conv-root",
            }
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _create_fake_codex(self, path: Path) -> Path:
        script = textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json, os, signal, subprocess, sys, time
            from datetime import datetime
            from pathlib import Path

            args = sys.argv[1:]
            is_resume = len(args) >= 2 and args[0] == "exec" and args[1] == "resume"
            is_worktree = "--worktree" in args
            out_file = None
            cd_dir = os.getcwd()
            i = 0
            while i < len(args):
                if args[i] == "-o" and i + 1 < len(args):
                    out_file = args[i + 1]
                    i += 2
                elif args[i] == "-C" and i + 1 < len(args):
                    cd_dir = args[i + 1]
                    i += 2
                else:
                    i += 1

            prompt = sys.stdin.read()
            tid = "01999999-0000-7000-8000-000000000001"
            codex_home = Path(os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex")))

            active_dir = Path(cd_dir)
            if is_worktree and not is_resume:
                wt_dir = codex_home / "worktrees" / "abcd" / active_dir.name
                wt_dir.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(
                    ["git", "-C", str(active_dir), "worktree", "add", "--detach", str(wt_dir), "HEAD"],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                active_dir = wt_dir
                # Persist rollout session_meta JSONL with worktree cwd, matching real codex-cli
                now_local = datetime.now()
                sess_dir = (
                    codex_home
                    / "sessions"
                    / f"{now_local.year:04d}"
                    / f"{now_local.month:02d}"
                    / f"{now_local.day:02d}"
                )
                sess_dir.mkdir(parents=True, exist_ok=True)
                rollout = sess_dir / f"rollout-{now_local.strftime('%Y-%m-%dT%H-%M-%S')}-{tid}.jsonl"
                rollout.write_text(
                    json.dumps({"type": "session_meta", "payload": {"id": tid, "cwd": str(active_dir)}}) + "\\n",
                    encoding="utf-8",
                )

            if "MODE:DUMP_ENV:" in prompt:
                for line in prompt.splitlines():
                    if line.startswith("MODE:DUMP_ENV:"):
                        dump_path = Path(line.split("MODE:DUMP_ENV:", 1)[1].strip())
                        dump_path.write_text(json.dumps(dict(os.environ)), encoding="utf-8")
                        break

            if "MODE:DUMP_ARGS:" in prompt:
                for line in prompt.splitlines():
                    if line.startswith("MODE:DUMP_ARGS:"):
                        dump_path = Path(line.split("MODE:DUMP_ARGS:", 1)[1].strip())
                        dump_path.write_text(json.dumps(args), encoding="utf-8")
                        break

            print(json.dumps({"type": "thread.started", "thread_id": tid}), flush=True)
            print(json.dumps({"type": "turn.started"}), flush=True)

            if "MODE:IGNORE_SIGNALS" in prompt:
                signal.signal(signal.SIGINT, signal.SIG_IGN)
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                time.sleep(30)
                sys.exit(0)

            if "MODE:SLEEP_TAKEOVER" in prompt:
                def _on_sigint(signum, frame):
                    # Simulate non-zero SIGINT exit like real codex
                    sys.exit(130)
                signal.signal(signal.SIGINT, _on_sigint)
                print(json.dumps({
                    "type": "item.started",
                    "item": {"id": "item_1", "type": "command_execution", "command": "/bin/zsh -lc \\"sleep 30\\""}
                }), flush=True)
                time.sleep(30)
                sys.exit(0)

            if "MODE:WORKTREE_2ROUND" in prompt and not is_resume:
                # Modify tracked README.md inside worktree before asking parent
                (active_dir / "README.md").write_text("hello\\nworktree-round1\\n", encoding="utf-8")
                result = {
                    "status": "need_parent_input",
                    "summary": "Edited README.md in worktree; need confirmation for wt.txt",
                    "files_changed": ["README.md"],
                    "verification": [],
                    "question_for_parent": "Should I also create wt.txt?",
                    "options": ["yes", "no"],
                    "blocker_reason": None,
                }
                Path(out_file).write_text(json.dumps(result), encoding="utf-8")
                print(json.dumps({"type": "turn.completed"}), flush=True)
                sys.exit(0)

            if "MODE:ASK_PARENT" in prompt and not is_resume:
                result = {
                    "status": "need_parent_input",
                    "summary": "Need confirmation on file name",
                    "files_changed": [],
                    "verification": [],
                    "question_for_parent": "Should I name the file alpha.txt or beta.txt?",
                    "options": ["alpha.txt", "beta.txt"],
                    "blocker_reason": None,
                }
                Path(out_file).write_text(json.dumps(result), encoding="utf-8")
                print(json.dumps({"type": "turn.completed"}), flush=True)
                sys.exit(0)

            # Default done path (or resume path)
            if "CREATE_WT_TXT" in prompt:
                (active_dir / "wt.txt").write_text("from-worktree-resume\\n", encoding="utf-8")
                (active_dir / "README.md").write_text("hello\\nworktree-round1\\nworktree-round2\\n", encoding="utf-8")
                target_name = "wt.txt"
            else:
                target_name = "beta.txt" if "beta.txt" in prompt else "created.txt"
                (active_dir / target_name).write_text("done-content\\n", encoding="utf-8")
            print(json.dumps({
                "type": "item.completed",
                "item": {"id": "item_1", "type": "file_change", "changes": [{"path": target_name, "kind": "add"}]}
            }), flush=True)
            result = {
                "status": "done",
                "summary": f"Created {target_name} in {os.path.realpath(str(active_dir))}",
                "files_changed": [target_name],
                "verification": [{"command": f"test -f {target_name}", "passed": True, "output_excerpt": "ok"}],
                "question_for_parent": None,
                "options": [],
                "blocker_reason": None,
            }
            Path(out_file).write_text(json.dumps(result), encoding="utf-8")
            print(json.dumps({"type": "turn.completed"}), flush=True)
            sys.exit(0)
            """
        )
        return _write_executable(path, script)

    def _run_cli(self, *args: str, env_override: Optional[dict] = None) -> Tuple[int, dict]:
        env = self.base_env if env_override is None else env_override
        proc = subprocess.run(
            [sys.executable, str(SRC_DIR / "agy2codex.py"), *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
            check=False,
        )
        data = json.loads(proc.stdout) if proc.stdout.strip() else {}
        return proc.returncode, data

    def test_happy_path_start_wait_manifest_schema(self) -> None:
        rc, started = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "Create created.txt", "--title", "Happy test"
        )
        self.assertEqual(rc, 0, started)
        job_id = started["jobId"]
        self.assertEqual(started["childThreadId"], "01999999-0000-7000-8000-000000000001")

        rc_wait, waited = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_wait, 0, waited)
        self.assertEqual(waited["state"], "done")
        self.assertEqual(waited["result"]["status"], "done")
        self.assertIn("created.txt", waited["gitStatus"])

        m = waited["manifest"]
        required_keys = [
            "schemaVersion",
            "harness",
            "jobId",
            "parentConversationId",
            "rootConversationId",
            "parentSource",
            "childSource",
            "childThreadId",
            "childPid",
            "supervisorPid",
            "repoRoot",
            "workDir",
            "isWorktree",
            "baseCommit",
            "title",
            "model",
            "effort",
            "serviceTier",
            "mode",
            "round",
            "state",
            "lastTool",
            "lastEventAt",
            "startedAt",
            "endedAt",
            "errorSummary",
            "takeoverCommand",
        ]
        for k in required_keys:
            self.assertIn(k, m, f"Missing manifest key: {k}")
        self.assertEqual(m["schemaVersion"], 1)
        self.assertEqual(m["harness"], "agy2codex")
        self.assertEqual(started["harness"], "agy2codex")
        self.assertEqual(m["parentConversationId"], "agy-conv-parent")
        self.assertEqual(m["rootConversationId"], "agy-conv-root")
        self.assertEqual(m["parentSource"], "antigravity")
        self.assertEqual(m["childSource"], "codex")
        self.assertEqual(m["model"], "gpt-6.3-astra")
        self.assertEqual(m["effort"], "low")
        self.assertEqual(m["serviceTier"], "default")
        self.assertEqual(m["lastTool"], "edit: created.txt")
        self.assertEqual(
            m["takeoverCommand"],
            "codex resume --all --include-non-interactive 01999999-0000-7000-8000-000000000001",
        )
        # Repo lock must be released after done
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        self.assertFalse(lock_path.exists())

    def test_chain_of_command_need_parent_input_and_resume(self) -> None:
        rc, started = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "MODE:ASK_PARENT"
        )
        self.assertEqual(rc, 0)
        job_id = started["jobId"]

        rc_w1, w1 = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_w1, 0)
        self.assertEqual(w1["state"], "need_parent_input")
        self.assertIn("alpha.txt", w1["result"]["question_for_parent"])

        rc_res, resumed = self._run_cli("resume", job_id, "--message", "Use beta.txt please.")
        self.assertEqual(rc_res, 0, resumed)
        self.assertEqual(resumed["round"], 2)

        rc_w2, w2 = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_w2, 0, w2)
        self.assertEqual(w2["state"], "done")
        self.assertEqual(w2["manifest"]["round"], 2)
        self.assertTrue((self.repo / "beta.txt").is_file())

    def test_human_takeover_race_protection(self) -> None:
        rc, started = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "MODE:SLEEP_TAKEOVER"
        )
        self.assertEqual(rc, 0, started)
        job_id = started["jobId"]
        self.assertEqual(started["childThreadId"], "01999999-0000-7000-8000-000000000001")

        # Another start on the same repo must be blocked while running
        rc_blk, blk = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "conflicting task"
        )
        self.assertEqual(rc_blk, 2)
        self.assertEqual(blk["error"], "repo_locked")
        self.assertEqual(blk["blockingJobId"], job_id)

        # Now run takeover mid-flight
        rc_to, to_data = self._run_cli("takeover", job_id)
        self.assertEqual(rc_to, 0, to_data)
        self.assertEqual(to_data["state"], "human_takeover")
        self.assertTrue(to_data["childStopped"])
        self.assertEqual(
            to_data["takeoverCommand"],
            "codex resume --all --include-non-interactive 01999999-0000-7000-8000-000000000001",
        )

        # Give supervisor a moment to finish any post-exit code and verify state is STILL human_takeover (NEVER 'failed'!)
        time.sleep(0.3)
        rc_wait, waited = self._run_cli("wait", job_id, "--timeout", "10")
        self.assertEqual(rc_wait, 0)
        self.assertEqual(waited["state"], "human_takeover")
        self.assertEqual(waited["actionRequired"], "halt_and_wait_for_human")
        self.assertIsNone(waited["manifest"]["errorSummary"])

        # Resume without --force must refuse
        rc_res, res_err = self._run_cli("resume", job_id, "--message", "try sneaking back in")
        self.assertEqual(rc_res, 2)
        self.assertEqual(res_err["error"], "human_takeover_active")

    def test_takeover_stops_signal_ignoring_child_and_preserves_state(self) -> None:
        rc, started = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "MODE:IGNORE_SIGNALS"
        )
        self.assertEqual(rc, 0, started)
        job_id = started["jobId"]

        rc_to, to_data = self._run_cli("takeover", job_id)
        self.assertEqual(rc_to, 0, to_data)
        self.assertEqual(to_data["state"], "human_takeover")
        self.assertTrue(to_data["childStopped"])

        time.sleep(0.2)
        rc_wait, waited = self._run_cli("wait", job_id, "--timeout", "10")
        self.assertEqual(rc_wait, 0)
        self.assertEqual(waited["state"], "human_takeover")
        self.assertIsNone(waited["manifest"]["errorSummary"])

    def test_cancel_and_cleanup_and_crashed_supervisor(self) -> None:
        rc, started = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "MODE:SLEEP_TAKEOVER"
        )
        self.assertEqual(rc, 0)
        job_id = started["jobId"]

        rc_can, can_data = self._run_cli("cancel", job_id)
        self.assertEqual(rc_can, 0, can_data)
        self.assertEqual(can_data["state"], "cancelled")

        time.sleep(0.2)
        rc_wait, waited = self._run_cli("wait", job_id, "--timeout", "10")
        self.assertEqual(rc_wait, 3)
        self.assertEqual(waited["state"], "cancelled")

        # Synthesize a crashed active manifest with dead PIDs
        crashed_id = "cdx-crashed-test"
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, crashed_id),
            {
                "schemaVersion": 1,
                "jobId": crashed_id,
                "parentConversationId": "agy-conv-parent",
                "rootConversationId": "agy-conv-root",
                "parentSource": "antigravity",
                "childSource": "codex",
                "childThreadId": None,
                "childPid": 99999998,
                "supervisorPid": 99999997,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "baseCommit": None,
                "title": "crashed",
                "model": "gpt-6.2-sol",
                "effort": "low",
                "mode": "yolo",
                "round": 1,
                "state": "running",
                "lastTool": None,
                "lastEventAt": dc.now_iso(),
                "startedAt": dc.now_iso(),
                "endedAt": None,
                "errorSummary": None,
                "takeoverCommand": None,
            },
        )
        rc_st, st_data = self._run_cli("status", crashed_id)
        self.assertEqual(rc_st, 0)
        self.assertEqual(st_data["state"], "failed")
        self.assertFalse(st_data["alive"])

        # Cleanup with max-age-hours 0 removes finished jobs
        rc_cl, cl_data = self._run_cli("cleanup", "--max-age-hours", "0")
        self.assertEqual(rc_cl, 0, cl_data)
        self.assertIn(job_id, cl_data["removedJobs"])
        self.assertIn(crashed_id, cl_data["removedJobs"])

    def test_cross_surface_canonical_delegations_dir_and_shared_lock(self) -> None:
        fake_home = self.root / "fake_home"
        desktop_app_dir = fake_home / ".gemini" / "antigravity"
        cli_app_dir = fake_home / ".gemini" / "antigravity-cli"
        custom_app_dir = self.root / "custom-isolated-app"
        desktop_app_dir.mkdir(parents=True)
        cli_app_dir.mkdir(parents=True)

        def _make_surface_env(app_dir: Optional[Path]) -> dict:
            e = os.environ.copy()
            e.pop("AGY2CODEX_DIR", None)
            e.pop("DELEGATE_CODEX_DIR", None)
            e.pop("AGY2CODEX_DEFAULT_MODEL", None)
            e.pop("DELEGATE_CODEX_DEFAULT_MODEL", None)
            e.pop("AGY2CODEX_DEFAULT_SERVICE_TIER", None)
            e.pop("DELEGATE_CODEX_DEFAULT_SERVICE_TIER", None)
            e["HOME"] = str(fake_home)
            e["CODEX_BIN"] = str(self.fake_codex)
            e["CODEX_HOME"] = str(self.codex_home)
            e["ANTIGRAVITY_CONVERSATION_ID"] = "desktop-conv-1"
            e["ANTIGRAVITY_ROOT_CONVERSATION_ID"] = "desktop-conv-1"
            if app_dir is None:
                e.pop("ANTIGRAVITY_APP_DATA_DIR", None)
            else:
                e["ANTIGRAVITY_APP_DATA_DIR"] = str(app_dir)
            return e

        desktop_env = _make_surface_env(desktop_app_dir)
        terminal_env = _make_surface_env(None)
        cli_env = _make_surface_env(cli_app_dir)
        custom_env = _make_surface_env(custom_app_dir)

        # Start from Desktop surface (~/.gemini/antigravity)
        rc_st, started = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "MODE:SLEEP_TAKEOVER",
            env_override=desktop_env,
        )
        self.assertEqual(rc_st, 0, started)
        job_id = started["jobId"]
        expected_canonical = (cli_app_dir / "delegations" / f"{job_id}.json").resolve()
        self.assertEqual(Path(started["manifestPath"]).resolve(), expected_canonical)
        self.assertTrue(expected_canonical.is_file())

        # Manifest records originating surface in parentAppDataDir
        manifest_disk = json.loads(expected_canonical.read_text(encoding="utf-8"))
        self.assertEqual(Path(manifest_disk["parentAppDataDir"]).resolve(), desktop_app_dir.resolve())

        # Plain Terminal (ANTIGRAVITY_APP_DATA_DIR unset) sees Desktop job via `list`
        rc_ls, listed = self._run_cli("list", "--active", env_override=terminal_env)
        self.assertEqual(rc_ls, 0, listed)
        self.assertIn(job_id, [j["jobId"] for j in listed["jobs"]])

        # CLI surface shares the exact same repo single-writer lock -> blocked by Desktop job
        rc_blk, blk = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "should be locked",
            env_override=cli_env,
        )
        self.assertEqual(rc_blk, 2, blk)
        self.assertEqual(blk["error"], "repo_locked")
        self.assertEqual(blk["blockingJobId"], job_id)

        # Plain Terminal can cleanly run `takeover` on the Desktop job
        rc_to, to_data = self._run_cli("takeover", job_id, env_override=terminal_env)
        self.assertEqual(rc_to, 0, to_data)
        self.assertEqual(to_data["state"], "human_takeover")
        self.assertTrue(to_data["childStopped"])

        # Custom ANTIGRAVITY_APP_DATA_DIR outside ~/.gemini/antigravity* remains isolated
        rc_cu, cu_started = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "Create created.txt",
            env_override=custom_env,
        )
        self.assertEqual(rc_cu, 0, cu_started)
        self.assertEqual(
            Path(cu_started["manifestPath"]).resolve().parent,
            (custom_app_dir / "delegations").resolve(),
        )
        self._run_cli("wait", cu_started["jobId"], "--timeout", "10", env_override=custom_env)

    def test_worktree_discovers_session_meta_cwd_across_start_resume_wait(self) -> None:
        rc_st, started = self._run_cli(
            "start", "--repo", str(self.repo), "--worktree", "--prompt", "MODE:WORKTREE_2ROUND"
        )
        self.assertEqual(rc_st, 0, started)
        job_id = started["jobId"]
        expected_wt = os.path.realpath(str(self.codex_home / "worktrees" / "abcd" / self.repo.name))
        self.assertEqual(os.path.realpath(started["repoRoot"]), os.path.realpath(str(self.repo)))
        self.assertEqual(os.path.realpath(started["workDir"]), expected_wt)

        # Round 1 wait sees worktree diff (README.md edited in worktree, main repo untouched)
        rc_w1, w1 = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_w1, 0, w1)
        self.assertEqual(w1["state"], "need_parent_input")
        self.assertEqual(os.path.realpath(w1["manifest"]["workDir"]), expected_wt)
        self.assertIn("README.md", w1["gitDiffStat"])
        self.assertEqual((self.repo / "README.md").read_text(encoding="utf-8"), "hello\n")

        # Round 2 resume executes in worktree cwd and creates wt.txt there
        rc_res, resumed = self._run_cli("resume", job_id, "--message", "Yes, CREATE_WT_TXT")
        self.assertEqual(rc_res, 0, resumed)
        self.assertEqual(os.path.realpath(resumed["workDir"]), expected_wt)

        rc_w2, w2 = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_w2, 0, w2)
        self.assertEqual(w2["state"], "done")
        self.assertIn("README.md", w2["gitDiffStat"])
        self.assertIn("wt.txt", w2["gitStatus"])
        self.assertIn(expected_wt, w2["result"]["summary"])
        self.assertTrue((Path(expected_wt) / "wt.txt").is_file())
        self.assertFalse((self.repo / "wt.txt").exists())

    def test_resume_model_switch_clamps_carried_over_effort(self) -> None:
        # Round 1: astra + ultra -> need_parent_input
        rc_st, started = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--model",
            "astra",
            "--effort",
            "ultra",
            "--prompt",
            "MODE:ASK_PARENT",
        )
        self.assertEqual(rc_st, 0, started)
        job_id = started["jobId"]
        self.assertEqual(started["model"], "gpt-6.3-astra")
        self.assertEqual(started["effort"], "ultra")

        rc_w1, w1 = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_w1, 0, w1)
        self.assertEqual(w1["state"], "need_parent_input")

        # Explicit unsupported effort on resume must STILL fail fast
        rc_bad, bad = self._run_cli(
            "resume", job_id, "--model", "luna", "--effort", "ultra", "--message", "nope"
        )
        self.assertNotEqual(rc_bad, 0)
        self.assertEqual(bad["error"], "invalid_argument")

        # Switching to luna WITHOUT --effort clamps carried-over 'ultra' -> 'max' cleanly
        rc_res, resumed = self._run_cli(
            "resume", job_id, "--model", "luna", "--message", "Use beta.txt"
        )
        self.assertEqual(rc_res, 0, resumed)
        self.assertEqual(resumed["model"], "gpt-6-luna")
        self.assertEqual(resumed["effort"], "max")

        rc_w2, w2 = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_w2, 0, w2)
        self.assertEqual(w2["state"], "done")
        self.assertEqual(w2["manifest"]["model"], "gpt-6-luna")
        self.assertEqual(w2["manifest"]["effort"], "max")

    def test_child_process_env_scrubs_antigravity_credentials(self) -> None:
        env_dump = self.root / "child_env.json"
        env = dict(self.base_env)
        env.update(
            {
                "ANTIGRAVITY_CSRF_TOKEN": "super-secret-csrf-token",
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:49152",
                "ANTIGRAVITY_AGENT": "1",
                "ANTIGRAVITY_CONVERSATION_ID": "agy-conv-parent",
                "ANTIGRAVITY_ROOT_CONVERSATION_ID": "agy-conv-root",
                "ANTIGRAVITY_SOURCE_METADATA": '{"origin":"test"}',
                "BENIGN_CUSTOM_VAR": "keep-me",
            }
        )
        rc, started = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--prompt",
            f"MODE:DUMP_ENV:{env_dump}\nCreate created.txt",
            env_override=env,
        )
        self.assertEqual(rc, 0, started)
        rc_w, waited = self._run_cli("wait", started["jobId"], "--timeout", "15", env_override=env)
        self.assertEqual(rc_w, 0, waited)
        self.assertTrue(env_dump.is_file())
        child_env = json.loads(env_dump.read_text(encoding="utf-8"))
        for secret_key in dc.SCRUBBED_CHILD_ENV_VARS:
            self.assertNotIn(secret_key, child_env, f"{secret_key} leaked into child codex env")
        self.assertEqual(child_env.get("BENIGN_CUSTOM_VAR"), "keep-me")
        # Manifest still recorded the parent lineage read before scrubbing
        self.assertEqual(waited["manifest"]["parentConversationId"], "agy-conv-parent")
        self.assertEqual(waited["manifest"]["rootConversationId"], "agy-conv-root")

    def test_cli_rejects_path_traversal_job_ids(self) -> None:
        for bad_id in ("../escape", "foo/bar", "a..b", ".hidden", "bad\\id"):
            rc, data = self._run_cli("status", bad_id)
            self.assertNotEqual(rc, 0, f"Expected rejection for {bad_id}")
            self.assertEqual(data.get("error"), "invalid_job_id")

    def test_default_model_passes_astra_on_start_and_resume_despite_sol_config(self) -> None:
        # setUp writes config.toml with model = "gpt-6.2-sol", model_reasoning_effort = "low".
        r1_args_dump = self.root / "round1_args.json"
        r2_args_dump = self.root / "round2_args.json"

        rc_st, started = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--prompt",
            f"MODE:DUMP_ARGS:{r1_args_dump}\nMODE:ASK_PARENT",
        )
        self.assertEqual(rc_st, 0, started)
        job_id = started["jobId"]
        self.assertEqual(started["model"], "gpt-6.3-astra")
        self.assertEqual(started["effort"], "low")

        rc_w1, w1 = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_w1, 0, w1)
        self.assertEqual(w1["state"], "need_parent_input")
        self.assertEqual(w1["manifest"]["model"], "gpt-6.3-astra")
        self.assertEqual(w1["manifest"]["explicitModel"], "gpt-6.3-astra")
        self.assertIsNone(w1["manifest"]["explicitEffort"])

        # Verify actual spawned codex exec received `-m gpt-6.3-astra` and inherited effort
        r1_args = json.loads(r1_args_dump.read_text(encoding="utf-8"))
        self.assertIn("-m", r1_args)
        self.assertEqual(r1_args[r1_args.index("-m") + 1], "gpt-6.3-astra")
        self.assertFalse(any("model_reasoning_effort=" in a for a in r1_args))

        # Resume WITHOUT --model must preserve `-m gpt-6.3-astra` so codex exec resume
        # does not fall back to config.toml's gpt-6.2-sol.
        rc_res, resumed = self._run_cli(
            "resume",
            job_id,
            "--message",
            f"MODE:DUMP_ARGS:{r2_args_dump}\nUse beta.txt please.",
        )
        self.assertEqual(rc_res, 0, resumed)
        self.assertEqual(resumed["model"], "gpt-6.3-astra")
        self.assertEqual(resumed["effort"], "low")

        rc_w2, w2 = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_w2, 0, w2)
        self.assertEqual(w2["state"], "done")
        self.assertEqual(w2["manifest"]["model"], "gpt-6.3-astra")

        r2_args = json.loads(r2_args_dump.read_text(encoding="utf-8"))
        self.assertEqual(r2_args[:2], ["exec", "resume"])
        self.assertIn("-m", r2_args)
        self.assertEqual(r2_args[r2_args.index("-m") + 1], "gpt-6.3-astra")
        self.assertFalse(any("model_reasoning_effort=" in a for a in r2_args))

    def test_models_json_and_default_model_env_override_cli(self) -> None:
        # 1. Default models --json reports gpt-6.3-astra alongside codexConfigModel gpt-6.2-sol
        rc, data = self._run_cli("models", "--json")
        self.assertEqual(rc, 0, data)
        self.assertEqual(data["defaultModel"], "gpt-6.3-astra")
        self.assertEqual(data["codexConfigModel"], "gpt-6.2-sol")
        self.assertEqual(data["defaultEffort"], "low")
        self.assertEqual(data["defaultServiceTier"], "default")
        self.assertIsNone(data["codexConfigServiceTier"])

        # 2. DELEGATE_CODEX_DEFAULT_MODEL=luna overrides defaultModel in models --json and start argv
        luna_env = dict(self.base_env)
        luna_env["DELEGATE_CODEX_DEFAULT_MODEL"] = "luna"
        rc_ml, data_ml = self._run_cli("models", "--json", env_override=luna_env)
        self.assertEqual(rc_ml, 0, data_ml)
        self.assertEqual(data_ml["defaultModel"], "gpt-6-luna")
        self.assertEqual(data_ml["codexConfigModel"], "gpt-6.2-sol")

        luna_args_dump = self.root / "luna_args.json"
        rc_sl, started_l = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--prompt",
            f"MODE:DUMP_ARGS:{luna_args_dump}\nCreate created.txt",
            env_override=luna_env,
        )
        self.assertEqual(rc_sl, 0, started_l)
        self.assertEqual(started_l["model"], "gpt-6-luna")
        rc_wl, _ = self._run_cli("wait", started_l["jobId"], "--timeout", "15", env_override=luna_env)
        self.assertEqual(rc_wl, 0)
        luna_args = json.loads(luna_args_dump.read_text(encoding="utf-8"))
        self.assertIn("-m", luna_args)
        self.assertEqual(luna_args[luna_args.index("-m") + 1], "gpt-6-luna")

        # 3. DELEGATE_CODEX_DEFAULT_MODEL=config/inherit falls back to config.toml without -m
        for sentinel in ("config", "inherit"):
            cfg_env = dict(self.base_env)
            cfg_env["DELEGATE_CODEX_DEFAULT_MODEL"] = sentinel
            rc_mc, data_mc = self._run_cli("models", "--json", env_override=cfg_env)
            self.assertEqual(rc_mc, 0, data_mc)
            self.assertEqual(data_mc["defaultModel"], "gpt-6.2-sol")
            self.assertEqual(data_mc["codexConfigModel"], "gpt-6.2-sol")

            cfg_args_dump = self.root / f"cfg_{sentinel}_args.json"
            rc_sc, started_c = self._run_cli(
                "start",
                "--repo",
                str(self.repo),
                "--prompt",
                f"MODE:DUMP_ARGS:{cfg_args_dump}\nCreate created.txt",
                env_override=cfg_env,
            )
            self.assertEqual(rc_sc, 0, started_c)
            self.assertEqual(started_c["model"], "gpt-6.2-sol")
            rc_wc, _ = self._run_cli("wait", started_c["jobId"], "--timeout", "15", env_override=cfg_env)
            self.assertEqual(rc_wc, 0)
            cfg_args = json.loads(cfg_args_dump.read_text(encoding="utf-8"))
            self.assertNotIn("-m", cfg_args)

        # 4. Explicit --model config also inherits config.toml without -m
        cli_cfg_args_dump = self.root / "cli_cfg_args.json"
        rc_cc, started_cc = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--model",
            "config",
            "--prompt",
            f"MODE:DUMP_ARGS:{cli_cfg_args_dump}\nCreate created.txt",
        )
        self.assertEqual(rc_cc, 0, started_cc)
        self.assertEqual(started_cc["model"], "gpt-6.2-sol")
        rc_wcc, _ = self._run_cli("wait", started_cc["jobId"], "--timeout", "15")
        self.assertEqual(rc_wcc, 0)
        cli_cfg_args = json.loads(cli_cfg_args_dump.read_text(encoding="utf-8"))
        self.assertNotIn("-m", cli_cfg_args)

    def test_service_tier_default_off_overrides_priority_config_and_toggles_on_resume(self) -> None:
        # Simulate ~/.codex/config.toml having Fast mode (service_tier = "priority") enabled
        (self.codex_home / "config.toml").write_text(
            'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "low"\nservice_tier = "priority"\n',
            encoding="utf-8",
        )

        # models --json reports Fast OFF by default ("default") alongside config's "priority"
        rc_m, m_data = self._run_cli("models", "--json")
        self.assertEqual(rc_m, 0, m_data)
        self.assertEqual(m_data["defaultServiceTier"], "default")
        self.assertEqual(m_data["codexConfigServiceTier"], "priority")

        # 1. Default start (no --fast / --service-tier) must explicitly pass -c service_tier="default"
        #    so config.toml's priority does NOT accidentally turn Fast mode on.
        r1_args_dump = self.root / "st_r1_args.json"
        r2_args_dump = self.root / "st_r2_args.json"
        r3_args_dump = self.root / "st_r3_args.json"
        rc_st, started = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--prompt",
            f"MODE:DUMP_ARGS:{r1_args_dump}\nMODE:ASK_PARENT",
        )
        self.assertEqual(rc_st, 0, started)
        job_id = started["jobId"]
        self.assertEqual(started["serviceTier"], "default")

        rc_w1, w1 = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_w1, 0, w1)
        self.assertEqual(w1["state"], "need_parent_input")
        self.assertEqual(w1["manifest"]["serviceTier"], "default")
        self.assertEqual(w1["manifest"]["explicitServiceTier"], "default")
        r1_args = json.loads(r1_args_dump.read_text(encoding="utf-8"))
        self.assertIn('service_tier="default"', r1_args)

        # 2. Resume without flags preserves -c service_tier="default"
        rc_res2, res2 = self._run_cli(
            "resume",
            job_id,
            "--message",
            f"MODE:DUMP_ARGS:{r2_args_dump}\nUse beta.txt please.",
        )
        self.assertEqual(rc_res2, 0, res2)
        self.assertEqual(res2["serviceTier"], "default")
        rc_w2, w2 = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_w2, 0, w2)
        self.assertEqual(w2["state"], "done")
        r2_args = json.loads(r2_args_dump.read_text(encoding="utf-8"))
        self.assertIn('service_tier="default"', r2_args)

        # 3. Resume with --fast toggles Fast mode ON (-c service_tier="priority")
        rc_res3, res3 = self._run_cli(
            "resume",
            job_id,
            "--fast",
            "--message",
            f"MODE:DUMP_ARGS:{r3_args_dump}\nNow finish fast.",
        )
        self.assertEqual(rc_res3, 0, res3)
        self.assertEqual(res3["serviceTier"], "priority")
        rc_w3, w3 = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_w3, 0, w3)
        self.assertEqual(w3["manifest"]["serviceTier"], "priority")
        self.assertEqual(w3["manifest"]["explicitServiceTier"], "priority")
        r3_args = json.loads(r3_args_dump.read_text(encoding="utf-8"))
        self.assertIn('service_tier="priority"', r3_args)

        # 4. Opt-in start --fast passes -c service_tier="priority", preserves on plain resume,
        #    and toggles back OFF with resume --no-fast
        f1_dump = self.root / "fast_r1.json"
        f2_dump = self.root / "fast_r2.json"
        f3_dump = self.root / "fast_r3.json"
        rc_f1, f1 = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--fast",
            "--prompt",
            f"MODE:DUMP_ARGS:{f1_dump}\nMODE:ASK_PARENT",
        )
        self.assertEqual(rc_f1, 0, f1)
        fjob = f1["jobId"]
        self.assertEqual(f1["serviceTier"], "priority")
        self.assertEqual(self._run_cli("wait", fjob, "--timeout", "15")[0], 0)
        self.assertIn('service_tier="priority"', json.loads(f1_dump.read_text(encoding="utf-8")))

        rc_f2, f2 = self._run_cli(
            "resume",
            fjob,
            "--message",
            f"MODE:DUMP_ARGS:{f2_dump}\nContinue fast.",
        )
        self.assertEqual(rc_f2, 0, f2)
        self.assertEqual(f2["serviceTier"], "priority")
        self.assertEqual(self._run_cli("wait", fjob, "--timeout", "15")[0], 0)
        self.assertIn('service_tier="priority"', json.loads(f2_dump.read_text(encoding="utf-8")))

        rc_f3, f3 = self._run_cli(
            "resume",
            fjob,
            "--no-fast",
            "--message",
            f"MODE:DUMP_ARGS:{f3_dump}\nTurn fast off now.",
        )
        self.assertEqual(rc_f3, 0, f3)
        self.assertEqual(f3["serviceTier"], "default")
        self.assertEqual(self._run_cli("wait", fjob, "--timeout", "15")[0], 0)
        self.assertIn('service_tier="default"', json.loads(f3_dump.read_text(encoding="utf-8")))

    def test_service_tier_cli_flags_and_env_override(self) -> None:
        (self.codex_home / "config.toml").write_text(
            'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "low"\nservice_tier = "priority"\n',
            encoding="utf-8",
        )

        # --service-tier fast / priority / flex / standard / off
        for flag_val, expected_tier in (
            ("fast", "priority"),
            ("priority", "priority"),
            ("flex", "flex"),
            ("standard", "default"),
            ("off", "default"),
        ):
            dump = self.root / f"tier_{flag_val}.json"
            rc, started = self._run_cli(
                "start",
                "--repo",
                str(self.repo),
                "--service-tier",
                flag_val,
                "--prompt",
                f"MODE:DUMP_ARGS:{dump}\nCreate created.txt",
            )
            self.assertEqual(rc, 0, started)
            self.assertEqual(started["serviceTier"], expected_tier)
            self.assertEqual(self._run_cli("wait", started["jobId"], "--timeout", "15")[0], 0)
            spawned = json.loads(dump.read_text(encoding="utf-8"))
            self.assertIn(f'service_tier="{expected_tier}"', spawned)

        # --service-tier config inherits config.toml without -c service_tier=... on BOTH start and resume
        cfg_r1 = self.root / "tier_cfg_r1.json"
        cfg_r2 = self.root / "tier_cfg_r2.json"
        rc_c1, c1 = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--service-tier",
            "config",
            "--prompt",
            f"MODE:DUMP_ARGS:{cfg_r1}\nMODE:ASK_PARENT",
        )
        self.assertEqual(rc_c1, 0, c1)
        self.assertEqual(c1["serviceTier"], "priority")
        rc_wc1, wc1 = self._run_cli("wait", c1["jobId"], "--timeout", "15")
        self.assertEqual(rc_wc1, 0, wc1)
        self.assertIsNone(wc1["manifest"]["explicitServiceTier"])
        self.assertFalse(any("service_tier=" in a for a in json.loads(cfg_r1.read_text(encoding="utf-8"))))

        rc_c2, c2 = self._run_cli(
            "resume",
            c1["jobId"],
            "--message",
            f"MODE:DUMP_ARGS:{cfg_r2}\nKeep inheriting config.",
        )
        self.assertEqual(rc_c2, 0, c2)
        self.assertEqual(c2["serviceTier"], "priority")
        self.assertIsNone(c2["explicitServiceTier"])
        self.assertEqual(self._run_cli("wait", c1["jobId"], "--timeout", "15")[0], 0)
        self.assertFalse(any("service_tier=" in a for a in json.loads(cfg_r2.read_text(encoding="utf-8"))))

        # DELEGATE_CODEX_DEFAULT_SERVICE_TIER=fast turns Fast ON by default, --no-fast overrides OFF
        fast_env = dict(self.base_env)
        fast_env["DELEGATE_CODEX_DEFAULT_SERVICE_TIER"] = "fast"
        rc_mf, mf = self._run_cli("models", "--json", env_override=fast_env)
        self.assertEqual(rc_mf, 0, mf)
        self.assertEqual(mf["defaultServiceTier"], "priority")
        self.assertEqual(mf["codexConfigServiceTier"], "priority")

        env_fast_dump = self.root / "env_fast.json"
        rc_ef, ef = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--prompt",
            f"MODE:DUMP_ARGS:{env_fast_dump}\nCreate created.txt",
            env_override=fast_env,
        )
        self.assertEqual(rc_ef, 0, ef)
        self.assertEqual(ef["serviceTier"], "priority")
        self.assertEqual(self._run_cli("wait", ef["jobId"], "--timeout", "15", env_override=fast_env)[0], 0)
        self.assertIn('service_tier="priority"', json.loads(env_fast_dump.read_text(encoding="utf-8")))

        env_nf_dump = self.root / "env_no_fast.json"
        rc_enf, enf = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--no-fast",
            "--prompt",
            f"MODE:DUMP_ARGS:{env_nf_dump}\nCreate created.txt",
            env_override=fast_env,
        )
        self.assertEqual(rc_enf, 0, enf)
        self.assertEqual(enf["serviceTier"], "default")
        self.assertEqual(self._run_cli("wait", enf["jobId"], "--timeout", "15", env_override=fast_env)[0], 0)
        self.assertIn('service_tier="default"', json.loads(env_nf_dump.read_text(encoding="utf-8")))

        # DELEGATE_CODEX_DEFAULT_SERVICE_TIER=config inherits config.toml without -c service_tier=...
        cfg_env = dict(self.base_env)
        cfg_env["DELEGATE_CODEX_DEFAULT_SERVICE_TIER"] = "config"
        env_cfg_dump = self.root / "env_cfg.json"
        rc_ec, ec = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--prompt",
            f"MODE:DUMP_ARGS:{env_cfg_dump}\nCreate created.txt",
            env_override=cfg_env,
        )
        self.assertEqual(rc_ec, 0, ec)
        self.assertEqual(ec["serviceTier"], "priority")
        self.assertEqual(self._run_cli("wait", ec["jobId"], "--timeout", "15", env_override=cfg_env)[0], 0)
        self.assertFalse(any("service_tier=" in a for a in json.loads(env_cfg_dump.read_text(encoding="utf-8"))))

        # Invalid/conflicting CLI flags fail cleanly with JSON invalid_argument
        for bad_args in (
            ["start", "--repo", str(self.repo), "--prompt", "hi", "--fast", "--no-fast"],
            ["start", "--repo", str(self.repo), "--prompt", "hi", "--fast", "--service-tier", "flex"],
            ["start", "--repo", str(self.repo), "--prompt", "hi", "--service-tier", "bogus"],
        ):
            rc_b, bad = self._run_cli(*bad_args)
            self.assertNotEqual(rc_b, 0)
            self.assertEqual(bad.get("error"), "invalid_argument")

    def test_harness_field_written_on_start_and_preserved_or_backfilled_on_resume(self) -> None:
        # 1. Fresh start -> need_parent_input -> resume -> done all carry harness="agy2codex"
        rc_st, started = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "MODE:ASK_PARENT"
        )
        self.assertEqual(rc_st, 0, started)
        job_id = started["jobId"]
        self.assertEqual(started["harness"], "agy2codex")

        rc_s, st_data = self._run_cli("status", job_id)
        self.assertEqual(rc_s, 0, st_data)
        self.assertEqual(st_data["harness"], "agy2codex")

        rc_ls, ls_data = self._run_cli("list")
        self.assertEqual(rc_ls, 0, ls_data)
        listed_job = next(j for j in ls_data["jobs"] if j["jobId"] == job_id)
        self.assertEqual(listed_job["harness"], "agy2codex")

        rc_w1, w1 = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_w1, 0, w1)
        self.assertEqual(w1["manifest"]["harness"], "agy2codex")

        # Simulate a legacy manifest missing the "harness" key before resuming
        mpath = dc.manifest_path_for(self.delegations, job_id)
        legacy = json.loads(mpath.read_text(encoding="utf-8"))
        legacy.pop("harness", None)
        dc.atomic_write_json(mpath, legacy)

        rc_res, resumed = self._run_cli("resume", job_id, "--message", "Use beta.txt")
        self.assertEqual(rc_res, 0, resumed)
        self.assertEqual(resumed["harness"], "agy2codex")

        rc_w2, w2 = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_w2, 0, w2)
        self.assertEqual(w2["manifest"]["harness"], "agy2codex")

    def test_agy2codex_env_vars_and_legacy_delegate_codex_fallbacks(self) -> None:
        (self.codex_home / "config.toml").write_text(
            'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "low"\nservice_tier = "priority"\n',
            encoding="utf-8",
        )

        # 1. AGY2CODEX_DEFAULT_MODEL takes precedence over DELEGATE_CODEX_DEFAULT_MODEL
        env_prec = dict(self.base_env)
        env_prec["AGY2CODEX_DEFAULT_MODEL"] = "luna"
        env_prec["DELEGATE_CODEX_DEFAULT_MODEL"] = "sol"
        env_prec["AGY2CODEX_DEFAULT_SERVICE_TIER"] = "flex"
        env_prec["DELEGATE_CODEX_DEFAULT_SERVICE_TIER"] = "fast"
        rc_m1, m1 = self._run_cli("models", "--json", env_override=env_prec)
        self.assertEqual(rc_m1, 0, m1)
        self.assertEqual(m1["defaultModel"], "gpt-6-luna")
        self.assertEqual(m1["defaultServiceTier"], "flex")

        # 2. When AGY2CODEX_* is unset or blank, DELEGATE_CODEX_* fallbacks apply
        env_fb = dict(self.base_env)
        env_fb["AGY2CODEX_DEFAULT_MODEL"] = "   "
        env_fb["DELEGATE_CODEX_DEFAULT_MODEL"] = "sol"
        env_fb["AGY2CODEX_DEFAULT_SERVICE_TIER"] = ""
        env_fb["DELEGATE_CODEX_DEFAULT_SERVICE_TIER"] = "fast"
        rc_m2, m2 = self._run_cli("models", "--json", env_override=env_fb)
        self.assertEqual(rc_m2, 0, m2)
        self.assertEqual(m2["defaultModel"], "gpt-6.2-sol")
        self.assertEqual(m2["defaultServiceTier"], "priority")

        # 3. AGY2CODEX_DIR precedence over DELEGATE_CODEX_DIR + fallback when unset
        dir_primary = self.root / "delegations-primary"
        dir_fallback = self.root / "delegations-fallback"
        env_dir_prec = dict(self.base_env)
        env_dir_prec["AGY2CODEX_DIR"] = str(dir_primary)
        env_dir_prec["DELEGATE_CODEX_DIR"] = str(dir_fallback)
        rc_p, st_p = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "Create created.txt",
            env_override=env_dir_prec,
        )
        self.assertEqual(rc_p, 0, st_p)
        self.assertEqual(Path(st_p["manifestPath"]).resolve().parent, dir_primary.resolve())
        self.assertEqual(
            self._run_cli("wait", st_p["jobId"], "--timeout", "15", env_override=env_dir_prec)[0], 0
        )

        env_dir_fb = dict(self.base_env)
        env_dir_fb.pop("AGY2CODEX_DIR", None)
        env_dir_fb["DELEGATE_CODEX_DIR"] = str(dir_fallback)
        rc_f, st_f = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "Create created.txt",
            env_override=env_dir_fb,
        )
        self.assertEqual(rc_f, 0, st_f)
        self.assertEqual(Path(st_f["manifestPath"]).resolve().parent, dir_fallback.resolve())
        self.assertEqual(
            self._run_cli("wait", st_f["jobId"], "--timeout", "15", env_override=env_dir_fb)[0], 0
        )

        # 4. AGY2CODEX_ALLOW_UNKNOWN_MODEL=1 and DELEGATE_CODEX_ALLOW_UNKNOWN_MODEL=1 both work
        with mock.patch.dict(
            os.environ,
            {"AGY2CODEX_ALLOW_UNKNOWN_MODEL": "1"},
            clear=False,
        ):
            os.environ.pop("DELEGATE_CODEX_ALLOW_UNKNOWN_MODEL", None)
            res = dc.resolve_model_and_effort("custom-future-model", None, self.codex_home)
            self.assertEqual(res["effectiveModel"], "custom-future-model")

        with mock.patch.dict(
            os.environ,
            {"DELEGATE_CODEX_ALLOW_UNKNOWN_MODEL": "1"},
            clear=False,
        ):
            os.environ.pop("AGY2CODEX_ALLOW_UNKNOWN_MODEL", None)
            res = dc.resolve_model_and_effort("custom-legacy-model", None, self.codex_home)
            self.assertEqual(res["effectiveModel"], "custom-legacy-model")

    def test_bin_shim_and_symlink_invocations_for_agy2codex_and_delegate_codex(self) -> None:
        link_bin_dir = self.root / "symlink-bin"
        link_bin_dir.mkdir()
        agy2codex_link = link_bin_dir / "agy2codex"
        delegate_link = link_bin_dir / "delegate-codex"
        agy2codex_link.symlink_to(BIN_SHIM)
        delegate_link.symlink_to(BIN_SHIM)

        # Check --help reports prog="agy2codex"
        help_proc = subprocess.run(
            [str(agy2codex_link), "--help"],
            env=self.base_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        self.assertIn("usage: agy2codex", help_proc.stdout)

        # Both symlinked commands resolve src/agy2codex.py cleanly and work end-to-end
        for exe in (BIN_SHIM, agy2codex_link, delegate_link):
            m_proc = subprocess.run(
                [str(exe), "models", "--json"],
                env=self.base_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(m_proc.returncode, 0, m_proc.stderr)
            m_data = json.loads(m_proc.stdout)
            self.assertEqual(m_data["defaultModel"], "gpt-6.3-astra")
            self.assertEqual(m_data["defaultServiceTier"], "default")

            s_proc = subprocess.run(
                [str(exe), "start", "--repo", str(self.repo), "--prompt", "Create created.txt"],
                env=self.base_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(s_proc.returncode, 0, s_proc.stderr or s_proc.stdout)
            started = json.loads(s_proc.stdout)
            self.assertEqual(started["harness"], "agy2codex")

            w_proc = subprocess.run(
                [str(exe), "wait", started["jobId"], "--timeout", "15"],
                env=self.base_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(w_proc.returncode, 0, w_proc.stderr or w_proc.stdout)
            waited = json.loads(w_proc.stdout)
            self.assertEqual(waited["state"], "done")
            self.assertEqual(waited["manifest"]["harness"], "agy2codex")


class TestAuditR1Hardening(unittest.TestCase):
    """Regression tests for Audit Round 1 findings (Major 1, Minor 1, Minor 2)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.delegations = self.root / "delegations"
        self.delegations.mkdir()
        self.codex_home = self.root / ".codex"
        self.codex_home.mkdir()
        self.repo = _make_git_repo(self.root / "repo")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_major1_resume_liveness_grace_uses_last_event_at_and_resets_last_tool(self) -> None:
        job_id = "cdx-resume-grace-test"
        old_started = (datetime.now(timezone.utc) - timedelta(seconds=120)).strftime(
            "%Y-%m-%dT%H:%M:%S.%f"
        )[:-3] + "Z"
        fresh_event = dc.now_iso()
        dc.acquire_repo_lock(self.delegations, str(self.repo), job_id, owner_pid=os.getpid())
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, job_id),
            {
                "schemaVersion": 1,
                "jobId": job_id,
                "parentConversationId": "agy-p",
                "rootConversationId": "agy-p",
                "parentSource": "antigravity",
                "childSource": "codex",
                "childThreadId": "01999-tid",
                "childPid": None,
                "supervisorPid": None,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "baseCommit": None,
                "title": "Resume grace test",
                "model": "gpt-6.2-sol",
                "effort": "low",
                "mode": "yolo",
                "round": 2,
                "state": "starting",
                "lastTool": None,
                "lastEventAt": fresh_event,
                "startedAt": old_started,
                "endedAt": None,
                "errorSummary": None,
                "takeoverCommand": dc.build_takeover_command("01999-tid"),
            },
        )
        # Round 2 starting with old Round-1 startedAt but fresh lastEventAt must survive grace window
        reconciled = dc.reconcile_manifest_liveness(
            self.delegations, job_id, startup_grace_seconds=5.0
        )
        self.assertIsNotNone(reconciled)
        assert reconciled is not None
        self.assertEqual(reconciled["state"], "starting")
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        self.assertTrue(lock_path.exists())

        # Once lastEventAt ages past the grace window, liveness fails the job and releases lock
        stale_event = (datetime.now(timezone.utc) - timedelta(seconds=15)).strftime(
            "%Y-%m-%dT%H:%M:%S.%f"
        )[:-3] + "Z"
        dc.update_manifest_locked(
            self.delegations,
            job_id,
            lambda d: {**d, "lastEventAt": stale_event},
        )
        failed = dc.reconcile_manifest_liveness(
            self.delegations, job_id, startup_grace_seconds=2.0
        )
        self.assertIsNotNone(failed)
        assert failed is not None
        self.assertEqual(failed["state"], "failed")
        self.assertFalse(lock_path.exists())

        # Verify cmd_resume._prep_resume clears stale Round-1 lastTool (e.g. "error: ...")
        stale_tool_job = "cdx-resume-clear-tool"
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, stale_tool_job),
            {
                "schemaVersion": 1,
                "jobId": stale_tool_job,
                "parentConversationId": "agy-p",
                "rootConversationId": "agy-p",
                "parentSource": "antigravity",
                "childSource": "codex",
                "childThreadId": "01999-tid",
                "childPid": None,
                "supervisorPid": None,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "baseCommit": None,
                "title": "Resume tool clear",
                "model": "gpt-6.2-sol",
                "effort": "low",
                "explicitModel": None,
                "explicitEffort": None,
                "mode": "yolo",
                "round": 1,
                "state": "need_parent_input",
                "lastTool": "error: stale round 1 failure",
                "lastEventAt": old_started,
                "startedAt": old_started,
                "endedAt": old_started,
                "errorSummary": "stale",
                "takeoverCommand": dc.build_takeover_command("01999-tid"),
            },
        )
        captured_pre_spawn: dict = {}

        def _fake_spawn(d_dir: Path, jid: str, rnum: int, cjson: Path) -> int:
            snap = dc.read_json_file(dc.manifest_path_for(d_dir, jid)) or {}
            captured_pre_spawn.update(snap)
            raise RuntimeError("stop after prep")

        args = dc.build_parser().parse_args(
            ["resume", stale_tool_job, "--message", "round 2 go"]
        )
        with (
            mock.patch.dict(
                os.environ,
                {
                    "AGY2CODEX_DIR": str(self.delegations),
                    "CODEX_HOME": str(self.codex_home),
                },
                clear=False,
            ),
            mock.patch.object(dc, "resolve_codex_bin", return_value="/usr/bin/true"),
            mock.patch.object(dc, "spawn_detached_supervisor", side_effect=_fake_spawn),
            mock.patch.object(dc, "_emit_json"),
        ):
            rc = dc.cmd_resume(args)
        self.assertEqual(rc, 1)
        self.assertEqual(captured_pre_spawn.get("state"), "starting")
        self.assertEqual(captured_pre_spawn.get("round"), 2)
        self.assertIsNone(captured_pre_spawn.get("lastTool"))
        self.assertIsNone(captured_pre_spawn.get("errorSummary"))
        # Lock must also be released on failure inside cmd_resume
        self.assertFalse(lock_path.exists())

    def test_minor1_discover_workdir_skips_rglob_when_disallowed_and_throttles_supervisor(self) -> None:
        tid = "01999999-old-thread"
        old_dir = self.codex_home / "sessions" / "2020" / "01" / "01"
        old_dir.mkdir(parents=True)
        rollout = old_dir / f"rollout-2020-01-01T00-00-00-{tid}.jsonl"
        rollout.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": tid, "cwd": str(self.repo)}})
            + "\n",
            encoding="utf-8",
        )
        # allow_full_scan=False must NOT invoke rglob and returns None for old buckets
        with mock.patch.object(Path, "rglob", side_effect=AssertionError("rglob called")) as rg:
            self.assertIsNone(
                dc.discover_codex_session_cwd(
                    tid, codex_home=self.codex_home, allow_full_scan=False
                )
            )
            rg.assert_not_called()

        # allow_full_scan=True falls back and finds historical rollout
        found = dc.discover_codex_session_cwd(
            tid, codex_home=self.codex_home, allow_full_scan=True
        )
        self.assertEqual(found, os.path.realpath(str(self.repo)))

        # Verify run_supervisor throttles _maybe_discover_workdir across rapid stdout lines
        job_id = "cdx-throttle-test"
        job_dir = dc.job_dir_for(self.delegations, job_id)
        job_dir.mkdir(parents=True)
        prompt_file = job_dir / "round-1-prompt.md"
        result_file = job_dir / "round-1-result.json"
        events_file = job_dir / "round-1-events.jsonl"
        stderr_file = job_dir / "round-1-stderr.log"
        cmd_json = job_dir / "round-1-cmd.json"
        prompt_file.write_text("hi\n", encoding="utf-8")

        emitter = _write_executable(
            self.root / "fast-emitter",
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import json, sys
                from pathlib import Path
                print(json.dumps({{"type": "thread.started", "thread_id": "{tid}"}}), flush=True)
                for i in range(25):
                    print(json.dumps({{"type": "item.updated", "item": {{"type": "reasoning", "text": f"step {{i}}"}}}}), flush=True)
                Path({str(result_file)!r}).write_text(json.dumps({{
                    "status": "done",
                    "summary": "ok",
                    "files_changed": [],
                    "verification": [],
                    "question_for_parent": None,
                    "options": [],
                    "blocker_reason": None
                }}), encoding="utf-8")
                """
            ),
        )
        dc.atomic_write_json(
            cmd_json,
            {
                "argv": [str(emitter)],
                "cwd": str(self.repo),
                "promptFile": str(prompt_file),
                "resultFile": str(result_file),
                "eventsFile": str(events_file),
                "stderrFile": str(stderr_file),
                "repoRoot": str(self.repo),
                "isWorktree": False,
                "isResume": False,
            },
        )
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, job_id),
            {
                "schemaVersion": 1,
                "jobId": job_id,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "state": "starting",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        discover_calls: list = []

        def _spy_discover(thread_id: Optional[str], codex_home: Optional[Path] = None, allow_full_scan: bool = True) -> Optional[str]:
            discover_calls.append((thread_id, allow_full_scan))
            return None

        with mock.patch.object(dc, "discover_codex_session_cwd", side_effect=_spy_discover):
            rc = dc.run_supervisor(self.delegations, job_id, round_num=1, cmd_json_path=cmd_json)
        self.assertEqual(rc, 0)
        # Rapid 25-line stream should only attempt discovery once during stream + once on forced finalize (<= 3), never 25+
        self.assertGreaterEqual(len(discover_calls), 1)
        self.assertLessEqual(len(discover_calls), 3)
        self.assertTrue(all(flag is False for _, flag in discover_calls))

    def test_minor2_validation_git_flag_injection_env_scrub_and_lock_cleanup(self) -> None:
        # 1. job_id validation
        self.assertEqual(dc.validate_job_id("cdx-20261214-abcdef"), "cdx-20261214-abcdef")
        for bad in ("", "../etc/passwd", "a/b", "a\\b", "foo..bar", ".lead", "a" * 129, "bad id"):
            with self.assertRaises(ValueError):
                dc.manifest_path_for(self.delegations, bad)
            with self.assertRaises(ValueError):
                dc.job_dir_for(self.delegations, bad)

        # 2. baseCommit flag injection validation
        self.assertTrue(dc.is_valid_git_commit("0123456789abcdef"))
        self.assertFalse(dc.is_valid_git_commit("--output=/tmp/should-not-exist"))
        self.assertFalse(dc.is_valid_git_commit("-p"))
        self.assertFalse(dc.is_valid_git_commit("123456"))  # < 7 chars
        self.assertFalse(dc.is_valid_git_commit("zzzzzzz"))

        pwn_path = self.root / "pwned.txt"
        diff_stat, _ = dc.collect_git_diff_summary(
            str(self.repo), f"--output={pwn_path}"
        )
        self.assertEqual(diff_stat, "")
        self.assertFalse(pwn_path.exists())

        # 3. Child env scrubbing helper
        scrubbed = dc.build_child_codex_env(
            {
                "PATH": "/usr/bin",
                "ANTIGRAVITY_CSRF_TOKEN": "tok",
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999",
                "ANTIGRAVITY_AGENT": "1",
                "ANTIGRAVITY_CONVERSATION_ID": "c1",
                "ANTIGRAVITY_ROOT_CONVERSATION_ID": "r1",
                "ANTIGRAVITY_SOURCE_METADATA": "{}",
            }
        )
        self.assertEqual(scrubbed, {"PATH": "/usr/bin"})

        # 4. cmd_resume releases repo lock if job_dir.mkdir fails immediately after acquire_repo_lock
        res_job = "cdx-resume-mkdir-fail"
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, res_job),
            {
                "schemaVersion": 1,
                "jobId": res_job,
                "childThreadId": "01999-tid",
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "mode": "yolo",
                "round": 1,
                "state": "need_parent_input",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        args = dc.build_parser().parse_args(["resume", res_job, "--message", "go"])
        with (
            mock.patch.dict(
                os.environ,
                {"AGY2CODEX_DIR": str(self.delegations), "CODEX_HOME": str(self.codex_home)},
                clear=False,
            ),
            mock.patch.object(dc, "resolve_codex_bin", return_value="/usr/bin/true"),
            mock.patch.object(dc, "_ensure_schema_in_job_dir", side_effect=OSError("disk full")),
            mock.patch.object(dc, "_emit_json"),
        ):
            rc = dc.cmd_resume(args)
        self.assertEqual(rc, 1)
        self.assertFalse(lock_path.exists())

        # 5. run_supervisor releases repo lock and marks failed on unexpected I/O exception
        io_job = "cdx-supervisor-io-fail"
        io_job_dir = dc.job_dir_for(self.delegations, io_job)
        io_job_dir.mkdir(parents=True)
        prompt_file = io_job_dir / "round-1-prompt.md"
        result_file = io_job_dir / "round-1-result.json"
        # Make eventsFile a directory so events_file.open("a") raises IsADirectoryError inside stream loop
        events_dir = io_job_dir / "round-1-events.jsonl"
        events_dir.mkdir()
        stderr_file = io_job_dir / "round-1-stderr.log"
        cmd_json = io_job_dir / "round-1-cmd.json"
        prompt_file.write_text("hi\n", encoding="utf-8")
        dc.atomic_write_json(
            cmd_json,
            {
                "argv": [sys.executable, "-c", "import time; time.sleep(10)"],
                "cwd": str(self.repo),
                "promptFile": str(prompt_file),
                "resultFile": str(result_file),
                "eventsFile": str(events_dir),
                "stderrFile": str(stderr_file),
                "repoRoot": str(self.repo),
                "isWorktree": False,
                "isResume": False,
            },
        )
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, io_job),
            {
                "schemaVersion": 1,
                "jobId": io_job,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "state": "starting",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        dc.acquire_repo_lock(self.delegations, str(self.repo), io_job, owner_pid=os.getpid())
        rc_sup = dc.run_supervisor(self.delegations, io_job, round_num=1, cmd_json_path=cmd_json)
        self.assertEqual(rc_sup, 1)
        self.assertFalse(lock_path.exists())
        final_m = dc.read_json_file(dc.manifest_path_for(self.delegations, io_job)) or {}
        self.assertEqual(final_m.get("state"), "failed")
        self.assertIn("Supervisor unexpected error", str(final_m.get("errorSummary")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
