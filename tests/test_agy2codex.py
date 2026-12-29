#!/usr/bin/env python3
"""Unit and mock-process integration tests for agy2codex."""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import shutil
import signal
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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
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
    _ISOLATED_ENV_KEYS = (
        "AGY2CODEX_DEFAULT_MODEL",
        "DELEGATE_CODEX_DEFAULT_MODEL",
        "AGY2CODEX_DEFAULT_EFFORT",
        "DELEGATE_CODEX_DEFAULT_EFFORT",
        "AGY2CODEX_DEFAULT_SERVICE_TIER",
        "DELEGATE_CODEX_DEFAULT_SERVICE_TIER",
        "AGY2CODEX_BACKEND",
        "DELEGATE_CODEX_BACKEND",
        "AGY2CODEX_ALLOW_UNKNOWN_MODEL",
        "DELEGATE_CODEX_ALLOW_UNKNOWN_MODEL",
    )

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.codex_home = Path(self.tmp.name) / ".codex"
        self.codex_home.mkdir()
        clean_env = {k: v for k, v in os.environ.items() if k not in self._ISOLATED_ENV_KEYS}
        env_patcher = mock.patch.dict(os.environ, clean_env, clear=True)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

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
            os.environ.pop("AGY2CODEX_DEFAULT_EFFORT", None)
            os.environ.pop("DELEGATE_CODEX_DEFAULT_EFFORT", None)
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

        # Explicit AGY2CODEX_DEFAULT_EFFORT env override sets cliEffort explicitly
        with mock.patch.dict(
            os.environ,
            {"DELEGATE_CODEX_DEFAULT_MODEL": "sol", "AGY2CODEX_DEFAULT_EFFORT": "ultra"},
            clear=False,
        ):
            os.environ.pop("AGY2CODEX_DEFAULT_MODEL", None)
            res_env_eff = dc.resolve_model_and_effort(None, None, self.codex_home)
            self.assertEqual(res_env_eff["effectiveModel"], "gpt-6.2-sol")
            self.assertEqual(res_env_eff["cliModel"], "gpt-6.2-sol")
            self.assertEqual(res_env_eff["effectiveEffort"], "ultra")
            self.assertEqual(res_env_eff["cliEffort"], "ultra")
            self.assertFalse(res_env_eff["inheritedEffort"])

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

    def test_default_effort_env_override_clamp_and_precedence(self) -> None:
        (self.codex_home / "config.toml").write_text(
            'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "high"\n',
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
                    "slug": "gpt-6-luna",
                    "display_name": "GPT-6-Luna",
                    "visibility": "list",
                    "priority": 2,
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

        # 1. Unset env -> inherits config.toml ("high"), source="config", override=None
        with mock.patch.dict(os.environ, {}, clear=False):
            for k in (
                "AGY2CODEX_DEFAULT_MODEL",
                "DELEGATE_CODEX_DEFAULT_MODEL",
                "AGY2CODEX_DEFAULT_EFFORT",
                "DELEGATE_CODEX_DEFAULT_EFFORT",
            ):
                os.environ.pop(k, None)
            info = dc.load_models_info(self.codex_home)
            self.assertEqual(info["defaultEffort"], "high")
            self.assertEqual(info["codexConfigEffort"], "high")
            self.assertEqual(info["defaultEffortSource"], "config")
            self.assertIsNone(info["defaultEffortOverride"])
            res = dc.resolve_model_and_effort(None, None, self.codex_home)
            self.assertEqual(res["effectiveEffort"], "high")
            self.assertIsNone(res["cliEffort"])
            self.assertTrue(res["inheritedEffort"])

        # 2. AGY2CODEX_DEFAULT_EFFORT overrides config.toml and takes precedence over legacy fallback
        with mock.patch.dict(
            os.environ,
            {
                "AGY2CODEX_DEFAULT_EFFORT": "medium",
                "DELEGATE_CODEX_DEFAULT_EFFORT": "low",
            },
            clear=False,
        ):
            info = dc.load_models_info(self.codex_home)
            self.assertEqual(info["defaultEffort"], "medium")
            self.assertEqual(info["codexConfigEffort"], "high")
            self.assertEqual(info["defaultEffortSource"], "env")
            self.assertEqual(info["defaultEffortOverride"], "medium")

            res = dc.resolve_model_and_effort(None, None, self.codex_home)
            self.assertEqual(res["effectiveEffort"], "medium")
            self.assertEqual(res["cliEffort"], "medium")
            self.assertFalse(res["inheritedEffort"])

            # Explicit --effort overrides env
            res_exp = dc.resolve_model_and_effort(None, "ultra", self.codex_home)
            self.assertEqual(res_exp["effectiveEffort"], "ultra")
            self.assertEqual(res_exp["cliEffort"], "ultra")

            # Explicit --effort config inherits config.toml ignoring env
            res_cfg = dc.resolve_model_and_effort(None, "config", self.codex_home)
            self.assertEqual(res_cfg["effectiveEffort"], "high")
            self.assertIsNone(res_cfg["cliEffort"])
            self.assertTrue(res_cfg["inheritedEffort"])

            # Explicit invalid effort still raises ValueError
            with self.assertRaises(ValueError):
                dc.resolve_model_and_effort(None, "bogus-level", self.codex_home)

        # 3. Legacy fallback DELEGATE_CODEX_DEFAULT_EFFORT works when primary is unset/blank
        with mock.patch.dict(
            os.environ,
            {
                "AGY2CODEX_DEFAULT_EFFORT": "  ",
                "DELEGATE_CODEX_DEFAULT_EFFORT": "low",
            },
            clear=False,
        ):
            info = dc.load_models_info(self.codex_home)
            self.assertEqual(info["defaultEffort"], "low")
            self.assertEqual(info["defaultEffortSource"], "env")
            self.assertEqual(info["defaultEffortOverride"], "low")

        # 4. config / inherit sentinels fall back to config.toml
        for sentinel in ("config", "inherit", "CONFIG"):
            with mock.patch.dict(
                os.environ, {"AGY2CODEX_DEFAULT_EFFORT": sentinel}, clear=False
            ):
                os.environ.pop("DELEGATE_CODEX_DEFAULT_EFFORT", None)
                info = dc.load_models_info(self.codex_home)
                self.assertEqual(info["defaultEffort"], "high")
                self.assertEqual(info["defaultEffortSource"], "config")
                self.assertIsNone(info["defaultEffortOverride"])
                res = dc.resolve_model_and_effort(None, None, self.codex_home)
                self.assertEqual(res["effectiveEffort"], "high")
                self.assertIsNone(res["cliEffort"])
                self.assertTrue(res["inheritedEffort"])

        # 5. Inherited env effort unsupported by model clamps gracefully (never raises)
        with mock.patch.dict(
            os.environ, {"AGY2CODEX_DEFAULT_EFFORT": "ultra"}, clear=False
        ):
            res_luna = dc.resolve_model_and_effort("luna", None, self.codex_home)
            self.assertEqual(res_luna["effectiveModel"], "gpt-6-luna")
            self.assertEqual(res_luna["effectiveEffort"], "max")
            self.assertEqual(res_luna["cliEffort"], "max")
            self.assertIsNotNone(res_luna["adjustedEffortReason"])

        with mock.patch.dict(
            os.environ, {"AGY2CODEX_DEFAULT_EFFORT": "bogus"}, clear=False
        ):
            res_clamp = dc.resolve_model_and_effort("astra", None, self.codex_home)
            self.assertEqual(res_clamp["effectiveEffort"], "medium")
            self.assertEqual(res_clamp["cliEffort"], "medium")
            self.assertIsNotNone(res_clamp["adjustedEffortReason"])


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

        ro_cmd = dc.build_codex_exec_cmd(
            codex_bin="/usr/local/bin/codex",
            work_dir="/tmp/repo",
            mode="readonly",
            schema_path=Path("/tmp/schema.json"),
            result_path=Path("/tmp/res.json"),
            cli_model="gpt-6.3-astra",
            cli_effort="high",
            worktree=False,
            is_git_repo=True,
            images=[],
        )
        self.assertIn("--sandbox", ro_cmd)
        self.assertIn("read-only", ro_cmd)
        self.assertIn('approval_policy="never"', ro_cmd)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", ro_cmd)
        self.assertNotIn("--worktree", ro_cmd)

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

        ro_resume_cmd = dc.build_codex_resume_cmd(
            codex_bin="/usr/local/bin/codex",
            thread_id="01999-tid",
            mode="readonly",
            schema_path=Path("/tmp/schema.json"),
            result_path=Path("/tmp/res.json"),
            cli_model=None,
            cli_effort="high",
            is_git_repo=True,
            images=[],
        )
        self.assertEqual(ro_resume_cmd[:3], ["/usr/local/bin/codex", "exec", "resume"])
        self.assertIn('approval_policy="never"', ro_resume_cmd)
        self.assertIn('sandbox_mode="read-only"', ro_resume_cmd)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", ro_resume_cmd)
        self.assertNotIn("--sandbox", ro_resume_cmd)
        self.assertEqual(ro_resume_cmd[-2:], ["01999-tid", "-"])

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


class TestManifestDiffStat(unittest.TestCase):
    def test_cap_preserves_whole_utf8_characters_and_is_idempotent(self) -> None:
        cap = dc._cap_manifest_diff_stat
        suffix = "\n... [truncated]"
        prefix = "src/文"
        for char in ("é", "界", "😀"):
            original = prefix + char + "x" * 32
            width = len(char.encode("utf-8"))
            for available in range(1, width + 1):
                with self.subTest(char=char, available=available):
                    limit = len((prefix + suffix).encode("utf-8")) + available
                    capped = cap(original, limit)
                    self.assertEqual(capped, prefix + (char if available == width else "") + suffix)
                    self.assertLessEqual(len(capped.encode("utf-8")), limit)
                    self.assertNotIn("\ufffd", capped)
                    self.assertEqual(cap(capped, limit), capped)

    def test_cap_preserves_short_and_exact_size_strings_and_respects_tiny_limits(self) -> None:
        cap = dc._cap_manifest_diff_stat
        self.assertEqual(cap("文"), "文")
        self.assertEqual(cap("文", 3), "文")
        suffix = "\n... [truncated]"
        for limit in range(len(suffix.encode("utf-8"))):
            with self.subTest(limit=limit):
                capped = cap("😀" * 10, limit)
                self.assertLessEqual(len(capped.encode("utf-8")), limit)
                self.assertNotIn("\ufffd", capped)
                self.assertEqual(cap(capped, limit), capped)
        self.assertEqual(cap("😀" * 10, len(suffix.encode("utf-8"))), suffix)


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

    def test_strict_result_schema_validation(self) -> None:
        base = {
            "status": "done",
            "summary": "all good",
            "files_changed": ["src/a.py"],
            "verification": [
                {"command": "pytest", "passed": True, "output_excerpt": "1 passed"}
            ],
            "question_for_parent": None,
            "options": [],
            "blocker_reason": None,
        }
        ok, parsed, err = dc.validate_result_payload(base)
        self.assertTrue(ok, err)
        self.assertEqual(parsed, base)

        # Reject extra top-level key (additionalProperties: false)
        extra = dict(base, unexpected="nope")
        ok, _, err = dc.validate_result_payload(extra)
        self.assertFalse(ok)
        self.assertIn("extra", str(err).lower())

        # Reject missing required nullable keys
        for nullable_key in ("question_for_parent", "blocker_reason"):
            missing = dict(base)
            del missing[nullable_key]
            ok, _, err = dc.validate_result_payload(missing)
            self.assertFalse(ok)
            self.assertIn(nullable_key, str(err))

        # Reject non-string elements in files_changed and options
        bad_files = dict(base, files_changed=["ok.py", 123])
        self.assertFalse(dc.validate_result_payload(bad_files)[0])
        bad_opts = dict(base, options=["A", None])
        self.assertFalse(dc.validate_result_payload(bad_opts)[0])

        # Reject bad verification items: missing key, extra key, non-bool passed, non-dict
        bad_verifications = [
            ["not-a-dict"],
            [{"command": "pytest", "passed": True}],
            [{"command": "pytest", "passed": True, "output_excerpt": "ok", "extra": 1}],
            [{"command": "pytest", "passed": "true", "output_excerpt": "ok"}],
            [{"command": "pytest", "passed": 1, "output_excerpt": "ok"}],
            [{"command": 123, "passed": True, "output_excerpt": "ok"}],
            [{"command": "pytest", "passed": True, "output_excerpt": None}],
        ]
        for bv in bad_verifications:
            ok, _, _ = dc.validate_result_payload(dict(base, verification=bv))
            self.assertFalse(ok, f"Expected rejection for verification={bv!r}")

    def test_protocol_footers_include_execution_discipline(self) -> None:
        for text in (
            dc.PROTOCOL_FOOTER_START,
            dc.PROTOCOL_FOOTER_RESUME,
        ):
            self.assertIn("Output quality comes first", text)
            self.assertIn("thoroughly before editing", text)
            self.assertIn("yield_time_ms", text)
            self.assertIn("verify exit codes", text)
            self.assertNotIn("Run ONLY", text)
            self.assertNotIn("cap verbose command output", text)

        dev = dc.PROTOCOL_DEVELOPER_INSTRUCTIONS
        self.assertIn("DELEGATION CONTRACT", dev)
        self.assertIn("Output quality first", dev)
        self.assertIn("yield_time_ms", dev)
        self.assertNotIn("Run ONLY", dev)
        self.assertNotIn("cap verbose command output", dev)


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
        for k in list(self.base_env.keys()):
            if k.startswith("AGY2CODEX_") or k.startswith("DELEGATE_CODEX_"):
                self.base_env.pop(k, None)
        self.base_env.update(
            {
                "CODEX_BIN": str(self.fake_codex),
                "CODEX_HOME": str(self.codex_home),
                "AGY2CODEX_DIR": str(self.delegations),
                "AGY2CODEX_BACKEND": "exec",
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

            if "MODE:DUMP_PROMPT:" in prompt:
                for line in prompt.splitlines():
                    if line.startswith("MODE:DUMP_PROMPT:"):
                        dump_path = Path(line.split("MODE:DUMP_PROMPT:", 1)[1].strip())
                        dump_path.write_text(prompt, encoding="utf-8")
                        break

            print(json.dumps({"type": "thread.started", "thread_id": tid}), flush=True)
            print(json.dumps({"type": "turn.started"}), flush=True)

            if "MODE:BARRIER_DONE:" in prompt:
                barrier_path = None
                for line in prompt.splitlines():
                    if line.startswith("MODE:BARRIER_DONE:"):
                        barrier_path = Path(line.split("MODE:BARRIER_DONE:", 1)[1].strip())
                        break
                print(json.dumps({
                    "type": "item.started",
                    "item": {"id": "item_1", "type": "command_execution", "command": "/bin/zsh -lc \\"barrier_work\\""}
                }), flush=True)
                if barrier_path is not None:
                    deadline = time.monotonic() + 15.0
                    while time.monotonic() < deadline and not barrier_path.exists():
                        time.sleep(0.02)

            if "MODE:SLEEP_DONE:" in prompt:
                delay = 0.4
                for line in prompt.splitlines():
                    if line.startswith("MODE:SLEEP_DONE:"):
                        delay = float(line.split("MODE:SLEEP_DONE:", 1)[1].strip())
                        break
                print(json.dumps({
                    "type": "item.started",
                    "item": {"id": "item_1", "type": "command_execution", "command": "/bin/zsh -lc \\"sleep_work\\""}
                }), flush=True)
                time.sleep(delay)

            if "MODE:DELAYED_FINALIZE:" in prompt:
                marker_path = None
                for line in prompt.splitlines():
                    if line.startswith("MODE:DELAYED_FINALIZE:"):
                        marker_path = Path(line.split("MODE:DELAYED_FINALIZE:", 1)[1].strip())
                        break
                # Emit turn.completed BEFORE writing -o result_file and exiting
                print(json.dumps({"type": "turn.completed"}), flush=True)
                if marker_path is not None:
                    marker_path.write_text("turn_completed", encoding="utf-8")
                    release_path = Path(str(marker_path) + ".go")
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not release_path.exists():
                        time.sleep(0.02)
                else:
                    time.sleep(0.5)
                result = {
                    "status": "done",
                    "summary": "Delayed finalize done",
                    "files_changed": [],
                    "verification": [],
                    "question_for_parent": None,
                    "options": [],
                    "discovered_invariants": [],
                    "tried_and_rejected": [],
                    "blocker_reason": None,
                }
                Path(out_file).write_text(json.dumps(result), encoding="utf-8")
                sys.exit(0)

            if "MODE:NONZERO_WITH_DONE" in prompt:
                result = {
                    "status": "done",
                    "summary": "Should be rejected due to non-zero exit code",
                    "files_changed": [],
                    "verification": [],
                    "question_for_parent": None,
                    "options": [],
                    "discovered_invariants": [],
                    "tried_and_rejected": [],
                    "blocker_reason": None,
                }
                Path(out_file).write_text(json.dumps(result), encoding="utf-8")
                print(json.dumps({"type": "turn.completed"}), flush=True)
                sys.exit(1)

            if "MODE:TURN_FAILED_WITH_DONE" in prompt:
                result = {
                    "status": "done",
                    "summary": "Should be rejected due to turn.failed",
                    "files_changed": [],
                    "verification": [],
                    "question_for_parent": None,
                    "options": [],
                    "discovered_invariants": [],
                    "tried_and_rejected": [],
                    "blocker_reason": None,
                }
                Path(out_file).write_text(json.dumps(result), encoding="utf-8")
                print(json.dumps({"type": "turn.failed", "error": {"message": "Upstream API failure"}}), flush=True)
                sys.exit(0)

            if "MODE:CONFLICTING_OUTPUT" in prompt:
                fallback_msg = {
                    "status": "need_parent_input",
                    "summary": "Fallback says need input",
                    "files_changed": [],
                    "verification": [],
                    "question_for_parent": "Should fallback win?",
                    "options": ["no"],
                    "discovered_invariants": [],
                    "tried_and_rejected": [],
                    "blocker_reason": None,
                }
                print(json.dumps({
                    "type": "item.completed",
                    "item": {"id": "item_msg", "type": "agent_message", "text": json.dumps(fallback_msg)}
                }), flush=True)
                result = {
                    "status": "done",
                    "summary": "Output file wins on exit 0",
                    "files_changed": [],
                    "verification": [],
                    "question_for_parent": None,
                    "options": [],
                    "discovered_invariants": [],
                    "tried_and_rejected": [],
                    "blocker_reason": None,
                }
                Path(out_file).write_text(json.dumps(result), encoding="utf-8")
                print(json.dumps({"type": "turn.completed"}), flush=True)
                sys.exit(0)

            if "MODE:CORRUPT_OUTPUT" in prompt:
                print(json.dumps({
                    "type": "item.completed",
                    "item": {"id": "item_msg", "type": "agent_message", "text": "not valid json either"}
                }), flush=True)
                Path(out_file).write_text("{corrupt json", encoding="utf-8")
                print(json.dumps({"type": "turn.completed"}), flush=True)
                sys.exit(0)

            if "MODE:TAKEOVER_LATE_WRITE" in prompt:
                def _on_sigint_write_done(signum, frame):
                    result = {
                        "status": "done",
                        "summary": "Late write during human_takeover must NOT publish",
                        "files_changed": [],
                        "verification": [],
                        "question_for_parent": None,
                        "options": [],
                        "discovered_invariants": [],
                        "tried_and_rejected": [],
                        "blocker_reason": None,
                    }
                    Path(out_file).write_text(json.dumps(result), encoding="utf-8")
                    print(json.dumps({"type": "turn.completed"}), flush=True)
                    sys.exit(0)
                signal.signal(signal.SIGINT, _on_sigint_write_done)
                time.sleep(30)
                sys.exit(0)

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
                    "discovered_invariants": [],
                    "tried_and_rejected": [],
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
                    "discovered_invariants": [],
                    "tried_and_rejected": [],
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
                "discovered_invariants": [],
                "tried_and_rejected": [],
                "blocker_reason": None,
            }
            Path(out_file).write_text(json.dumps(result), encoding="utf-8")
            print(json.dumps({"type": "turn.completed"}), flush=True)
            sys.exit(0)
            """
        )
        return _write_executable(path, script)

    def _run_cli_full(
        self, *args: str, env_override: Optional[dict] = None
    ) -> Tuple[int, str, str]:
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
        return proc.returncode, proc.stdout, proc.stderr

    def _run_cli(self, *args: str, env_override: Optional[dict] = None) -> Tuple[int, dict]:
        rc, out, _ = self._run_cli_full(*args, env_override=env_override)
        data = json.loads(out) if out.strip() else {}
        return rc, data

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
        self.assertIsNone(waited["result"])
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
        self.assertIsNone(waited["result"])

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
            for k in list(e.keys()):
                if k.startswith("AGY2CODEX_") or k.startswith("DELEGATE_CODEX_"):
                    e.pop(k, None)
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

    def test_phase2_exec_worktree_registers_on_discovery(self):
        for mode in ("readonly", "workspace"):
            home = self.root / ("exec-" + mode)
            env = dict(self.base_env, CODEX_HOME=str(home))
            rc, data = self._run_cli("start", "--repo", str(self.repo), "--mode", mode,
                                     "--worktree", "--prompt", "MODE:SLEEP_TAKEOVER", env_override=env)
            self.assertEqual(rc, 0, data)
            job = data["jobId"]
            try:
                checkout = data["workDir"]
                self.assertNotEqual(checkout, str(self.repo))
                state = dc.workspace.inspect_checkout_state(self.delegations, checkout)
                holder = state.readers[job] if mode == "readonly" else state.writer
                self.assertEqual((holder.job_id, holder.run_id), (job, data["runId"]))
            finally:
                self.assertEqual(self._run_cli("cancel", job, env_override=env)[0], 0)
            self.assertIsNone(dc.workspace.inspect_checkout_state(self.delegations, checkout))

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

    def test_default_effort_env_cli_start_and_resume_legacy_preservation(self) -> None:
        # 1. models --json surfaces defaultEffortSource & defaultEffortOverride
        rc_m0, m0 = self._run_cli("models", "--json")
        self.assertEqual(rc_m0, 0, m0)
        self.assertEqual(m0["defaultEffort"], "low")
        self.assertEqual(m0["defaultEffortSource"], "config")
        self.assertIsNone(m0["defaultEffortOverride"])

        eff_env = dict(self.base_env)
        eff_env["AGY2CODEX_DEFAULT_EFFORT"] = "high"
        rc_m1, m1 = self._run_cli("models", "--json", env_override=eff_env)
        self.assertEqual(rc_m1, 0, m1)
        self.assertEqual(m1["defaultEffort"], "high")
        self.assertEqual(m1["defaultEffortSource"], "env")
        self.assertEqual(m1["defaultEffortOverride"], "high")

        # 2. start with AGY2CODEX_DEFAULT_EFFORT=high passes -c model_reasoning_effort="high"
        r1_args_dump = self.root / "eff_r1.json"
        r2_args_dump = self.root / "eff_r2.json"
        rc_s1, s1 = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--prompt",
            f"MODE:DUMP_ARGS:{r1_args_dump}\nMODE:ASK_PARENT",
            env_override=eff_env,
        )
        self.assertEqual(rc_s1, 0, s1)
        job_id = s1["jobId"]
        self.assertEqual(s1["effort"], "high")
        self.assertEqual(self._run_cli("wait", job_id, "--timeout", "15", env_override=eff_env)[0], 0)
        self.assertIn('model_reasoning_effort="high"', json.loads(r1_args_dump.read_text(encoding="utf-8")))

        # 3. Simulate legacy manifest with explicitEffort=None, effort="high", while env changes to "ultra"
        mpath = dc.manifest_path_for(self.delegations, job_id)
        legacy = json.loads(mpath.read_text(encoding="utf-8"))
        legacy["explicitEffort"] = None
        legacy["effort"] = "high"
        dc.atomic_write_json(mpath, legacy)

        changed_env = dict(self.base_env)
        changed_env["AGY2CODEX_DEFAULT_EFFORT"] = "ultra"
        # Resume without --effort must preserve manifest's previous effective effort ("high")
        rc_r2, r2 = self._run_cli(
            "resume",
            job_id,
            "--message",
            f"MODE:DUMP_ARGS:{r2_args_dump}\nUse beta.txt",
            env_override=changed_env,
        )
        self.assertEqual(rc_r2, 0, r2)
        self.assertEqual(r2["effort"], "high")
        self.assertEqual(self._run_cli("wait", job_id, "--timeout", "15", env_override=changed_env)[0], 0)
        self.assertIn('model_reasoning_effort="high"', json.loads(r2_args_dump.read_text(encoding="utf-8")))

        # 4. Explicit invalid --effort on resume is rejected
        rc_bad, bad = self._run_cli(
            "resume", job_id, "--effort", "not-a-valid-effort", "--message", "hi", env_override=changed_env
        )
        self.assertNotEqual(rc_bad, 0)
        self.assertEqual(bad.get("error"), "invalid_argument")

    def test_resume_spec_alias_combine_and_dual_flag_conflict(self) -> None:
        rc_st, started = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "MODE:ASK_PARENT"
        )
        self.assertEqual(rc_st, 0, started)
        job_id = started["jobId"]
        self.assertEqual(self._run_cli("wait", job_id, "--timeout", "15")[0], 0)

        spec_file = self.root / "followup.md"
        spec_file.write_text("Spec body from --spec file\n", encoding="utf-8")
        other_file = self.root / "other.md"
        other_file.write_text("Other file\n", encoding="utf-8")

        # Passing BOTH --spec and --message-file must reject cleanly with exit code 2
        rc_conf, conf = self._run_cli(
            "resume", job_id, "--spec", str(spec_file), "--message-file", str(other_file)
        )
        self.assertEqual(rc_conf, 2, conf)
        self.assertEqual(conf.get("error"), "conflicting_arguments")

        # Combining --spec with inline --message works and appends PROTOCOL_FOOTER_RESUME
        prompt_dump = self.root / "resume_spec_prompt.txt"
        rc_res, resumed = self._run_cli(
            "resume",
            job_id,
            "--spec",
            str(spec_file),
            "--message",
            f"MODE:DUMP_PROMPT:{prompt_dump}\nInline note for beta.txt",
        )
        self.assertEqual(rc_res, 0, resumed)
        rc_w2, w2 = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_w2, 0, w2)
        self.assertEqual(w2["state"], "done")
        dumped = prompt_dump.read_text(encoding="utf-8")
        self.assertIn("Spec body from --spec file", dumped)
        self.assertIn("Inline note for beta.txt", dumped)
        self.assertIn("Output quality comes first", dumped)

    def test_wait_heartbeat_emits_to_stderr_and_keeps_stdout_pure_json(self) -> None:
        barrier = self.root / "hb_release.go"
        rc_st, started = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", f"MODE:BARRIER_DONE:{barrier}"
        )
        self.assertEqual(rc_st, 0, started)
        job_id = started["jobId"]

        proc = subprocess.Popen(
            [
                sys.executable,
                str(SRC_DIR / "agy2codex.py"),
                "wait",
                job_id,
                "--timeout",
                "15",
                "--poll-interval",
                "0.05",
                "--heartbeat",
                "0.1",
            ],
            env=dict(self.base_env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        hb_lines: list = []
        stderr_lines: list = []
        try:
            assert proc.stderr is not None
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                line = proc.stderr.readline()
                if not line:
                    break
                stderr_lines.append(line.rstrip("\n"))
                if line.startswith("[agy2codex] "):
                    hb_lines.append(line.rstrip("\n"))
                    barrier.write_text("go", encoding="utf-8")
                    break
            if not barrier.exists():
                barrier.write_text("go", encoding="utf-8")
            stdout_text, rest_stderr = proc.communicate(timeout=15)
            if rest_stderr:
                stderr_lines.extend(rest_stderr.splitlines())
                hb_lines.extend(
                    ln for ln in rest_stderr.splitlines() if ln.startswith("[agy2codex] ")
                )
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)

        stderr_text = "\n".join(stderr_lines)
        self.assertEqual(proc.returncode, 0, f"stdout={stdout_text!r} stderr={stderr_text!r}")
        # stdout MUST be strictly one valid JSON object
        waited = json.loads(stdout_text)
        self.assertEqual(waited["state"], "done")
        # stderr MUST contain compact heartbeat progress lines
        self.assertGreaterEqual(len(hb_lines), 1, f"Expected heartbeat lines in stderr: {stderr_text!r}")
        self.assertIn(f"job={job_id}", hb_lines[0])
        self.assertIn("state=running", hb_lines[0])
        self.assertIn("round=1", hb_lines[0])
        self.assertIn("elapsed=", hb_lines[0])

    def test_phase_finalizing_delayed_result_write_and_round_timings(self) -> None:
        marker = self.root / "turn_completed.marker"
        release = Path(str(marker) + ".go")
        rc_st, started = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--prompt",
            f"MODE:DELAYED_FINALIZE:{marker}",
        )
        self.assertEqual(rc_st, 0, started)
        job_id = started["jobId"]
        mpath = Path(started["manifestPath"])
        job_dir = Path(started["jobDir"])

        # Wait until fake codex has emitted turn.completed and supervisor has flushed phase="finalizing"
        observed_finalizing = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            m_now = dc.read_json_file(mpath)
            if m_now and m_now.get("phase") == "finalizing":
                observed_finalizing = m_now
                break
            time.sleep(0.02)

        try:
            self.assertIsNotNone(observed_finalizing, "Supervisor never published phase='finalizing'")
            assert observed_finalizing is not None
            # CRITICAL: state MUST remain 'running' (NEVER early terminal state!)
            self.assertEqual(observed_finalizing["state"], "running")
            self.assertIsNone(observed_finalizing.get("endedAt"))
            self.assertIsNotNone((observed_finalizing.get("timings") or {}).get("turnCompletedAt"))
            self.assertIsNone((observed_finalizing.get("timings") or {}).get("processExitedAt"))
        finally:
            # Release fake codex so it writes delayed -o result_file and exits 0
            release.write_text("go", encoding="utf-8")

        rc_w, waited = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_w, 0, waited)
        self.assertEqual(waited["state"], "done")
        self.assertIsNone(waited["manifest"].get("phase"))
        self.assertEqual(waited["result"]["summary"], "Delayed finalize done")

        timings = waited["manifest"].get("timings")
        self.assertIsInstance(timings, dict)
        for key in (
            "spawnedAt",
            "firstEventAt",
            "turnCompletedAt",
            "stdoutEofAt",
            "processExitedAt",
            "finalizedAt",
        ):
            self.assertIsInstance(timings.get(key), str, f"Missing timing key {key}: {timings}")

        round_timings_path = job_dir / "round-1-timings.json"
        self.assertTrue(round_timings_path.is_file())
        rt_data = json.loads(round_timings_path.read_text(encoding="utf-8"))
        self.assertEqual(rt_data["jobId"], job_id)
        self.assertEqual(rt_data["round"], 1)
        self.assertEqual(rt_data["runId"], waited["manifest"]["runId"])
        self.assertEqual(rt_data["exitCode"], 0)
        for key in (
            "spawnedAt",
            "firstEventAt",
            "turnCompletedAt",
            "stdoutEofAt",
            "processExitedAt",
            "finalizedAt",
        ):
            self.assertEqual(rt_data.get(key), timings.get(key))

    def test_nonzero_exit_and_turn_failed_and_output_conflict_handling(self) -> None:
        # 1. Non-zero exit code MUST fail even when -o contains status="done"
        rc_nz, st_nz = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "MODE:NONZERO_WITH_DONE"
        )
        self.assertIn(rc_nz, (0, 1))
        rc_wnz, w_nz = self._run_cli("wait", st_nz["jobId"], "--timeout", "15")
        self.assertEqual(rc_wnz, 1, w_nz)
        self.assertEqual(w_nz["state"], "failed")
        self.assertIsNone(w_nz["result"])
        self.assertIn("non-zero code 1", str(w_nz["manifest"].get("errorSummary")))
        self.assertFalse((Path(st_nz["jobDir"]) / "result.json").exists())

        # 2. turn.failed event MUST fail even when exit_code == 0 and -o contains status="done"
        rc_tf, st_tf = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "MODE:TURN_FAILED_WITH_DONE"
        )
        self.assertIn(rc_tf, (0, 1))
        rc_wtf, w_tf = self._run_cli("wait", st_tf["jobId"], "--timeout", "15")
        self.assertEqual(rc_wtf, 1, w_tf)
        self.assertEqual(w_tf["state"], "failed")
        self.assertIsNone(w_tf["result"])
        self.assertIn("Upstream API failure", str(w_tf["manifest"].get("errorSummary")))
        self.assertFalse((Path(st_tf["jobDir"]) / "result.json").exists())

        # 3. Conflicting -o and last agent_message: prefer -o on exit_code == 0
        rc_cf, st_cf = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "MODE:CONFLICTING_OUTPUT"
        )
        self.assertEqual(rc_cf, 0, st_cf)
        rc_wcf, w_cf = self._run_cli("wait", st_cf["jobId"], "--timeout", "15")
        self.assertEqual(rc_wcf, 0, w_cf)
        self.assertEqual(w_cf["state"], "done")
        self.assertEqual(w_cf["result"]["summary"], "Output file wins on exit 0")

        # 4. Corrupt -o and invalid fallback fails cleanly
        rc_co, st_co = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "MODE:CORRUPT_OUTPUT"
        )
        self.assertIn(rc_co, (0, 1))
        rc_wco, w_co = self._run_cli("wait", st_co["jobId"], "--timeout", "15")
        self.assertEqual(rc_wco, 1, w_co)
        self.assertEqual(w_co["state"], "failed")
        self.assertIsNone(w_co["result"])
        self.assertIn("Invalid JSON", str(w_co["manifest"].get("errorSummary")))
        self.assertFalse((Path(st_co["jobDir"]) / "result.json").exists())

    def test_human_takeover_prevents_latest_result_file_overwrite(self) -> None:
        rc_st, started = self._run_cli(
            "start", "--repo", str(self.repo), "--prompt", "MODE:TAKEOVER_LATE_WRITE"
        )
        self.assertEqual(rc_st, 0, started)
        job_id = started["jobId"]
        job_dir = Path(started["jobDir"])
        latest_result = job_dir / "result.json"
        self.assertFalse(latest_result.exists())

        rc_to, to_data = self._run_cli("takeover", job_id)
        self.assertEqual(rc_to, 0, to_data)
        self.assertEqual(to_data["state"], "human_takeover")
        self.assertTrue(to_data["childStopped"])

        time.sleep(0.3)
        rc_w, waited = self._run_cli("wait", job_id, "--timeout", "10")
        self.assertEqual(rc_w, 0, waited)
        self.assertEqual(waited["state"], "human_takeover")
        # Even though the child wrote valid JSON to round-1-result.json on SIGINT and exited 0,
        # supervisor MUST NOT publish job_dir/result.json under human_takeover!
        self.assertFalse(latest_result.exists())

    def test_run_id_fencing_blocks_stale_round_manifest_and_lock_mutations(self) -> None:
        job_id = "cdx-fence-test"
        job_dir = dc.job_dir_for(self.delegations, job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        prompt_file = job_dir / "round-1-prompt.md"
        result_file = job_dir / "round-1-result.json"
        events_file = job_dir / "round-1-events.jsonl"
        stderr_file = job_dir / "round-1-stderr.log"
        cmd_json = job_dir / "round-1-cmd.json"
        prompt_file.write_text("stale round 1\n", encoding="utf-8")

        emitter = _write_executable(
            self.root / "stale-emitter",
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import json
                from pathlib import Path
                print(json.dumps({{"type": "thread.started", "thread_id": "0199-fence"}}), flush=True)
                Path({str(result_file)!r}).write_text(json.dumps({{
                    "status": "done",
                    "summary": "stale round 1 finished",
                    "files_changed": [],
                    "verification": [],
                    "question_for_parent": None,
                    "options": [],
                    "discovered_invariants": [],
                    "tried_and_rejected": [],
                    "blocker_reason": None
                }}), encoding="utf-8")
                print(json.dumps({{"type": "turn.completed"}}), flush=True)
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
                "round": 1,
                "runId": "r1-oldrun",
            },
        )
        # Manifest and repo lock have ALREADY moved on to Round 2 / r2-newrun
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, job_id),
            {
                "schemaVersion": 1,
                "harness": "agy2codex",
                "jobId": job_id,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 2,
                "runId": "r2-newrun",
                "state": "running",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
                "endedAt": None,
            },
        )
        dc.acquire_repo_lock(
            self.delegations,
            str(self.repo),
            job_id,
            owner_pid=os.getpid(),
            round_num=2,
            run_id="r2-newrun",
        )
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))

        # Direct release_repo_lock with stale round/runId MUST refuse
        self.assertFalse(
            dc.release_repo_lock(
                self.delegations, str(self.repo), job_id, expected_round=1, expected_run_id="r1-oldrun"
            )
        )
        self.assertTrue(lock_path.exists())

        # Stale Round 1 supervisor MUST NOT overwrite Round 2 manifest, latest_result_file, or repo lock
        rc = dc.run_supervisor(
            self.delegations,
            job_id,
            round_num=1,
            cmd_json_path=cmd_json,
            expected_run_id="r1-oldrun",
        )
        self.assertEqual(rc, 0)
        m_after = dc.read_json_file(dc.manifest_path_for(self.delegations, job_id)) or {}
        self.assertEqual(m_after.get("round"), 2)
        self.assertEqual(m_after.get("runId"), "r2-newrun")
        self.assertEqual(m_after.get("state"), "running")
        self.assertFalse((job_dir / "result.json").exists())
        self.assertTrue(lock_path.exists())
        lock_after = dc.read_json_file(lock_path)["writer"] or {}
        self.assertEqual(lock_after.get("runId"), "r2-newrun")

        # Also test mid-flight superseding (manifest & lock move to r2-newrun AFTER spawn, BEFORE finalize)
        dc.release_repo_lock(
            self.delegations, str(self.repo), job_id, expected_round=2, expected_run_id="r2-newrun"
        )
        dc.acquire_repo_lock(
            self.delegations,
            str(self.repo),
            job_id,
            owner_pid=os.getpid(),
            round_num=1,
            run_id="r1-oldrun",
        )
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, job_id),
            {
                "schemaVersion": 1,
                "harness": "agy2codex",
                "jobId": job_id,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": "r1-oldrun",
                "state": "starting",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
                "endedAt": None,
            },
        )
        # Child itself mutates manifest & repo lock to round 2 mid-flight before exiting
        mid_emitter = _write_executable(
            self.root / "mid-supersede-emitter",
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import json
                from pathlib import Path
                mpath = Path({str(dc.manifest_path_for(self.delegations, job_id))!r})
                m = json.loads(mpath.read_text(encoding="utf-8"))
                m["round"] = 2
                m["runId"] = "r2-newrun"
                m["state"] = "running"
                mpath.write_text(json.dumps(m), encoding="utf-8")
                lpath = Path({str(lock_path)!r})
                lk = json.loads(lpath.read_text(encoding="utf-8"))
                lk["writer"]["round"] = 2
                lk["writer"]["runId"] = "r2-newrun"
                lpath.write_text(json.dumps(lk), encoding="utf-8")
                Path({str(result_file)!r}).write_text(json.dumps({{
                    "status": "done",
                    "summary": "late round 1",
                    "files_changed": [],
                    "verification": [],
                    "question_for_parent": None,
                    "options": [],
                    "discovered_invariants": [],
                    "tried_and_rejected": [],
                    "blocker_reason": None
                }}), encoding="utf-8")
                print(json.dumps({{"type": "turn.completed"}}), flush=True)
                """
            ),
        )
        dc.atomic_write_json(
            cmd_json,
            {
                "argv": [str(mid_emitter)],
                "cwd": str(self.repo),
                "promptFile": str(prompt_file),
                "resultFile": str(result_file),
                "eventsFile": str(events_file),
                "stderrFile": str(stderr_file),
                "repoRoot": str(self.repo),
                "isWorktree": False,
                "isResume": False,
                "round": 1,
                "runId": "r1-oldrun",
            },
        )
        rc2 = dc.run_supervisor(
            self.delegations,
            job_id,
            round_num=1,
            cmd_json_path=cmd_json,
            expected_run_id="r1-oldrun",
        )
        self.assertEqual(rc2, 0)
        m_after2 = dc.read_json_file(dc.manifest_path_for(self.delegations, job_id)) or {}
        self.assertEqual(m_after2.get("round"), 2)
        self.assertEqual(m_after2.get("runId"), "r2-newrun")
        self.assertEqual(m_after2.get("state"), "running")
        self.assertFalse((job_dir / "result.json").exists())
        self.assertTrue(lock_path.exists())

        # Matching round + runId releases cleanly
        self.assertTrue(
            dc.release_repo_lock(
                self.delegations, str(self.repo), job_id, expected_round=2, expected_run_id="r2-newrun"
            )
        )
        self.assertFalse(lock_path.exists())

    def test_takeover_exec_and_cancel_refuse_when_child_still_alive(self) -> None:
        job_id = "cdx-alive-child-test"
        dc.acquire_repo_lock(
            self.delegations,
            str(self.repo),
            job_id,
            owner_pid=os.getpid(),
            round_num=1,
            run_id="r1-alive",
        )
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, job_id),
            {
                "schemaVersion": 1,
                "harness": "agy2codex",
                "jobId": job_id,
                "childThreadId": "01999999-0000-7000-8000-000000000001",
                "childPid": os.getpid(),
                "supervisorPid": None,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": "r1-alive",
                "state": "running",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
                "endedAt": None,
            },
        )
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))

        # 1. takeover --exec MUST refuse to os.execvpe and keep repo lock when child_stopped=False
        captured: list = []
        args_to = dc.build_parser().parse_args(["takeover", job_id, "--exec"])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "terminate_pid_gracefully", return_value=False),
            mock.patch.object(os, "execvpe", side_effect=AssertionError("os.execvpe must not be called")),
            mock.patch.object(dc, "_emit_json", side_effect=captured.append),
        ):
            rc_to = dc.cmd_takeover(args_to)
        self.assertEqual(rc_to, 1)
        self.assertEqual(captured[-1]["error"], "child_still_alive")
        self.assertFalse(captured[-1]["childStopped"])
        self.assertTrue(lock_path.exists())

        # 2. cancel on human_takeover MUST refuse with already_human_takeover without signaling
        captured_ht: list = []
        args_can_ht = dc.build_parser().parse_args(["cancel", job_id])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(
                dc,
                "terminate_pid_gracefully",
                side_effect=AssertionError("must not signal when already human_takeover"),
            ),
            mock.patch.object(dc, "_emit_json", side_effect=captured_ht.append),
        ):
            rc_can_ht = dc.cmd_cancel(args_can_ht)
        self.assertEqual(rc_can_ht, 1)
        self.assertEqual(captured_ht[-1]["error"], "already_human_takeover")
        self.assertEqual(
            (dc.read_json_file(dc.manifest_path_for(self.delegations, job_id)) or {}).get("state"),
            "human_takeover",
        )

        # 3. cancel on a running job MUST report childStopped=False, return non-zero, and keep repo lock when child still alive
        repo2 = _make_git_repo(self.root / "repo-cancel-alive")
        job_id_2 = "cdx-alive-child-cancel"
        dc.acquire_repo_lock(
            self.delegations,
            str(repo2),
            job_id_2,
            owner_pid=os.getpid(),
            round_num=1,
            run_id="r1-alive-can",
        )
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, job_id_2),
            {
                "schemaVersion": 1,
                "harness": "agy2codex",
                "jobId": job_id_2,
                "childThreadId": "01999999-0000-7000-8000-000000000002",
                "childPid": os.getpid(),
                "supervisorPid": None,
                "repoRoot": str(repo2),
                "workDir": str(repo2),
                "isWorktree": False,
                "round": 1,
                "runId": "r1-alive-can",
                "state": "running",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
                "endedAt": None,
            },
        )
        lock_path_2, _ = dc.repo_lock_paths(self.delegations, str(repo2))
        captured_can: list = []
        args_can = dc.build_parser().parse_args(["cancel", job_id_2])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "terminate_pid_gracefully", return_value=False),
            mock.patch.object(dc, "_emit_json", side_effect=captured_can.append),
        ):
            rc_can = dc.cmd_cancel(args_can)
        self.assertEqual(rc_can, 1)
        self.assertFalse(captured_can[-1]["ok"])
        self.assertFalse(captured_can[-1]["childStopped"])
        self.assertEqual(captured_can[-1]["error"], "child_still_alive")
        self.assertTrue(lock_path_2.exists())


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
                "tokenUsage": {"total": {"totalTokens": 100}},
                "roundTokenUsage": {"totalTokens": 50},
                "contextWindowFillPct": 90,
                "lastInputFillPct": 80,
                "handoffRecommended": True,
                "compactionCount": 1,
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
        for key in ("tokenUsage", "roundTokenUsage", "contextWindowFillPct", "lastInputFillPct"):
            self.assertIsNone(captured_pre_spawn[key])
        self.assertFalse(captured_pre_spawn["handoffRecommended"])
        self.assertEqual(captured_pre_spawn["compactionCount"], 0)
        self.assertIsNone(captured_pre_spawn.get("errorSummary"))
        job_dir = dc.job_dir_for(self.delegations, stale_tool_job)
        record = dc.read_json_file(job_dir / "round-2-record.json")
        self.assertEqual(record["state"], "failed")
        self.assertEqual(record["compactionCount"], 0)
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
                    "discovered_invariants": [],
                    "tried_and_rejected": [],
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
        dc.acquire_repo_lock(
            self.delegations, str(self.repo), job_id, owner_pid=os.getpid(), round_num=1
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


DUAL_MOCK_CODEX_SCRIPT = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json
    import os
    import sys
    import threading
    import time
    from pathlib import Path

    args = sys.argv[1:]
    rpc_log_path = os.environ.get("MOCK_RPC_LOG", "")
    log_lock = threading.Lock()

    def log_entry(entry):
        if not rpc_log_path:
            return
        with log_lock:
            with open(rpc_log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\\n")
                fh.flush()

    if args and args[0] == "exec":
        out_file = None
        i = 0
        while i < len(args):
            if args[i] == "-o" and i + 1 < len(args):
                out_file = args[i + 1]
                i += 2
            else:
                i += 1
        prompt = sys.stdin.read()
        tid = "01999999-exec-7000-8000-000000000001"
        print(json.dumps({"type": "thread.started", "thread_id": tid}), flush=True)
        print(json.dumps({"type": "turn.started"}), flush=True)
        if "MODE:EXEC_SLOW" in prompt:
            time.sleep(5.0)
        res = {
            "status": "done",
            "summary": "exec done",
            "files_changed": [],
            "verification": [],
            "question_for_parent": None,
            "options": [],
            "discovered_invariants": [],
            "tried_and_rejected": [],
            "blocker_reason": None,
        }
        if out_file:
            Path(out_file).write_text(json.dumps(res), encoding="utf-8")
        print(json.dumps({"type": "turn.completed"}), flush=True)
        sys.exit(0)

    if not args or args[0] != "app-server":
        sys.stderr.write(f"unexpected mock codex args: {args}\\n")
        sys.exit(2)

    write_lock = threading.Lock()
    state_lock = threading.Lock()
    active_thread_id = None
    active_turn_id = None
    active_cwd = os.getcwd()
    turn_counter = 0
    steered_messages = []
    steer_event = threading.Event()
    interrupt_event = threading.Event()

    def send(obj):
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\\n"
        with write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def run_turn(thread_id, turn_id, params):
        global active_turn_id
        input_items = params.get("input") or []
        prompt_text = "\\n".join(
            it.get("text", "") for it in input_items if isinstance(it, dict) and it.get("type") == "text"
        )
        cwd = params.get("cwd") or active_cwd

        send({
            "method": "turn/started",
            "params": {
                "threadId": thread_id,
                "turn": {"id": turn_id, "items": [], "status": "inProgress"},
            },
        })

        if "MODE:WAIT_INTERRUPT" in prompt_text:
            send({
                "method": "item/started",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "item": {
                        "type": "commandExecution",
                        "id": "cmd-int-1",
                        "command": "sleep 60",
                        "status": "inProgress",
                    },
                },
            })
            interrupt_event.wait(timeout=8.0)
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

        if "MODE:SLOW_STEER" in prompt_text:
            send({
                "method": "item/started",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "item": {
                        "type": "commandExecution",
                        "id": "cmd-steer-1",
                        "command": "pytest -q",
                        "status": "inProgress",
                    },
                },
            })
            steer_event.wait(timeout=8.0)
            time.sleep(0.05)
            with state_lock:
                joined_steers = "; ".join(steered_messages)
            payload = json.dumps({
                "status": "done",
                "summary": f"Steered result: {joined_steers}",
                "files_changed": [],
                "verification": [],
                "question_for_parent": None,
                "options": [],
                "discovered_invariants": [],
                "tried_and_rejected": [],
                "blocker_reason": None,
            })
            send({
                "method": "item/agentMessage/delta",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "itemId": "msg-steer-1",
                    "delta": payload,
                },
            })
            send({
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "item": {
                        "type": "agentMessage",
                        "id": "msg-steer-1",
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

        if "MODE:NEED_PARENT_INPUT" in prompt_text:
            payload = json.dumps({
                "status": "need_parent_input",
                "summary": "Need clarification from parent",
                "files_changed": [],
                "verification": [],
                "question_for_parent": "Should we use A or B?",
                "options": ["Option A", "Option B"],
                "discovered_invariants": [],
                "tried_and_rejected": [],
                "blocker_reason": None,
            })
            send({
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "item": {
                        "type": "agentMessage",
                        "id": "msg-ask-1",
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

        if "MODE:EXIT_42_AFTER_COMPLETE" in prompt_text:
            payload = json.dumps({
                "status": "done",
                "summary": "Should fail because stdio exited 42 after turn/completed",
                "files_changed": [],
                "verification": [],
                "question_for_parent": None,
                "options": [],
                "discovered_invariants": [],
                "tried_and_rejected": [],
                "blocker_reason": None,
            })
            if "DELAY_EXIT" in prompt_text:
                delayed_exit[0] = 42
            send({
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "item": {
                        "type": "agentMessage",
                        "id": "msg-exit42-1",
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
            if "DELAY_EXIT" not in prompt_text:
                os._exit(42)
            return

        if "MODE:INVALID_JSON" in prompt_text:
            send({
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "item": {
                        "type": "agentMessage",
                        "id": "msg-bad-1",
                        "phase": "final_answer",
                        "text": "not valid schema json",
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

        if "MODE:WORKTREE_EDIT" in prompt_text:
            (Path(cwd) / "wt_change.txt").write_text("edited inside managed worktree\\n", encoding="utf-8")
            payload = json.dumps({
                "status": "done",
                "summary": "Edited inside managed worktree",
                "files_changed": ["wt_change.txt"],
                "verification": [],
                "question_for_parent": None,
                "options": [],
                "discovered_invariants": [],
                "tried_and_rejected": [],
                "blocker_reason": None,
            })
            send({
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "item": {
                        "type": "agentMessage",
                        "id": "msg-wt-1",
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

        # Default / MODE:HAPPY
        if "MODE:WATCH_SLOW" in prompt_text:
            time.sleep(0.15)
        (Path(cwd) / "README.md").write_text("hello\\nupdated by app-server\\n", encoding="utf-8")
        send({
            "method": "turn/plan/updated",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "explanation": "Edit README and verify",
                "plan": [{"step": "Edit README", "status": "inProgress"}],
            },
        })
        send({
            "method": "item/started",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": {
                    "type": "commandExecution",
                    "id": "cmd-happy-1",
                    "command": "/bin/zsh -lc 'echo ok'",
                    "status": "inProgress",
                },
            },
        })
        send({
            "method": "item/completed",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": {
                    "type": "commandExecution",
                    "id": "cmd-happy-1",
                    "command": "/bin/zsh -lc 'echo ok'",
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
                "diff": "--- a/README.md\\n+++ b/README.md\\n@@ -1 +1,2 @@\\n hello\\n+updated by app-server\\n",
            },
        })
        if "MODE:COMPACT" in prompt_text:
            send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id,
                  "item": {"id": "compact-1", "type": "contextCompaction"}}})
        send({
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "tokenUsage": {
                    "total": {"totalTokens": 1234, "inputTokens": 1000, "outputTokens": 234,
                              "reasoningOutputTokens": 100, "cachedInputTokens": 500},
                    "last": {"totalTokens": 750, "inputTokens": 600, "cachedInputTokens": 400},
                    "modelContextWindow": 1000 if "MODE:HIGH_FILL" in prompt_text else 10000,
                },
            },
        })
        payload = json.dumps({
            "status": "done",
            "summary": "App-server happy completion",
            "files_changed": ["README.md"],
            "verification": [{"command": "echo ok", "passed": True, "output_excerpt": "ok"}],
            "question_for_parent": None,
            "options": [],
            "discovered_invariants": ["README.md:1 verified header"],
            "tried_and_rejected": ["Avoid the obsolete flag"],
            "blocker_reason": None,
        })
        mid = len(payload) // 2
        send({
            "method": "item/agentMessage/delta",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "itemId": "msg-happy-1",
                "delta": payload[:mid],
            },
        })
        send({
            "method": "item/agentMessage/delta",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "itemId": "msg-happy-1",
                "delta": payload[mid:],
            },
        })
        send({
            "method": "item/completed",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": {
                    "type": "agentMessage",
                    "id": "msg-happy-1",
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

    delayed_exit = [None]
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if method:
            log_entry({"method": method, "params": params})

        if method == "initialize":
            send({"id": req_id, "result": {"userAgent": "mock-codex/1.0", "platformOs": "macos"}})
        elif method == "initialized":
            pass
        elif method == "thread/start":
            active_thread_id = "01999999-appsrv-7000-8000-000000000001"
            active_cwd = params.get("cwd") or os.getcwd()
            send({"id": req_id, "result": {"thread": {"id": active_thread_id}}})
            send({"method": "thread/started", "params": {"thread": {"id": active_thread_id}}})
        elif method == "thread/inject_items":
            injection = os.environ.get("MOCK_INJECTION")
            if injection == "disconnect":
                sys.exit(1)
            if injection == "schema":
                send({"id": req_id, "error": {"code": -32600, "message": "invalid request: unknown variant output_text, expected input_text"}})
            elif injection in ("unsupported", "inline_rejected"):
                send({"id": req_id, "error": {"code": -32601, "message": "Unknown method"}})
            else:
                send({"id": req_id, "result": {}})
        elif method in ("thread/read", "thread/fork"):
            history = [{"id": name, "status": "completed", "items": []} for name in ("old", "latest")]
            tid = params["threadId"]
            if tid == "forked-thread":
                history = fork_history
            if method == "thread/fork":
                if params.get("lastTurnId") == "old":
                    history = history[:1]
                fork_history = history
                active_thread_id = tid = "forked-thread"
                active_cwd = params["cwd"]
            send({"id": req_id, "result": {"thread": {"id": tid, "turns": history}}})
        elif method == "thread/resume":
            active_thread_id = params.get("threadId") or "01999999-appsrv-7000-8000-000000000001"
            active_cwd = params.get("cwd") or os.getcwd()
            send({"id": req_id, "result": {"thread": {"id": active_thread_id}}})
        elif method == "turn/start":
            if os.environ.get("MOCK_INJECTION") == "inline_rejected":
                send({"id": req_id, "error": {"code": -32602, "message": "bad params"}})
                continue
            with state_lock:
                turn_counter += 1
                tid = f"turn_e2e_{turn_counter:03d}"
                active_turn_id = tid
                steer_event.clear()
                interrupt_event.clear()
            send({"id": req_id, "result": {"turn": {"id": tid, "items": [], "status": "inProgress"}}})
            threading.Thread(
                target=run_turn, args=(params.get("threadId") or active_thread_id, tid, params), daemon=True
            ).start()
        elif method == "turn/steer":
            with state_lock:
                expected = params.get("expectedTurnId")
                cur = active_turn_id
            if not cur or expected != cur:
                send({"id": req_id, "error": {"code": -32001, "message": f"Stale expectedTurnId: {expected} != {cur}"}})
            else:
                texts = [
                    it.get("text", "")
                    for it in (params.get("input") or [])
                    if isinstance(it, dict) and it.get("type") == "text"
                ]
                with state_lock:
                    steered_messages.append(" ".join(texts).strip())
                steer_event.set()
                send({"id": req_id, "result": {"turnId": cur}})
        elif method == "turn/interrupt":
            interrupt_event.set()
            send({"id": req_id, "result": {}})
        elif req_id is not None:
            send({"id": req_id, "error": {"code": -32601, "message": f"Unknown method {method}"}})

    if delayed_exit[0] is not None:
        time.sleep(0.2)
        sys.exit(delayed_exit[0])
    """
)


class TestAppServerBackendE2E(unittest.TestCase):
    """CLI-level end-to-end integration tests for --backend app-server, steer, watch, worktree, cancel & takeover."""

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
                            ],
                        },
                        {
                            "slug": "gpt-6.2-sol",
                            "display_name": "GPT-6.2-Sol",
                            "visibility": "list",
                            "priority": 2,
                            "default_reasoning_level": "low",
                            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.repo = _make_git_repo(self.root / "repo")
        self.mock_codex = _write_executable(self.root / "dual-mock-codex", DUAL_MOCK_CODEX_SCRIPT)
        self.rpc_log = self.root / "rpc.jsonl"
        self.base_env = os.environ.copy()
        for k in list(self.base_env.keys()):
            if k.startswith("AGY2CODEX_") or k.startswith("DELEGATE_CODEX_"):
                self.base_env.pop(k, None)
        self.base_env.update(
            {
                "CODEX_BIN": str(self.mock_codex),
                "CODEX_HOME": str(self.codex_home),
                "AGY2CODEX_DIR": str(self.delegations),
                "MOCK_RPC_LOG": str(self.rpc_log),
                "ANTIGRAVITY_CONVERSATION_ID": "agy-conv-appsrv",
                "ANTIGRAVITY_ROOT_CONVERSATION_ID": "agy-root-appsrv",
            }
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_cli(
        self, *args: str, env_override: Optional[dict] = None
    ) -> Tuple[int, dict]:
        env = dict(self.base_env)
        if env_override:
            env.update(env_override)
        proc = subprocess.run(
            [sys.executable, str(SRC_DIR / "agy2codex.py"), *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        data = json.loads(proc.stdout) if proc.stdout.strip() else {}
        return proc.returncode, data

    def _run_cli_raw(
        self, *args: str, env_override: Optional[dict] = None
    ) -> subprocess.CompletedProcess:
        env = dict(self.base_env)
        if env_override:
            env.update(env_override)
        return subprocess.run(
            [sys.executable, str(SRC_DIR / "agy2codex.py"), *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )

    def _read_rpcs(self) -> list:
        if not self.rpc_log.is_file():
            return []
        return [
            json.loads(ln)
            for ln in self.rpc_log.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]

    def _launch(self, *extra, prompt="run checks"):
        rc, data = self._run_cli("start", "--repo", str(self.repo), "--prompt", prompt, *extra)
        self.assertEqual(rc, 0, data)
        return data["jobId"]

    def _finished(self, job, expected=0):
        rc, data = self._run_cli("wait", job, "--timeout", "10")
        self.assertEqual(rc, expected, data)
        return data["manifest"]

    def _snapshot(self):
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.delegations.rglob("*") if p.is_file()}

    def _gate_cli(self, *argv):
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.base_env), contextlib.redirect_stdout(out):
            code = dc.main(list(argv))
        return code, json.loads(out.getvalue())

    def _gate_job(self, job="gate", **kwargs):
        path = dc.manifest_path_for(self.delegations, job)
        job_dir = dc.job_dir_for(self.delegations, job).resolve()
        job_dir.mkdir(parents=True, exist_ok=True)
        m = dict(schemaVersion=1, jobId=job, jobDir=str(job_dir), round=1,
                 runId="r1", state="done", childThreadId="thread", mode="workspace",
                 backend="app-server", codexHome=os.path.realpath(self.codex_home),
                 workDir=os.path.realpath(self.repo), repoRoot=os.path.realpath(self.repo),
                 repoCommonDir=dc.detect_git_common_dir(str(self.repo)))
        m.update(kwargs)
        dc.atomic_write_json(path, m)
        return m

    def _gate_spawn(self, root, job, number, cmd):
        dc.update_manifest_locked(root, job, lambda d: dict(d, state="running", activeTurnId="t", childThreadId="thread"))
        return os.getpid()

    def test_r2_resume_ignores_exiting_supervisor_but_not_child(self):
        with subprocess.Popen(["sleep", "10"], start_new_session=True) as proc:
            try:
                start = dc._get_pid_start_time(proc.pid)
                m = self._gate_job(supervisorPid=proc.pid, supervisorPgid=proc.pid,
                                   supervisorPidStartTime=start)
                dc.acquire_repo_lock(self.delegations, m["repoRoot"], "gate", round_num=1, run_id="r1")
                dc.update_repo_lock_pids(self.delegations, m["repoRoot"], "gate",
                                         supervisor_pid=proc.pid, supervisor_pid_start_time=start)
                self.assertTrue(dc._is_manifest_process_alive(m))
                for extra in (dict(childPid=proc.pid, childPidStartTime=start),
                              dict(stopPending=True, stopPendingRunId="r1")):
                    evidence = dc._terminal_stop_evidence(dict(m, **extra), resuming=True)
                    self.assertFalse(dc.workspace.can_release_checkout_writer(evidence))
                with mock.patch.object(dc, "spawn_detached_supervisor", self._gate_spawn):
                    code, out = self._gate_cli("resume", "gate", "--message", "next")
                self.assertEqual(code, 0, out)
                self.assertEqual(out["round"], 2)
            finally:
                proc.kill()

    def test_r2_preexisting_or_unverifiable_group_is_never_signalled(self):
        group = 99999998
        start = "utc-v1:Thu Jan  2 00:00:00 2020"
        member = "99999997 99999998 S Wed Jan  1 00:00:00 2020"
        ps = subprocess.CompletedProcess([], 0, member)
        with mock.patch.object(os, "killpg") as signal_group, \
                mock.patch.object(subprocess, "run", return_value=ps):
            self.assertFalse(dc.workspace.process_group_live(dict(childPgid=group, childPidStartTime=start)))
            ps.returncode = 1
            self.assertFalse(dc.terminate_pid_gracefully(group, expected_start_time=start))
            self.assertTrue(all(call.args[1] == 0 for call in signal_group.call_args_list))

    def test_r2_eperm_group_rejects_reuse_without_authorizing_signals(self):
        group = 99999998
        start = "utc-v1:Thu Jan  2 00:00:00 2020"
        manifest = dict(supervisorPid=group, supervisorPidStartTime=start)
        cases = (
            ("99999998 99999998 Ss Fri Jan  3 00:00:00 2020", "dead"),
            ("99999997 99999998 S Wed Jan  1 00:00:00 2020", "dead"),
            ("99999998 99999998 Ss Thu Jan  2 00:00:00 2020", "unknown"),
            ("99999997 99999998 S Fri Jan  3 00:00:00 2020", "unknown"),
            ("", "unknown"),
        )
        for row, verdict in cases:
            ps = subprocess.CompletedProcess([], 0, row)
            with self.subTest(row=row), \
                    mock.patch.object(os, "killpg", side_effect=PermissionError(errno.EPERM, "denied")) as probe, \
                    mock.patch.object(os, "kill", side_effect=ProcessLookupError()) as kill, \
                    mock.patch.object(subprocess, "run", return_value=ps) as inspect:
                self.assertEqual(dc.workspace.group_identity(group, start), verdict)
                self.assertEqual(dc.workspace.process_group_live(manifest), verdict != "dead")
                if verdict == "unknown":
                    self.assertFalse(dc.terminate_pid_gracefully(group, expected_start_time=start))
                inspect.assert_called()
                self.assertTrue(all(call.args == (group, 0) for call in probe.call_args_list))
                self.assertTrue(all(call.args[1] == 0 for call in kill.call_args_list))

    def test_r2_recycled_group_neither_blocks_nor_receives_signals(self):
        with subprocess.Popen(["sleep", "10"], start_new_session=True) as proc:
            try:
                old = "utc-v1:Wed Jan  1 00:00:00 2020"
                m = self._gate_job(childPid=proc.pid, childPgid=proc.pid, childPidStartTime=old,
                                   supervisorPid=proc.pid, supervisorPidStartTime=old)
                self.assertFalse(dc.workspace.process_group_live(m))
                self.assertFalse(dc._is_manifest_process_alive(m))
                self.assertFalse(dc._is_lock_holder_alive(self.delegations, m))
                self.assertTrue(dc.terminate_pid_gracefully(proc.pid, expected_start_time=old))
                self.assertIsNone(proc.poll())
                lock = dc.workspace.checkout_lock_paths(self.delegations, self.repo)[0]
                lock.parent.mkdir(exist_ok=True)
                lock.write_text("{}")
                self.assertTrue(dc.workspace.repair_corrupt_checkout_lock(self.delegations, self.repo)["ok"])
                self.assertEqual(self._gate_cli("cleanup", "--job", "gate")[1]["removedJobs"], ["gate"])
            finally:
                proc.kill()

    def test_p0_leaderless_group_blocks_release_without_authorizing_signals(self):
        group = 99999998
        start = "utc-v1:Thu Jan  2 00:00:00 2020"
        ps = subprocess.CompletedProcess([], 0, "99999997 99999998 S Fri Jan  3 00:00:00 2020")
        proc = mock.Mock(pid=group)
        proc.poll.return_value = 0
        with mock.patch.object(os, "killpg") as probe, \
                mock.patch.object(os, "kill", side_effect=ProcessLookupError()), \
                mock.patch.object(subprocess, "run", return_value=ps):
            self.assertEqual(dc.workspace.group_identity(group, start), "unknown")
            self.assertTrue(dc.workspace.process_group_live(dict(childPgid=group, childPidStartTime=start)))
            dc.workspace.signal_owned_child(proc, signal.SIGKILL, start)
            self.assertFalse(dc.terminate_pid_gracefully(group, expected_start_time=start))
            self.assertTrue(all(call.args == (group, 0) for call in probe.call_args_list))

    def test_r2_cancel_and_takeover_require_verified_group_leader(self):
        for action, orphan in (("cancel", False), ("takeover", True)):
            job = "group-" + action
            code = ("import subprocess,sys,time\n"
                    "subprocess.Popen(['sleep', '20'], stdout=subprocess.DEVNULL)\n"
                    "print('ready',flush=True)\n"
                    "sys.stdin.readline()\n")
            with subprocess.Popen([sys.executable, "-c", code], start_new_session=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
                try:
                    self.assertEqual(proc.stdout.readline(), b"ready\n")
                    start = dc._get_pid_start_time(proc.pid)
                    m = self._gate_job(job, state="running", backend="exec",
                                       childPid=proc.pid, childPgid=proc.pid, childPidStartTime=start)
                    dc.acquire_repo_lock(self.delegations, m["repoRoot"], job, round_num=1, run_id="r1")
                    if orphan:
                        proc.stdin.close()
                        proc.wait(timeout=3)
                    self.assertTrue(dc.workspace.process_group_live(m))
                    reaper = threading.Thread(target=proc.wait, daemon=True)
                    reaper.start()
                    rc, out = self._gate_cli(action, job)
                    reaper.join(timeout=3)
                    self.assertEqual(dc.workspace.process_group_live(m), orphan)
                    state = dc.workspace.inspect_checkout_state(self.delegations, self.repo)
                    if orphan:
                        self.assertNotEqual(rc, 0, out)
                        self.assertTrue(state and state.writer)
                    else:
                        self.assertEqual(rc, 0, out)
                        self.assertFalse(state and state.writer)
                finally:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)

    def test_r2_stdio_close_kills_verified_group_after_stdin_eof(self):
        ready = self.root / "ready"
        script = _write_executable(self.root / "child", (
            "#!/usr/bin/env python3\n"
            "import pathlib, signal, subprocess, sys\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "child = subprocess.Popen(['sleep', '15'])\n"
            f"pathlib.Path({str(ready)!r}).touch()\n"
            "sys.stdin.readline()\n"
            "child.wait()\n"))
        client = dc.app_server_backend.AppServerClient(codex_bin=str(script))
        pid = client.pid
        try:
            deadline = time.monotonic() + 3
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(ready.exists())
            self.assertEqual(client.close(grace_timeout=0.15, terminate_timeout=0.1), -signal.SIGKILL)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and dc.workspace.process_group_live({"childPid": pid}):
                time.sleep(0.02)
            self.assertFalse(dc.workspace.process_group_live({"childPid": pid}))
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGKILL)

    def test_r2_spawn_intent_fences_reconcile_and_clear_quarantine(self):
        original = subprocess.Popen
        for transport in ("exec", "app-server"):
            with self.subTest(transport=transport):
                repo = self.root / ("spawn-" + transport)
                repo.mkdir()
                snapshots = []
                def crash(argv, **kwargs):
                    if kwargs.get("start_new_session"):
                        snapshots.append(next(dc.read_json_file(p) for p in self.delegations.glob("*.json")
                                              if dc.read_json_file(p)["workDir"] == str(repo.resolve())))
                        raise KeyboardInterrupt()
                    return original(argv, **kwargs)
                with mock.patch.object(dc, "spawn_detached_supervisor", self._run_gate_supervisor), \
                        mock.patch.object(subprocess, "Popen", crash), self.assertRaises(KeyboardInterrupt):
                    self._gate_cli("start", "--backend", transport, "--repo", str(repo), "--prompt", "go")
                m, = snapshots
                self.assertTrue(m["childSpawnPending"])
                self.assertIsNone(m.get("childPid"))
                job = m["jobId"]
                dc.atomic_write_json(self.delegations / (job + ".json"),
                                     dict(m, supervisorPid=99999999, launcherPid=99999999))
                dc.reconcile_manifest_liveness(self.delegations, job, 0)
                self.assertTrue(dc.workspace.inspect_checkout_state(self.delegations, repo).writer)
                with self.assertRaises(dc.RepoLockError):
                    dc.acquire_repo_lock(self.delegations, str(repo), "other")
                self.assertEqual(self._gate_cli("abandon", job)[0], 0)
                self.assertNotEqual(self._gate_cli("cleanup", "--clear-quarantine", job)[0], 0)
                self.assertFalse(dc.read_manifest_locked(self.delegations, job)["physicalStopProven"])

    def test_r2_cleanup_retires_readers_before_unlink_and_owner_deletion(self):
        owner = "cdx-z-owner"
        wt = dc.app_server_backend.create_managed_worktree(self.repo, self.delegations, owner)
        self._gate_job(owner, managedWorktree=True, isWorktree=True,
                       checkoutRealpath=str(wt), workDir=str(wt))
        check = dc._holder_checker(self.delegations)
        for job, pid in (("cdx-a-ro", "supervisorPid"), ("cdx-b-ro", "launcherPid")):
            reader = dc.ReaderHolder(job, "r1", 99999999, "utc-v1:dead")
            self.assertEqual(check(reader), "dead")
            self._gate_job(job, mode="readonly", state="failed", workDir=str(wt), repoRoot=str(wt),
                           **{pid: 99999999, pid + "StartTime": reader.pid_start_time})
            self.assertEqual(check(reader), "dead")
            dc.workspace.register_checkout_reader(self.delegations, wt, reader)
        original = dc.workspace.delete_job_manifest_then_dir
        def unlink(path, directory):
            state = dc.workspace.inspect_checkout_state(self.delegations, wt)
            self.assertFalse(state and path.stem in state.readers)
            return original(path, directory)
        with mock.patch.object(dc.workspace, "delete_job_manifest_then_dir", unlink):
            self.assertEqual(self._gate_cli("cleanup", "--job", "cdx-b-ro")[1]["removedJobs"], ["cdx-b-ro"])
            code, out = self._gate_cli("cleanup", "--max-age-hours", "0")
        self.assertEqual(code, 0, out)
        self.assertCountEqual(out["removedJobs"], ["cdx-a-ro", owner])
        self.assertFalse(wt.exists())
        self.assertIsNone(dc.workspace.inspect_checkout_state(self.delegations, wt))

    def test_p0_reader_requires_local_proof_without_launcher_start_or_manifest(self):
        check = dc._holder_checker(self.delegations)
        reader = dc.ReaderHolder("gate", "r1", 99999999, "utc-v1:dead")
        incomplete = dc.ReaderHolder("gate", "r1", 99999999)
        self.assertEqual(check(reader), "dead")
        self.assertEqual(check(incomplete), "unknown")
        for field, value in (("extra", {"remoteEndpoint": "unix:///tmp/remote"}),
                             ("appServerUrl", "unix:///tmp/remote")):
            remote = dc.ReaderHolder("gate", "r1", 99999999, "utc-v1:dead")
            object.__setattr__(remote, field, value)
            self.assertEqual(check(remote), "unknown")
        for launcher in (99999999, None, os.getpid()):
            self._gate_job(mode="readonly", state="failed", launcherPid=launcher)
            self.assertEqual(check(reader) == "dead", launcher != os.getpid())
            self.assertEqual(check(incomplete), "unknown")

    def test_r2_reader_fallback_does_not_release_active_or_mismatched_runs(self):
        check = dc._holder_checker(self.delegations)
        reader = dc.ReaderHolder("gate", "r1", 99999999, "utc-v1:dead")
        for fields in (dict(state="starting"), dict(runId=None), dict(runId="r2"),
                       dict(launcherPid=os.getpid(), launcherPidStartTime=dc._get_pid_start_time(os.getpid()))):
            m = dict(state="failed", launcherPid=99999999, launcherPidStartTime="utc-v1:dead")
            self._gate_job(mode="readonly", **dict(m, **fields))
            self.assertNotEqual(check(reader), "dead")

    def test_p0_clear_stale_missing_holder_requires_dead_exec_identity(self):
        for pid, identity in ((None, "gone_or_reused"), (0, "gone_or_reused"), (True, "gone_or_reused"),
                              (123, "same"), (123, "unknown"), (123, "gone_or_reused")):
            takeover = dict(kind="exec", epoch="epoch", pid=pid, pidStartTime="utc-v1:start")
            self._gate_job(state="human_takeover", takeover=takeover)
            with self.subTest(pid=pid, identity=identity), \
                    mock.patch.object(dc, "_inspect_process_identity", return_value=identity) as inspect:
                code, out = self._gate_cli("handback", "gate", "--clear-stale")
                if pid == 123:
                    inspect.assert_called_once_with(pid, takeover["pidStartTime"])
                if pid == 123 and identity == "gone_or_reused":
                    self.assertEqual((code, out["state"], out["takeover"]), (0, "cancelled", None))
                else:
                    self.assertNotEqual(code, 0)
                    self.assertEqual(dc.read_manifest_locked(self.delegations, "gate")["takeover"], takeover)

    def test_r2_handback_recovers_between_holder_and_manifest_writes(self):
        self._gate_job()
        self.assertEqual(self._gate_cli("takeover", "gate")[0], 0)
        epoch = dc.read_manifest_locked(self.delegations, "gate")["takeover"]["epoch"]
        with mock.patch.object(dc, "atomic_write_json", side_effect=OSError("failed manifest")):
            self.assertNotEqual(self._gate_cli("handback", "gate")[0], 0)
        self.assertIsNone(dc.workspace.inspect_checkout_state(self.delegations, self.repo))
        for flags in (("--epoch", "wrong"), ("--clear-stale",)):
            self.assertNotEqual(self._gate_cli("handback", "gate", *flags)[0], 0)
        with self.assertRaises(dc.RepoLockError):
            dc.acquire_repo_lock(self.delegations, str(self.repo), "other")
        code, out = self._gate_cli("handback", "gate", "--epoch", epoch)
        self.assertEqual((code, out["state"], out["takeover"]), (0, "cancelled", None))
        dc.acquire_repo_lock(self.delegations, str(self.repo), "other")

    def test_p0_repair_recognizes_historical_worktrees_and_missing_subdirs(self):
        wt = dc.app_server_backend.create_managed_worktree(self.repo, self.delegations, "gate")
        missing = self.delegations / "worktrees" / "retired"
        other = self.root / "unrelated"
        other.mkdir()
        def blocker(**fields):
            m = self._gate_job(**fields)
            return dc.workspace._manifest_blocker(m, m["repoRoot"], None, self.delegations)

        self.assertIsNone(blocker(workDir=str(wt), managedWorktree=True))
        self.assertIsNone(blocker(workDir=str(wt), backend="exec", isWorktree=True))
        self.assertIsNone(blocker(workDir=str(wt / "gone"), checkoutRealpath=str(wt), isWorktree=True))
        self.assertIsNone(blocker(workDir=str(self.repo / "gone")))
        self.assertIsNone(blocker(workDir=str(missing), managedWorktree=True, worktreeCleanedAt=dc.now_iso()))
        self.assertIsNone(blocker(schemaVersion=2, workDir=str(missing), checkoutRealpath=str(missing),
                                  managedWorktree=True, worktreeCleanedAt=dc.now_iso()))
        self.assertIsNone(blocker(job="retired", workDir=str(missing), isWorktree=True))
        for path, worktree in ((other, False), (other, True), (missing, True)):
            self.assertEqual(blocker(job="retired", state="running", workDir=str(path),
                                     checkoutRealpath=str(path), isWorktree=worktree), "invalid_manifest")

    def test_r2_takeover_and_repair_resolve_all_checkout_references(self):
        subdir = self.repo / "sub"
        subdir.mkdir()
        for path in (subdir, self.root / "gone"):
            self._gate_job(state="human_takeover", backend="exec", isWorktree=True, workDir=str(path))
            with self.assertRaises(dc.RepoLockError):
                dc.acquire_repo_lock(self.delegations, str(self.repo), "other")
        lock = dc.workspace.checkout_lock_paths(self.delegations, self.repo)[0]
        lock.write_text("{}")
        self._gate_job(state="running", workDir=str(subdir), checkoutRealpath=str(self.root / "other"))
        self.assertFalse(dc.workspace.repair_corrupt_checkout_lock(self.delegations, self.repo)["ok"])
        wt = dc.app_server_backend.create_managed_worktree(self.repo, self.delegations, "gate")
        self._gate_job(state="running", workDir=str(wt), checkoutRealpath=str(wt), managedWorktree=True)
        self.assertTrue(dc.workspace.repair_corrupt_checkout_lock(self.delegations, self.repo)["ok"])

    def test_r2_managed_round_derives_checkout_and_rejects_lost_writer(self):
        update = dc.update_repo_lock_pids
        def lose(*args, **kwargs):
            if kwargs.get("active_turn_id"):
                self.assertEqual(Path(args[1]).name, args[2])
                return False
            return update(*args, **kwargs)
        def run(root, job, number, launch):
            path = dc.job_dir_for(root, job) / "round-1-cmd.json"
            spec = dc.read_json_file(path)
            self.assertEqual(spec.pop("checkoutRealpath"), str((root / "worktrees" / job).resolve()))
            dc.atomic_write_json(path, spec)
            return self._run_gate_supervisor(root, job, number, launch)
        with mock.patch.object(dc, "spawn_detached_supervisor", run), \
                mock.patch.object(dc, "update_repo_lock_pids", lose):
            code, out = self._gate_cli("start", "--repo", str(self.repo), "--worktree",
                                       "--mode", "workspace", "--prompt", "go")
        self.assertEqual(code, 1, out)
        self.assertIn("turn/interrupt", [r["method"] for r in self._read_rpcs()])
        self.assertIn("registration", out["errorSummary"])
        m = dc.read_manifest_locked(self.delegations, out["jobId"])
        with self.assertRaises(ValueError):
            dc._bind_round_checkout(dict(m, checkoutRealpath=str(self.repo)), m, 1)

    def test_r2_resume_refuses_undiscovered_or_primary_exec_worktree(self):
        with mock.patch.object(dc, "spawn_detached_supervisor") as spawn:
            for path in (None, str(self.repo.resolve())):
                self._gate_job(backend="exec", isWorktree=True, state="failed", checkoutRealpath=path)
                rc, out = self._gate_cli("resume", "gate", "--message", "go")
                self.assertEqual((rc, out["error"]), (1, "invalid_repo"))
            spawn.assert_not_called()

    def test_r2_pitfalls_follow_bound_branch_of_each_round(self):
        job = self._launch()
        first = self._finished(job)
        subprocess.run(["git", "-C", str(self.repo), "switch", "-q", "-c", "feature"], check=True)
        rc, out = self._run_cli("resume", job, "--message", "go")
        self.assertEqual(rc, 0, out)
        second = self._finished(job)
        self.assertEqual(second["branch"], "feature")
        subprocess.run(["git", "-C", str(self.repo), "switch", "-q", first["branch"]], check=True)
        for branch, rounds in [(first["branch"], {1}), ("feature", {2}), (None, set())]:
            data = dc.context.collect_opt_in_pitfalls(
                self.delegations, mode="same-lineage", target_repo_identity=first["repoCommonDir"],
                target_branch_or_worktree={"workDir": first["workDir"], "branch": branch},
                target_session_scope=first["rootConversationId"])
            self.assertEqual({item.round for item in data.items}, rounds)

    def test_r2_force_worktree_alone_never_prunes_repository(self):
        backend = dc.app_server_backend
        for prune in (False, True):
            backend.create_managed_worktree(self.repo, self.delegations, "orphan" + str(prune))
            with mock.patch.object(backend, "remove_orphan_worktree_dir",
                                   wraps=backend.remove_orphan_worktree_dir) as remove, \
                    mock.patch.object(backend, "prune_repo_worktrees") as sweep:
                self._gate_cli("cleanup", "--force-worktree", *(["--prune-git"] if prune else []))
            self.assertIs(remove.call_args.kwargs["prune_repo"], prune)
            self.assertEqual(sweep.called, prune)

    def test_r2_read_handoff_and_wait_bind_requested_job_and_round(self):
        m = self._gate_commit()
        self.assertEqual(m["committedRounds"]["1"]["jobId"], "gate")
        self._gate_job("alias", jobDir=m["jobDir"], committedRounds=m["committedRounds"])
        for args in (("read", "alias", "--json"), ("handoff", "alias", "--message", "go", "--dry-run"),
                     ("wait", "alias")):
            rc, out = self._gate_cli(*args)
            self.assertNotEqual(rc, 0, out)
            self.assertNotIn('"private"', json.dumps(out))
        directory = Path(m["jobDir"])
        record_path = dc.round_record_path(directory, 1)
        record = dc.read_json_file(record_path)
        self.assertEqual(record["jobId"], "gate")
        modified = dict(record, jobId="alias")
        dc.atomic_write_json(record_path, modified)
        spoofed = {"1": dict(m["committedRounds"]["1"], jobId="alias")}
        dc.atomic_write_json(self.delegations / "gate.json", dict(m, committedRounds=spoofed))
        self.assertIsNone(self._gate_cli("read", "gate", "--view", "result", "--json")[1]["results"][0]["result"])
        dc.atomic_write_json(record_path, record)
        for extra, integrity in ((dict(jobId="alias"), "error"), (dict(committedRounds=spoofed), "error"),
                                 (dict(committedResultRunId="r1-other"), "run_mismatch")):
            dc.atomic_write_json(self.delegations / "gate.json", dict(m, **extra))
            rc, out = self._gate_cli("wait", "gate")
            self.assertEqual((rc, out["result"], out["resultIntegrity"]), (1, None, integrity))
            self.assertTrue(out["resultIntegrityError"])

    def test_r2_log_open_failure_aborts_receipt_before_popen(self):
        store = dc.ReceiptStore(self.delegations)
        original = Path.open
        def fail(path, *args, **kwargs):
            if path.name == "supervisor.log":
                raise PermissionError("denied")
            return original(path, *args, **kwargs)
        self._gate_job(mode="readonly")
        for name, args in (("start", ["--repo", str(self.repo), "--prompt", "go", "--mode", "readonly"]),
                           ("resume", ["gate", "--message", "go"])):
            argv = [name, *args, "--request-id", name]
            with mock.patch.object(Path, "open", fail), mock.patch.object(dc, "spawn_detached_supervisor") as spawn:
                self.assertNotEqual(self._gate_cli(*argv)[0], 0)
                spawn.assert_not_called()
            self.assertFalse(store.receipt_path(name).exists())
            with mock.patch.object(dc, "spawn_detached_supervisor", self._gate_spawn):
                rc, out = self._gate_cli(*argv)
                self.assertEqual(rc, 0, out)

    def test_r2_legacy_inline_handoff_requires_completed_turn(self):
        for delivery in ("inline_exec", "inline_fallback"):
            m = self._gate_job(handoffFromJobId="source", handoffDelivery=delivery,
                               state="failed", injectUncertain=False, committedRounds={})
            self.assertEqual(self._gate_cli("resume", "gate", "--message", "go")[1]["error"], "inject_uncertain")
            self.assertTrue(dc._history_unconfirmed(dict(m, lastTurnId="unconfirmed")))
            for evidence in (dict(handoffDeliveryState="delivered"), dict(committedResultRunId="r1"),
                             dict(timings=dict(turnCompletedAt=dc.now_iso()))):
                self.assertFalse(dc._history_unconfirmed(dict(m, **evidence)))

    def test_gate_a1_unidentified_reader_cannot_be_deleted(self):
        m = self._gate_job(mode="readonly", state="running", runId=None, childPid=os.getpid())
        dc.workspace.register_checkout_reader(self.delegations, m["repoRoot"],
                                              dc.ReaderHolder("gate", "r1", pid=99999999))
        with self.assertRaises(dc.workspace.DeleteReservationError):
            dc.workspace.reserve_checkout_deletion(
                self.delegations, m["repoRoot"], job_id="x", liveness_checker=dc._holder_checker(self.delegations))

    def test_gate_a2_new_managed_target_uses_primary_after_source_removal(self):
        backend = dc.app_server_backend
        source = backend.create_managed_worktree(self.repo, self.delegations, "gate")
        self._gate_job(workDir=str(source), managedWorktree=True, isWorktree=True)
        children = []
        with mock.patch.object(dc, "spawn_detached_supervisor", self._gate_spawn):
            for cmd in ("handoff", "fork"):
                args = (cmd, "gate", "--message", "go")
                self.assertEqual(self._gate_cli(*args)[1]["error"], "foreign_managed_worktree")
                code, child = self._gate_cli(*args, "--worktree")
                self.assertEqual(code, 0, child)
                self.assertEqual(child["repoRoot"], os.path.realpath(self.repo))
                children.append(child)
        self.assertTrue(backend.remove_managed_worktree(self.repo, self.delegations, "gate", source)[0])
        for child in children:
            self.assertTrue(backend.validate_managed_worktree_path(
                source, self.delegations, child["jobId"], child["workDir"],
                repo_common_dir=dc.read_manifest_locked(self.delegations, child["jobId"])["repoCommonDir"])[0])

    def test_gate_a3_exec_registers_git_root_including_primary(self):
        for linked in (True, False):
            with self.subTest(linked=linked):
                checkout = self.root / "linked" if linked else self.repo
                if linked:
                    subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "--detach",
                                    "-q", str(checkout)], check=True)
                cwd = checkout / "sub"
                cwd.mkdir()
                m = self._gate_job(state="running", backend="exec", isWorktree=True, checkoutRealpath=None)
                result = dc._set_session_workdir(self.delegations, "gate", m, str(cwd))
                self.assertEqual(result["checkoutRealpath"], os.path.realpath(checkout))
                with self.assertRaises(dc.RepoLockError):
                    dc.acquire_repo_lock(self.delegations, str(checkout), "other")

    def test_gate_a4_mode_must_be_valid_before_resume(self):
        for mode in (None, "unknown"):
            m = self._gate_job(mode=mode)
            if mode is None:
                del m["mode"]
                dc.atomic_write_json(self.delegations / "gate.json", m)
            with mock.patch.object(dc, "spawn_detached_supervisor", self._gate_spawn):
                code, data = self._gate_cli("resume", "gate", "--message", "go")
            self.assertNotEqual(code, 0)
            self.assertEqual(data["error"], "invalid_mode")

    def test_gate_a5_resume_omits_null_proof(self):
        self._gate_job(physicalStopProven=True)
        with mock.patch.object(dc, "spawn_detached_supervisor", self._gate_spawn):
            code, data = self._gate_cli("resume", "gate", "--message", "go")
        self.assertEqual(code, 0, data)
        self.assertNotIn("physicalStopProven", data)

    def test_gate_a6_legacy_takeover_requires_handback(self):
        self._gate_job(state="human_takeover")
        with mock.patch.object(dc, "spawn_detached_supervisor", self._gate_spawn):
            self.assertEqual(self._gate_cli("resume", "gate", "--force", "--message", "go")[0], 2)
        with self.assertRaises(dc.RepoLockError):
            dc.acquire_repo_lock(self.delegations, str(self.repo), "other")
        self.assertNotEqual(self._gate_cli("abandon", "gate")[0], 0)
        code, out = self._gate_cli("handback", "gate")
        self.assertEqual((code, out["state"]), (0, "cancelled"))
        dc.acquire_repo_lock(self.delegations, str(self.repo), "other")

    def test_gate_a7_exec_validation_and_failure_rollback(self):
        for job, thread in (("missing", None), ("failed", "thread")):
            with self.subTest(job=job):
                before = self._gate_job(job, childThreadId=thread)
                with mock.patch.object(os, "execvpe", side_effect=OSError("launch failed")), \
                        mock.patch.object(os, "chdir"):
                    self.assertNotEqual(self._gate_cli("takeover", job, "--exec")[0], 0)
                self.assertEqual(dc.read_manifest_locked(self.delegations, job), before)
                self.assertIsNone(dc.workspace.inspect_checkout_state(self.delegations, self.repo))

    def test_gate_a8_abandon_rechecks_process_and_fences_quarantine(self):
        self._gate_job(state="running", childPid=os.getpid())
        code, m = self._gate_cli("abandon", "gate")
        self.assertEqual(code, 0, m)
        self.assertTrue(m.get("stopPending"))
        self.assertEqual(m["stopPendingRunId"], "r1")
        code, out = self._gate_cli("cancel", "gate")
        self.assertNotEqual(code, 0)
        self.assertFalse(out["childStopped"] or out["supervisorStopped"])
        self.assertNotEqual(self._gate_cli("cleanup", "--clear-quarantine", "gate")[0], 0)
        with self.assertRaises(dc.RepoLockError):
            dc.acquire_repo_lock(self.delegations, str(self.repo), "other")

    def test_gate_a8_orphan_group_and_remote_block_clear(self):
        self._gate_job(childPid=99999999, pgid=99999998)
        self._gate_cli("abandon", "gate")
        with mock.patch.object(os, "killpg", return_value=None):
            self.assertFalse(self._gate_cli("cancel", "gate")[1]["childStopped"])
            self.assertNotEqual(self._gate_cli("cleanup", "--clear-quarantine", "gate")[0], 0)
        dc.update_manifest_locked(self.delegations, "gate", lambda d: dict(
            d, appServerUrl="unix:///daemon", remoteTurnConfirmedTerminal=False))
        with mock.patch.object(dc.app_server_backend, "probe_unix_turn_status",
                               return_value={"ok": True, "terminal": False}):
            self.assertNotEqual(self._gate_cli("cleanup", "--clear-quarantine", "gate")[0], 0)

    def test_gate_a9_orphan_cleanup_does_not_prune_repository(self):
        backend = dc.app_server_backend
        for opt in (False, True):
            path = backend.create_managed_worktree(self.repo, self.delegations, "orphan" + str(opt))
            with mock.patch.object(backend, "prune_repo_worktrees") as prune:
                self._gate_cli("cleanup", "--worktree-only", "--force-worktree",
                               *(["--prune-git"] if opt else []))
                self.assertFalse(path.exists())
                self.assertEqual(prune.called, opt)

    def _gate_commit(self):
        m = self._gate_job(state="running", resultSchemaVersion=2)
        result = Path(m["jobDir"]) / "round-1-result.json"

        def finish(disk):
            dc._publish_result(disk, result, dict(
                status="done", summary="private", files_changed=[], verification=[],
                question_for_parent=None, options=[], blocker_reason=None,
                discovered_invariants=["private"], tried_and_rejected=[]))
            return dict(disk, committedResultRunId="r1", resultPath=str(result), state="done")
        return dc.update_manifest_locked(self.delegations, "gate", finish)

    def test_large_diff_stat_is_capped_only_in_manifest(self):
        full = " src/文件.py | 12 ++++++------\n" * 3000
        self.assertGreater(len(full.encode("utf-8")), 64 * 1024)
        with mock.patch.object(dc, "collect_git_diff_summary", return_value=(full, "")):
            self._gate_commit()
            code, waited = self._gate_cli("wait", "gate")
        self.assertEqual(code, 0)
        self.assertEqual(waited["gitDiffStat"], full)
        manifest = dc.read_manifest_locked(self.delegations, "gate")
        capped = manifest["roundDiffStat"]
        self.assertLessEqual(len(capped.encode("utf-8")), 16 * 1024)
        self.assertTrue(capped.endswith("\n... [truncated]"))
        self.assertEqual(dc._cap_manifest_diff_stat(capped), capped)
        directory = Path(manifest["jobDir"])
        record = dc.RoundCommitRecord.from_dict(dc.read_json_file(directory / "round-1-record.json"))
        self.assertEqual(record.diff_stat_from_base, full)
        self.assertEqual(manifest["committedRounds"]["1"], dc.round_binding(record))
        self.assertEqual(dc.verify_current_result(directory, manifest).integrity, "ok")

    def test_gate_b1_manifest_write_failure_hides_prepared_result(self):
        write = dc.atomic_write_json
        def fail(path, data):
            if path.name == "gate.json" and data.get("state") == "done":
                raise OSError("manifest write failed")
            write(path, data)
        with mock.patch.object(dc, "atomic_write_json", side_effect=fail), self.assertRaises(OSError):
            self._gate_commit()
        dc.update_manifest_locked(self.delegations, "gate", lambda d: dict(d, state="failed"))
        self.assertFalse(dc.context.build_handoff_bundle(self.delegations, "gate", "new").verified_rounds)
        self.assertIsNone(self._gate_cli("read", "gate", "--view", "result", "--json")[1]["results"][0]["result"])

    def test_gate_b2_wait_must_require_digest_and_version(self):
        m = self._gate_commit()
        for key in ("committedResultSha256", "resultSchemaVersion", "committedRounds"):
            for remove in (True, False):
                with self.subTest(key=key, remove=remove):
                    corrupt = dict(m)
                    corrupt[key] = None
                    if remove:
                        del corrupt[key]
                    dc.atomic_write_json(self.delegations / "gate.json", corrupt)
                    code, data = self._gate_cli("wait", "gate")
                    self.assertEqual((code, data["result"], data["resultIntegrity"]), (1, None, "error"))

    def test_gate_b3_receipt_linked_before_start_and_resume(self):
        self._gate_job(mode="readonly")
        store = dc.ReceiptStore(self.delegations)
        for name, argv in (("start", ["start", "--repo", str(self.repo), "--mode", "readonly", "--prompt", "go"]),
                           ("resume", ["resume", "gate", "--message", "go"])):
            with self.subTest(name=name):
                seen = []
                def spawn(root, job, number, cmd):
                    receipt = dc.read_json_file(store.receipt_path(name))
                    seen.append((receipt["phase"], receipt["jobId"], receipt["round"], receipt["runId"]))
                    return self._gate_spawn(root, job, number, cmd)
                with mock.patch.object(dc, "spawn_detached_supervisor", spawn):
                    code, out = self._gate_cli(*argv, "--request-id", name)
                self.assertEqual(code, 0, out)
                self.assertEqual(seen, [("dispatched_uncertain", out["jobId"], out["round"], out["runId"])])

    def test_gate_b3_uncertain_launch_keeps_receipt_and_occupancy(self):
        argv = ("start", "--repo", str(self.repo), "--prompt", "go", "--request-id", "uncertain")
        with mock.patch.object(dc, "spawn_detached_supervisor", side_effect=RuntimeError("lost response")) as spawn:
            code, _ = self._gate_cli(*argv)
            self.assertNotEqual(code, 0)
            code, retry = self._gate_cli(*argv)
            self.assertEqual(retry.get("phase"), "dispatched_uncertain")
            lock = dc.workspace.inspect_checkout_state(self.delegations, self.repo)
            self.assertEqual(lock.writer.job_id, retry["jobId"])
            spawn.assert_called_once()

    def test_gate_b4_no_global_prune_during_targeted_cleanup(self):
        self._gate_job()
        with mock.patch.object(dc.ReceiptStore, "prune_expired_receipts",
                               return_value={"removed": []}) as prune:
            for args in (("--worktree-only",), ("--job", "gate")):
                self._gate_cli("cleanup", "--max-age-hours", "0", *args)
            prune.assert_not_called()

    def test_gate_b4_completed_during_cleanup_survives(self):
        store = dc.ReceiptStore(self.delegations)
        original = store.prune_expired_receipts
        def concurrent(*args, **kwargs):
            store.begin_or_replay("late", "start", "hash")
            store.mark_dispatched("late", job_id="new")
            receipt = store.complete_receipt("late", exit_code=0, response={"jobId": "new"})
            dc.atomic_write_json(store.receipt_path("late"), dict(receipt, creatorPid=99999999))
            return original(*args, **kwargs)
        with mock.patch.object(dc.ReceiptStore, "prune_expired_receipts", side_effect=concurrent):
            self._gate_cli("cleanup", "--max-age-hours", "0")
        self.assertTrue(store.receipt_path("late").is_file())

    def test_gate_b5_frozen_files_survive_replacement_after_hash(self):
        spec, image = self.root / "spec", self.root / "test.png"
        original = dc.compute_request_payload_hash
        def replace(*args):
            hashed = original(*args)
            spec.write_text("replacement")
            image.write_bytes(b"replacement")
            return hashed
        self._gate_job(mode="readonly")
        for cmd, argv in (("start", ["start", "--mode", "readonly", "--repo", str(self.repo), "--spec"]),
                          ("resume", ["resume", "gate", "--message-file"])):
            with self.subTest(cmd=cmd), mock.patch.object(dc, "compute_request_payload_hash", replace), \
                    mock.patch.object(dc, "spawn_detached_supervisor", self._gate_spawn):
                spec.write_text("frozen user text")
                image.write_bytes(b"original")
                code, out = self._gate_cli(*argv, str(spec), "--image", str(image), "--request-id", cmd)
                self.assertEqual(code, 0, out)
                command = dc.read_json_file(Path(out["jobDir"]) / f"round-{out['round']}-cmd.json")
                self.assertIn("frozen user text", Path(command["promptFile"]).read_text())
                self.assertEqual(Path(command["images"][0]).read_bytes(), b"original")
                self.assertEqual(Path(command["images"][0]).parent, Path(out["jobDir"]))

    def _run_gate_supervisor(self, root, job, number, launch):
        argv, _ = launch
        with mock.patch.object(signal, "signal"):
            dc.run_supervisor(root, job, number, Path(argv[argv.index("--cmd-json") + 1]))
        return os.getpid()

    def test_gate_c1_checkout_registration_failure_interrupts_turn(self):
        original = dc.update_repo_lock_pids
        def register(*args, **kwargs):
            return False if kwargs.get("active_turn_id") else original(*args, **kwargs)

        with mock.patch.object(dc, "spawn_detached_supervisor", self._run_gate_supervisor), \
                mock.patch.object(dc, "update_repo_lock_pids", register):
            code, data = self._gate_cli("start", "--repo", str(self.repo), "--prompt", "run")
        self.assertEqual(code, 1, data)
        self.assertIn("turn/interrupt", [row["method"] for row in self._read_rpcs()])
        self.assertIn("registration", data["errorSummary"])

    def test_gate_c4_explicit_failure_and_rejected_inline_preserve_guard(self):
        self._gate_job()
        for failure in ("schema", "inline_rejected"):
            self.base_env["MOCK_INJECTION"] = failure
            with self.subTest(failure=failure), mock.patch.object(
                    dc, "spawn_detached_supervisor", self._run_gate_supervisor):
                code, data = self._gate_cli("handoff", "gate", "--message", "go")
                self.assertEqual(code, 1, data)
                m = dc.read_manifest_locked(self.delegations, data["jobId"])
                self.assertTrue(m["injectUncertain"])
                self.assertEqual(m["handoffDeliveryState"], "failed")
                self.assertEqual(self._gate_cli("resume", m["jobId"], "--message", "go")[1]["error"],
                                 "inject_uncertain")

    def test_gate_c2_delivery_wins_over_transport_error(self):
        m = dict(steerReceipts=[dict(rpcOutcome=rpc, observationOutcome=outcome)
                               for rpc in ("rpc_timeout", "disconnected")
                               for outcome in ("delivered", "unverifiable")])
        self.assertFalse(dc._undelivered_steers(m))

    def test_gate_c4_undelivered_handoff_blocks_forced_resume(self):
        with mock.patch.object(dc, "spawn_detached_supervisor", self._gate_spawn):
            for delivery in ("pending", "uncertain", "failed"):
                self._gate_job(handoffFromJobId="source", injectUncertain=False,
                               handoffDeliveryState=delivery, handoffDelivery="inline_fallback")
                self.assertNotEqual(self._gate_cli("resume", "gate", "--force", "--message", "go")[0], 0)

    def test_gate_c5_detached_target_suppresses_pitfalls(self):
        self._gate_commit()
        branch = dc.run_git(str(self.repo), ["symbolic-ref", "--short", "HEAD"])[1]
        dc.update_manifest_locked(self.delegations, "gate", lambda d: dict(
            d, branch=branch, rootConversationId="agy-root-appsrv"))
        subprocess.run(["git", "-C", str(self.repo), "switch", "--detach", "-q"], check=True)
        with mock.patch.object(dc, "spawn_detached_supervisor", self._gate_spawn):
            code, data = self._gate_cli("start", "--repo", str(self.repo), "--prompt", "go",
                                        "--include-pitfalls", "same-lineage")
        self.assertEqual(code, 0, data)
        self.assertNotIn("private", (Path(data["jobDir"]) / "round-1-prompt.md").read_text())

    def test_phase2_request_pending_corrupt_and_combined_payload(self):
        message = self.root / "message.txt"
        message.write_text("first", encoding="utf-8")
        args = ("resume", "missing-job", "--message", "inline", "--spec", str(message),
                "--request-id", "pending")
        store = dc.ReceiptStore(self.delegations)
        payload = dc._request_intent(dc.build_parser().parse_args(args))
        self.assertEqual(store.begin_or_replay("pending", "resume", payload).kind, "execute_new")
        self.assertEqual(self._run_cli("cleanup", "--max-age-hours", "0")[1]["receipts"]["preserved"],
                         ["pending"])
        for phase in ("pre_spawn", "dispatched_uncertain"):
            if phase == "dispatched_uncertain":
                store.mark_dispatched("pending", job_id="missing-job", run_id="run1")
            rc, pending = self._run_cli(*args)
            self.assertNotEqual(rc, 0)
            self.assertEqual((pending["error"], pending["phase"]), ("in_progress_or_unknown", phase))
        self.assertEqual(pending["jobId"], "missing-job")
        message.write_text("second", encoding="utf-8")
        self.assertEqual(self._run_cli(*args)[1]["error"], "payload_mismatch")
        store.receipt_path("pending").write_text("{}", encoding="utf-8")
        rc, data = self._run_cli(*args)
        self.assertNotEqual(rc, 0)
        self.assertEqual(data["error"], "corrupt_receipt")
        self.assertFalse((self.delegations / "locks").exists())

    def test_phase2_cleanup_partial_failure_and_targeted_prune(self):
        for opt_in in (False, True):
            job = self._launch("--worktree")
            m = self._finished(job)
            cmd = ["cleanup", "--job", job, "--worktree-only", "--force-worktree"]
            if opt_in:
                cmd.append("--prune-git")
            backend = dc.app_server_backend
            with mock.patch.dict(os.environ, self.base_env), mock.patch.object(dc, "_emit_json"),                     mock.patch.object(backend, "remove_managed_worktree",
                                      wraps=backend.remove_managed_worktree) as remove:
                self.assertEqual(dc.main(cmd), 0)
                self.assertEqual(remove.call_args.kwargs["prune_repo"], opt_in)
                self.assertFalse(Path(m["workDir"]).exists())
        manifest = dc.manifest_path_for(self.delegations, job)
        directory = Path(m["jobDir"])
        rc, preview = self._run_cli("cleanup", "--job", job, "--dry-run")
        self.assertEqual((rc, preview["removedJobs"]), (0, [job]))
        self.assertTrue(manifest.exists())

        def fail_removal(path):
            self.assertEqual(path, directory)
            self.assertFalse(manifest.exists())
            raise OSError("simulated removal failure")

        with mock.patch.dict(os.environ, self.base_env), mock.patch.object(dc, "_emit_json") as emit,                 mock.patch.object(dc.workspace.shutil, "rmtree", side_effect=fail_removal):
            self.assertEqual(dc.main(["cleanup", "--job", job]), 1)
        self.assertEqual(emit.call_args.args[0]["partialFailures"][0]["operation"], "rmtree")
        self.assertTrue(directory.exists())

    def test_phase2_read_active_without_liveness_or_locks(self):
        job = self._launch()
        m = self._finished(job)
        path = dc.manifest_path_for(self.delegations, job)
        dc.atomic_write_json(path, dict(m, state="running", supervisorPid=99999999))
        before = self._snapshot()
        with mock.patch.dict(os.environ, self.base_env), mock.patch.object(dc, "_emit_json") as emit,                 mock.patch.object(dc, "reconcile_manifest_liveness", side_effect=AssertionError),                 mock.patch.object(dc, "sync_session_workdir", side_effect=AssertionError),                 mock.patch.object(dc, "update_manifest_locked", side_effect=AssertionError),                 mock.patch.object(dc, "file_flock", side_effect=AssertionError),                 mock.patch.object(dc.workspace, "checkout_flock", side_effect=AssertionError):
            self.assertEqual(dc.main(["read", job, "--from-round", "1", "--view", "result",
                                      "--item", "r1:result:committed", "--json"]), 0)
            self.assertEqual(emit.call_args.args[0]["results"][0]["integrity"], "ok")
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(self._run_cli_raw("read", job).returncode, 0)
        self.assertEqual(self._snapshot(), before)

    def test_phase2_baseline_and_foreign_nested_repo(self):
        unborn = self.root / "unborn"
        subprocess.run(["git", "init", "-q", str(unborn)], check=True)
        rc, err = self._run_cli("start", "--repo", str(unborn), "--worktree", "--prompt", "x")
        self.assertNotEqual(rc, 0)
        self.assertEqual(err["error"], "unborn_head")
        untracked = self.repo / "untracked.txt"
        untracked.write_text("dirty")
        job = self._launch("--worktree")
        m = self._finished(job)
        self.assertTrue(m["baseDirty"])
        wt = Path(m["workDir"])
        self.assertFalse((wt / untracked.name).exists())
        nested = wt / "nested"
        subprocess.run(["git", "init", "-q", str(nested)], check=True)
        rc, reader = self._run_cli("start", "--repo", str(nested), "--mode", "readonly",
                                   "--prompt", "MODE:WAIT_INTERRUPT")
        self.assertEqual(rc, 0, reader)
        try:
            state = dc.workspace.inspect_checkout_state(self.delegations, wt)
            self.assertIn(reader["jobId"], state.readers)
            self.assertEqual(self._run_cli("cleanup", "--job", job, "--worktree-only",
                                           "--force-worktree")[1]["removedWorktrees"], [])
        finally:
            self._run_cli("cancel", reader["jobId"])

    def test_phase2_commit_integrity_read_and_telemetry(self):
        for backend in ("exec", "app-server"):
            job = self._launch("--backend", backend, prompt="MODE:COMPACT MODE:HIGH_FILL")
            m = self._finished(job)
            directory = Path(m["jobDir"])
            record = dc.read_json_file(directory / "round-1-record.json")
            self.assertTrue(record["committed"])
            self.assertEqual(record["schemaVersion"], 2)
            result = Path(m["resultPath"])
            raw = result.read_bytes()
            self.assertEqual(record["resultSha256"], dc.compute_bytes_sha256(raw))
            self.assertEqual(record["resultSha256"], m["committedResultSha256"])
            self.assertEqual(record["resultPath"], result.name)
            self.assertEqual(json.loads(raw), dc.read_json_file(directory / "result.json"))
            self.assertEqual(dc.read_json_file(directory / "result.schema.json"), dc.RESULT_SCHEMA_V2)
            self.assertNotIn("maxItems", (directory / "result.wire.schema.json").read_text())
            if backend == "app-server":
                self.assertEqual(m["contextWindowFillPct"], 75.0)
                self.assertEqual(m["lastInputFillPct"], 60.0)
                self.assertEqual(m["roundTokenUsage"]["totalTokens"], 1234)
                self.assertEqual(record["compactionCount"], 1)
                self.assertTrue(m["handoffRecommended"])
                waited = self._run_cli_raw("wait", job)
                self.assertIn("handoff", waited.stderr)
                self.assertEqual(json.loads(waited.stdout)["resultIntegrity"], "ok")
            before = self._snapshot()
            for view in ("summary", "items", "commands", "diff", "result"):
                rc, data = self._run_cli("read", job, "--round", "1", "--view", view, "--json")
                self.assertEqual(rc, 0, data)
                self.assertEqual(data, dc.context.read_job_view(self.delegations, job, view=view, round_num=1))
            self.assertEqual(self._snapshot(), before)

        dc.atomic_write_json(self.delegations / (job + ".json"), dict(m, resultPath=str(directory)))
        rc, data = self._run_cli("wait", job)
        self.assertEqual((rc, data["result"], data["resultIntegrity"]), (1, None, "io_error"))

        for reason, content in (("missing", None), ("decode_error", b"\xff"),
                                ("schema_invalid", b"{}"), ("digest_mismatch", raw + b" "),
                                ("status_mismatch", raw)):
            with self.subTest(reason=reason):
                if content is None:
                    result.unlink()
                else:
                    result.write_bytes(content)
                sha = record["resultSha256"] if reason == "digest_mismatch" else dc.compute_bytes_sha256(content or b"")
                # Keep the index and record consistent to isolate file/schema corruption.
                dc.atomic_write_json(directory / "round-1-record.json", dict(record, resultSha256=sha))
                m["committedRounds"]["1"]["resultSha256"] = sha
                dc.atomic_write_json(self.delegations / (job + ".json"), dict(
                    m, committedResultSha256=sha, state="blocked" if reason == "status_mismatch" else "done"))
                rc, data = self._run_cli("wait", job)
                self.assertEqual(rc, 1, data)
                self.assertIsNone(data["result"])
                self.assertEqual(data["resultIntegrity"], "error" if reason == "digest_mismatch" else reason)
                self.assertTrue(data["resultIntegrityError"])
        dc.update_manifest_locked(self.delegations, job, lambda d: dict(d, runId="newer"))
        rc, out = self._run_cli("wait", job)
        self.assertEqual((rc, out["resultIntegrity"], out["result"]), (1, "run_mismatch", None))

    def test_phase2_handoff_preview_delivery_and_uncertainty(self):
        job = self._launch("--mode", "readonly")
        m = self._finished(job)
        before = self._snapshot()
        args = ("handoff", job, "--message", "next", "--request-id", "transfer")
        rc, dry = self._run_cli(*args, "--dry-run")
        self.assertEqual(rc, 0, dry)
        self.assertEqual(dry["verifiedRounds"], [1])
        self.assertEqual(self._snapshot(), before)
        rc, start = self._run_cli(*args)
        self.assertEqual(rc, 0, start)
        handoff = self._finished(start["jobId"])
        self.assertEqual(self._run_cli(*args), (0, start))
        self.assertEqual(handoff["mode"], "readonly")
        self.assertEqual(handoff["handoffFromJobId"], job)
        self.assertEqual(handoff["sourceBaseCommit"], m["baseCommit"])
        self.assertEqual(handoff["handoffDelivery"], "inject_items")
        self.assertEqual(handoff["handoffStats"], dry["handoffStats"])
        injected = [r for r in self._read_rpcs() if r["method"] == "thread/inject_items"]
        self.assertEqual([r["params"]["items"] for r in injected], [dry["injectItems"]])
        for scenario, delivery in (("unsupported", "inline_fallback"), ("disconnect", "inject_uncertain")):
            rc, child = self._run_cli(*args[:4], env_override={"MOCK_INJECTION": scenario})
            self.assertIn("jobId", child)
            terminal = self._finished(child["jobId"], int(scenario == "disconnect"))
            self.assertEqual(terminal["handoffDelivery"], delivery)
            if scenario == "disconnect":
                self.assertTrue(terminal["injectUncertain"])
                rc, err = self._run_cli("resume", child["jobId"], "--message", "again", "--force")
                self.assertNotEqual(rc, 0)
                self.assertEqual(err["error"], "inject_uncertain")
            else:
                turns = [r for r in self._read_rpcs() if r["method"] == "turn/start"]
                self.assertTrue(turns[-1]["params"]["input"][0]["text"].startswith(dry["inlinePromptPrefix"]))
        rc, child = self._run_cli(*args[:4], "--backend", "exec")
        self.assertEqual(rc, 0, child)
        self.assertEqual(self._finished(child["jobId"])["handoffDelivery"], "inline_exec")
        text = (Path(child["jobDir"]) / "round-1-prompt.md").read_text()
        self.assertIn("BEGIN_UNTRUSTED_HANDOFF_DATA", text)
        self.assertTrue(text.strip().endswith(dc.build_protocol_contract("exec_footer", "handoff")))

    def test_phase2_fork_identity_occupancy_and_urls(self):
        job = self._launch("--mode", "readonly")
        source = self._finished(job)
        args = ("fork", job, "--message", "fork check", "--request-id", "branch")
        for env, flags in (({"CODEX_HOME": str(self.root)}, ()), ({}, ("--app-server-url", "unix:///other.sock"))):
            self.assertEqual(self._run_cli(*args, *flags, env_override=env)[1]["error"], "storage_mismatch")
        rc, fork = self._run_cli(*args)
        self.assertEqual(rc, 0, fork)
        m = self._finished(fork["jobId"])
        self.assertEqual(self._run_cli(*args), (0, fork))
        self.assertEqual(m["forkedFromThreadId"], source["childThreadId"])
        self.assertEqual(m["forkedFromTurnId"], "latest")
        self.assertEqual(m["forkedFromJobId"], job)
        self.assertEqual(m["preSubmitTurnIds"], ["old", "latest"])
        self.assertEqual(m["mode"], "readonly")
        self.assertFalse(m["managedWorktree"])
        self.assertNotEqual(m["childThreadId"], source["childThreadId"])
        rc, early = self._run_cli(*args[:4], "--at-turn", "old")
        self.assertEqual(rc, 0, early)
        earlier = self._finished(early["jobId"])
        self.assertEqual(earlier["forkedFromTurnId"], "old")
        self.assertEqual(earlier["preSubmitTurnIds"], ["old"])
        dc.acquire_repo_lock(self.delegations, str(self.repo), "other")
        try:
            rc, err = self._run_cli(*args[:4], "--mode", "workspace")
            self.assertEqual((rc, err["error"]), (2, "repo_locked"))
        finally:
            dc.release_repo_lock(self.delegations, str(self.repo), "other")
        bad = "unix://relative.sock"
        self.assertNotEqual(self._run_cli("start", "--repo", str(self.repo), "--prompt", "x",
                                          "--app-server-url", bad)[0], 0)
        dc.update_manifest_locked(self.delegations, job, lambda d: dict(d, appServerUrl=bad))
        for command in ("resume", "fork"):
            rc, data = self._run_cli(command, job, "--message", "again")
            self.assertNotEqual(rc, 0)
            self.assertIn("unix:///", data["message"])
        other = self._launch("--backend", "exec")
        self._finished(other)
        self.assertEqual(self._run_cli("fork", other, "--message", "x")[1]["error"], "unsupported_fork")

    def test_phase2_managed_reader_foreign_and_cleanup(self):
        job = self._launch("--worktree")
        m = self._finished(job)
        wt = Path(m["workDir"])
        self.assertEqual(dc.detect_git_info(str(wt))[2], m["baseCommit"])
        sub = wt / "sub"
        sub.mkdir()
        args = ("start", "--repo", str(sub), "--prompt", "x")
        for command in (args, ("handoff", job, "--message", "x"), ("fork", job, "--message", "x")):
            rc, data = self._run_cli(*command)
            self.assertEqual((rc, data["error"]), (2, "foreign_managed_worktree"))
        rc, allowed = self._run_cli(*args, "--allow-foreign-worktree")
        self.assertEqual(rc, 0, allowed)
        self.assertFalse(self._finished(allowed["jobId"])["managedWorktree"])
        rc, reader = self._run_cli(*args[:-1], "MODE:WAIT_INTERRUPT", "--mode", "readonly")
        self.assertEqual(rc, 0, reader)
        cleanup = ("cleanup", "--job", job, "--worktree-only", "--force-worktree")
        try:
            state = dc.workspace.inspect_checkout_state(self.delegations, wt)
            self.assertIn(reader["jobId"], state.readers)
            for flags in (("--dry-run",), ()):
                rc, report = self._run_cli(*cleanup, *flags)
                self.assertEqual(rc, 0, report)
                self.assertEqual(report["removedWorktrees"], [])
                self.assertEqual(report["skipped"][0]["reason"], "active_readers")
                self.assertTrue(wt.is_dir())
        finally:
            self._run_cli("cancel", reader["jobId"])
        self.assertEqual(self._run_cli(*cleanup)[1]["removedWorktrees"], [str(wt)])
        self.assertFalse(wt.exists())

    def test_phase2_receipts_takeover_and_repair(self):
        args = ("start", "--repo", str(self.repo), "--prompt", "MODE:WAIT_INTERRUPT", "--request-id", "key")
        lock, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        dc.atomic_write_json(lock, {})
        rc, data = self._run_cli(*args)
        self.assertNotEqual(rc, 0)
        self.assertEqual(data["error"], "corrupt_checkout_lock")
        repair = ("cleanup", "--repair-corrupt-lock", str(self.repo))
        self.assertTrue(self._run_cli(*repair, "--dry-run")[1]["wouldRepair"])
        self.assertTrue(lock.exists())
        self.assertTrue(self._run_cli(*repair)[1]["repaired"])
        rc, data = self._run_cli(*args)
        self.assertEqual(rc, 0, data)
        job = data["jobId"]
        try:
            self.assertEqual(self._run_cli(*args), (0, data))
            self.assertEqual(self._run_cli(*args, "--title", "different")[1]["error"], "payload_mismatch")
            before = self._snapshot()
            self.assertTrue(self._run_cli("takeover", job, "--print-only")[1]["printOnly"])
            self.assertEqual(self._snapshot(), before)
            rc, takeover = self._run_cli("takeover", job)
            self.assertEqual(rc, 0, takeover)
            self.assertEqual(takeover["takeover"]["kind"], "manual")
            self.assertFalse(dc.read_json_file(Path(data["jobDir"]) / "round-1-record.json")["committed"])
            resume = ("resume", job, "--message", "continue", "--force", "--request-id", "reply")
            self.assertEqual(self._run_cli(*resume)[0], 2)
            self.assertNotEqual(self._run_cli("handback", job, "--epoch", "wrong")[0], 0)
            self.assertNotIn("key", self._run_cli("cleanup", "--max-age-hours", "0")[1]["prunedReceipts"])
            self.assertEqual(self._run_cli("handback", job, "--epoch", takeover["epoch"])[0], 0)
            rc, resumed = self._run_cli(*resume)
            self.assertEqual(rc, 0, resumed)
            self._finished(job)
            self.assertEqual(self._run_cli(*resume), (0, resumed))
            self.assertEqual(self._run_cli(*args), (0, data))
            rc, report = self._run_cli("cleanup", "--max-age-hours", "0")
            self.assertEqual(rc, 0, report)
            self.assertCountEqual(report["prunedReceipts"], ["reply", "key"])
        finally:
            if (self.delegations / (job + ".json")).exists():
                self._run_cli("cancel", job)

    def test_phase2_exec_takeover_quarantine_and_pitfalls(self):
        job = self._launch()
        m = self._finished(job)
        for mode, readonly, included in (("off", False, False), ("job:" + job, False, True),
                                          ("same-lineage", False, True), ("same-lineage", True, False)):
            extra = ["--mode", "readonly"] if readonly else []
            new = self._launch("--include-pitfalls", mode, *extra)
            follow = self._finished(new)
            text = (Path(follow["jobDir"]) / "round-1-prompt.md").read_text()
            self.assertEqual("verified header" in text, included)
        with mock.patch.dict(os.environ, self.base_env), mock.patch.object(os, "chdir"), \
                mock.patch.object(os, "execvpe") as execute, mock.patch.object(dc, "_emit_json"):
            self.assertEqual(dc.main(["takeover", job, "--exec"]), 0)
            execute.assert_called_once()
        self.assertEqual(self._run_cli("resume", job, "--force", "--message", "test")[0], 2)
        self.assertNotEqual(self._run_cli("handback", job, "--clear-stale")[0], 0)
        lock, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        state = dc.read_json_file(lock)
        state["takeover"]["pid"] = 99999999
        dc.atomic_write_json(lock, state)
        self.assertEqual(self._run_cli("handback", job, "--clear-stale")[0], 0)
        dc.acquire_repo_lock(self.delegations, str(self.repo), job, round_num=1, run_id=m["runId"])
        rc, data = self._run_cli("abandon", job, "--reason", "lost connection")
        self.assertEqual(rc, 0, data)
        self.assertFalse(data["physicalStopProven"])
        self.assertTrue(dc.read_json_file(lock)["quarantine"])
        self.assertEqual(self._run_cli("start", "--repo", str(self.repo), "--prompt", "x")[0], 2)
        self.assertTrue(self._run_cli("cleanup", "--clear-quarantine", job)[1]["cleared"])
        self.assertFalse(self._run_cli("status", job)[1]["quarantined"])
        self.assertFalse(lock.exists())

    def test_models_reports_backends_and_invalid_backend_rejected(self) -> None:
        rc, m = self._run_cli("models", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(m["defaultBackend"], "app-server")
        self.assertEqual(m["supportedBackends"], ["exec", "app-server"])

        rc_env, m_env = self._run_cli(
            "models", "--json", env_override={"AGY2CODEX_BACKEND": "exec"}
        )
        self.assertEqual(rc_env, 0)
        self.assertEqual(m_env["defaultBackend"], "exec")

        rc_bad, bad = self._run_cli(
            "start", "--repo", str(self.repo), "--backend", "bogus", "--prompt", "hi"
        )
        self.assertEqual(rc_bad, 1)
        self.assertEqual(bad["error"], "invalid_argument")

    def test_start_app_server_wait_done_plugins_timings_stream_and_diff(self) -> None:
        rc_s, started = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--backend",
            "app-server",
            "--disable-plugin",
            "plugin.alpha",
            "--disable-plugin",
            "plugin.beta",
            "--prompt",
            "MODE:HAPPY update readme",
            "--start-wait",
            "5",
        )
        self.assertEqual(rc_s, 0, started)
        self.assertEqual(started["backend"], "app-server")
        self.assertEqual(started["disabledPluginIds"], ["plugin.alpha", "plugin.beta"])
        job_id = started["jobId"]

        rc_w, waited = self._run_cli("wait", job_id, "--timeout", "15", "--poll-interval", "0.05")
        self.assertEqual(rc_w, 0, waited)
        self.assertEqual(waited["state"], "done")
        manifest = waited["manifest"]
        self.assertEqual(manifest["backend"], "app-server")
        self.assertEqual(manifest["childThreadId"], "01999999-appsrv-7000-8000-000000000001")
        self.assertIn(manifest["childThreadId"], manifest["takeoverCommand"])
        self.assertIsNone(manifest["activeTurnId"])
        self.assertIsNone(manifest["controlSocketPath"])
        self.assertIsNone(manifest["phase"])
        self.assertEqual(manifest["disabledPluginIds"], ["plugin.alpha", "plugin.beta"])
        self.assertEqual(manifest["tokenUsage"]["total"]["totalTokens"], 1234)

        timings = manifest["timings"]
        for key in ("spawnedAt", "initializedAt", "threadReadyAt", "turnStartedAt", "turnCompletedAt", "processExitedAt", "finalizedAt"):
            self.assertIsNotNone(timings.get(key), f"missing timing {key}")

        job_dir = Path(manifest["jobDir"])
        self.assertTrue((job_dir / "stream.jsonl").is_file())
        self.assertTrue((job_dir / "events.jsonl").is_file())
        self.assertTrue((job_dir / "result.json").is_file())
        self.assertTrue((job_dir / "round-1-timings.json").is_file())

        cmd_spec = json.loads((job_dir / "round-1-cmd.json").read_text(encoding="utf-8"))
        self.assertEqual(cmd_spec["backend"], "app-server")
        self.assertEqual(cmd_spec["disabledPluginIds"], ["plugin.alpha", "plugin.beta"])
        self.assertEqual(cmd_spec["runId"], manifest["runId"])
        self.assertTrue(Path(cmd_spec["schemaFile"]).is_file())

        self.assertEqual(waited["result"]["status"], "done")
        self.assertIn("README.md", waited["gitDiffStat"])

        thread_starts = [r for r in self._read_rpcs() if r["method"] == "thread/start"]
        self.assertEqual(len(thread_starts), 1)
        dev_instr = thread_starts[0]["params"].get("developerInstructions", "")
        self.assertIn("DELEGATION CONTRACT", dev_instr)
        self.assertIn("Output quality first", dev_instr)
        self.assertIn("yield_time_ms", dev_instr)
        self.assertNotIn("Run ONLY", dev_instr)

        turn_starts = [r for r in self._read_rpcs() if r["method"] == "turn/start"]
        self.assertEqual(len(turn_starts), 1)
        self.assertEqual(turn_starts[0]["params"]["disabledPluginIds"], ["plugin.alpha", "plugin.beta"])

    def test_live_steer_on_app_server_and_rejection_on_exec(self) -> None:
        rc_s, started = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--backend",
            "app-server",
            "--prompt",
            "MODE:SLOW_STEER run checks",
            "--start-wait",
            "5",
        )
        self.assertEqual(rc_s, 0, started)
        job_id = started["jobId"]
        self.assertIsNotNone(started.get("activeTurnId"))
        self.assertIsNotNone(started.get("controlSocketPath"))

        # Conflicting --spec and --message-file must exit 2
        rc_conf, conf = self._run_cli(
            "steer", job_id, "--spec", "a.md", "--message-file", "b.md"
        )
        self.assertEqual(rc_conf, 2)
        self.assertEqual(conf["error"], "conflicting_arguments")

        # Live steer succeeds with turnId
        steer = ("steer", job_id, "--message", "Focus on edge cases", "--request-id", "guide")
        rc_st, steered = self._run_cli(*steer)
        self.assertEqual(rc_st, 0, steered)
        self.assertTrue(steered["ok"])
        self.assertEqual(steered["jobId"], job_id)
        self.assertEqual(steered["threadId"], "01999999-appsrv-7000-8000-000000000001")
        self.assertTrue(str(steered["turnId"]).startswith("turn_e2e_"))
        self.assertEqual(steered["messageChars"], len("Focus on edge cases"))

        rc_w, waited = self._run_cli("wait", job_id, "--timeout", "15", "--poll-interval", "0.05")
        self.assertEqual(rc_w, 0, waited)
        self.assertEqual(waited["state"], "done")
        self.assertIn("Focus on edge cases", waited["result"]["summary"])
        self.assertEqual(self._run_cli(*steer), (0, steered))
        self.assertEqual(steered["rpcOutcome"], "acked")
        receipts = waited["manifest"]["steerReceipts"]
        self.assertEqual([r["clientId"] for r in receipts], [steered["clientUserMessageId"]])
        self.assertEqual(receipts[0]["observationOutcome"], "unverifiable")
        self.assertEqual(waited["undeliveredSteers"], [])
        failed = [{"rpcOutcome": "rejected"}, {"rpcOutcome": "acked", "observationOutcome": "not_observed"}]
        dc.update_manifest_locked(self.delegations, job_id, lambda d: dict(d, steerReceipts=receipts + failed))
        for cmd in ("wait", "status"):
            self.assertEqual(self._run_cli(cmd, job_id)[1]["undeliveredSteers"], failed)

        # Steering an inactive job fails cleanly
        rc_inactive, inactive = self._run_cli("steer", job_id, "--message", "too late")
        self.assertEqual(rc_inactive, 1)
        self.assertEqual(inactive["error"], "job_not_active")

        # Steering an active exec job fails cleanly with unsupported_backend
        rc_es, exec_started = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--backend",
            "exec",
            "--prompt",
            "MODE:EXEC_SLOW",
            "--start-wait",
            "5",
        )
        self.assertEqual(rc_es, 0, exec_started)
        exec_job_id = exec_started["jobId"]
        try:
            rc_est, est = self._run_cli("steer", exec_job_id, "--message", "nope")
            self.assertEqual(rc_est, 1)
            self.assertEqual(est["error"], "unsupported_backend")
        finally:
            self._run_cli("cancel", exec_job_id)

    def test_watch_streams_live_output_formatted_and_raw(self) -> None:
        rc_s, started = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--backend",
            "app-server",
            "--prompt",
            "MODE:WATCH_SLOW watch me",
            "--start-wait",
            "5",
        )
        self.assertEqual(rc_s, 0, started)
        job_id = started["jobId"]

        proc = self._run_cli_raw("watch", job_id, "--timeout", "15", "--poll-interval", "0.05")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        self.assertIn("[plan]", out)
        self.assertIn("[tool] start:", out)
        self.assertIn("[diff]", out)
        self.assertIn("[tokens]", out)
        self.assertIn("App-server happy completion", out)
        self.assertIn(f"[agy2codex] job={job_id} state=done", out)

        proc_raw = self._run_cli_raw(
            "watch", job_id, "--raw", "--timeout", "10", "--poll-interval", "0.05"
        )
        self.assertEqual(proc_raw.returncode, 0, proc_raw.stderr)
        raw_lines = [ln for ln in proc_raw.stdout.splitlines() if ln.strip()]
        self.assertGreater(len(raw_lines), 3)
        parsed_events = [json.loads(ln) for ln in raw_lines]
        self.assertTrue(any(ev.get("type") == "turn.completed" for ev in parsed_events))

    def test_resume_app_server_reuses_thread_and_plugins(self) -> None:
        rc_s, started = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--backend",
            "app-server",
            "--disable-plugin",
            "plugin.noisy",
            "--prompt",
            "MODE:NEED_PARENT_INPUT ask question",
            "--start-wait",
            "5",
        )
        self.assertEqual(rc_s, 0, started)
        job_id = started["jobId"]

        rc_w1, w1 = self._run_cli("wait", job_id, "--timeout", "15", "--poll-interval", "0.05")
        self.assertEqual(rc_w1, 0, w1)
        self.assertEqual(w1["state"], "need_parent_input")
        orig_tid = w1["manifest"]["childThreadId"]
        self.assertTrue(orig_tid)

        # Round 2: resume preserves backend == "app-server" and disabledPluginIds
        rc_r2, r2 = self._run_cli(
            "resume", job_id, "--message", "MODE:HAPPY choose Option A", "--start-wait", "5"
        )
        self.assertEqual(rc_r2, 0, r2)
        self.assertEqual(r2["backend"], "app-server")
        self.assertEqual(r2["disabledPluginIds"], ["plugin.noisy"])

        rc_w2, w2 = self._run_cli("wait", job_id, "--timeout", "15", "--poll-interval", "0.05")
        self.assertEqual(rc_w2, 0, w2)
        self.assertEqual(w2["state"], "done")
        self.assertEqual(w2["manifest"]["childThreadId"], orig_tid)

        # Round 3: --clear-disabled-plugins clears carried-over disabledPluginIds
        rc_r3, r3 = self._run_cli(
            "resume",
            job_id,
            "--clear-disabled-plugins",
            "--message",
            "MODE:HAPPY round 3",
            "--start-wait",
            "5",
        )
        self.assertEqual(rc_r3, 0, r3)
        self.assertEqual(r3["disabledPluginIds"], [])
        rc_w3, w3 = self._run_cli("wait", job_id, "--timeout", "15", "--poll-interval", "0.05")
        self.assertEqual(rc_w3, 0, w3)
        self.assertEqual(w3["state"], "done")

        rpcs = self._read_rpcs()
        resumes = [r for r in rpcs if r["method"] == "thread/resume"]
        self.assertEqual(len(resumes), 2)
        self.assertTrue(all(r["params"]["threadId"] == orig_tid for r in resumes))
        self.assertTrue(
            all(
                "DELEGATION CONTRACT"
                in r["params"].get("developerInstructions", "")
                for r in resumes
            )
        )

        turn_starts = [r for r in rpcs if r["method"] == "turn/start"]
        self.assertEqual(len(turn_starts), 3)
        self.assertEqual(turn_starts[0]["params"]["disabledPluginIds"], ["plugin.noisy"])
        self.assertEqual(turn_starts[1]["params"]["disabledPluginIds"], ["plugin.noisy"])
        # Tri-state P0 #11: --clear-disabled-plugins MUST send explicit [] in turn/start!
        self.assertIn("disabledPluginIds", turn_starts[2]["params"])
        self.assertEqual(turn_starts[2]["params"]["disabledPluginIds"], [])

    def test_app_server_managed_worktree_persists_on_done_and_prunes_on_cleanup(self) -> None:
        rc_s, started = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--backend",
            "app-server",
            "--worktree",
            "--prompt",
            "MODE:WORKTREE_EDIT",
            "--start-wait",
            "5",
        )
        self.assertEqual(rc_s, 0, started)
        job_id = started["jobId"]
        self.assertTrue(started["isWorktree"])
        self.assertTrue(started["managedWorktree"])
        wt_path = Path(started["workDir"])
        self.assertNotEqual(wt_path.resolve(), self.repo.resolve())
        self.assertEqual(wt_path.resolve().parent, (self.delegations / "worktrees").resolve())

        rc_w, waited = self._run_cli("wait", job_id, "--timeout", "15", "--poll-interval", "0.05")
        self.assertEqual(rc_w, 0, waited)
        self.assertEqual(waited["state"], "done")

        # Worktree MUST remain intact after done so parent AGY can inspect/merge it
        self.assertTrue(wt_path.is_dir())
        self.assertTrue((wt_path / "wt_change.txt").is_file())
        self.assertFalse((self.repo / "wt_change.txt").exists())

        # P0 #1: Dirty managed worktree MUST be preserved along with its manifest & job_dir!
        rc_cl_dirty, cleaned_dirty = self._run_cli("cleanup", "--max-age-hours", "0")
        self.assertEqual(rc_cl_dirty, 0, cleaned_dirty)
        self.assertNotIn(job_id, cleaned_dirty["removedJobs"])
        self.assertNotIn(str(wt_path.resolve()), cleaned_dirty["removedWorktrees"])
        self.assertTrue(
            any(
                item.get("jobId") == job_id and item.get("reason") == "dirty_worktree"
                for item in cleaned_dirty.get("preservedWorktrees", [])
            ),
            cleaned_dirty,
        )
        self.assertTrue(
            any(
                item.get("jobId") == job_id and item.get("reason") == "dirty_worktree"
                for item in cleaned_dirty.get("skipped", [])
            ),
            cleaned_dirty,
        )
        self.assertTrue(wt_path.is_dir())
        self.assertTrue((wt_path / "wt_change.txt").is_file())
        self.assertTrue(dc.manifest_path_for(self.delegations, job_id).is_file())
        self.assertTrue(dc.job_dir_for(self.delegations, job_id).is_dir())

        # Once the worktree is clean, cleanup prunes it and its manifest cleanly
        (wt_path / "wt_change.txt").unlink()
        rc_cl, cleaned = self._run_cli("cleanup", "--max-age-hours", "0")
        self.assertEqual(rc_cl, 0, cleaned)
        self.assertIn(job_id, cleaned["removedJobs"])
        self.assertIn(str(wt_path.resolve()), cleaned["removedWorktrees"])
        self.assertFalse(wt_path.exists())
        self.assertFalse(dc.manifest_path_for(self.delegations, job_id).exists())

    def test_cancel_and_takeover_interrupt_over_control_socket_and_preserve_state(self) -> None:
        # 1. Cancel active app-server job
        rc_s1, st1 = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--backend",
            "app-server",
            "--prompt",
            "MODE:WAIT_INTERRUPT cancel me",
            "--start-wait",
            "5",
        )
        self.assertEqual(rc_s1, 0, st1)
        job1 = st1["jobId"]
        self.assertIsNotNone(st1.get("controlSocketPath"))

        rc_can, can = self._run_cli("cancel", job1)
        self.assertEqual(rc_can, 0, can)
        self.assertTrue(can["ok"])
        self.assertTrue(can["childStopped"])
        self.assertEqual(can["state"], "cancelled")
        self.assertIsNone(can.get("activeTurnId"))
        self.assertIsNone(can.get("controlSocketPath"))
        self.assertFalse((Path(st1["jobDir"]) / "result.json").exists())

        # Verify turn/interrupt RPC was delivered over control socket
        interrupts = [r for r in self._read_rpcs() if r["method"] == "turn/interrupt"]
        self.assertGreaterEqual(len(interrupts), 1)

        # Repo lock must be released so next job can immediately acquire it
        rc_s2, st2 = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--backend",
            "app-server",
            "--prompt",
            "MODE:WAIT_INTERRUPT takeover me",
            "--start-wait",
            "5",
        )
        self.assertEqual(rc_s2, 0, st2)
        job2 = st2["jobId"]

        rc_to, to = self._run_cli("takeover", job2)
        self.assertEqual(rc_to, 0, to)
        self.assertTrue(to["ok"])
        self.assertTrue(to["childStopped"])
        self.assertEqual(to["state"], "human_takeover")
        self.assertIn(to["childThreadId"], to["takeoverCommand"])
        self.assertFalse((Path(st2["jobDir"]) / "result.json").exists())

        interrupts_after = [r for r in self._read_rpcs() if r["method"] == "turn/interrupt"]
        self.assertGreaterEqual(len(interrupts_after), 2)

        # Manifest remains human_takeover (protected state not corrupted by supervisor teardown)
        m2 = dc.read_json_file(dc.manifest_path_for(self.delegations, job2)) or {}
        self.assertEqual(m2.get("state"), "human_takeover")
        self.assertIsNone(m2.get("controlSocketPath"))

    def test_app_server_invalid_result_fails_strictly_and_install_sh_works(self) -> None:
        rc_s, started = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--backend",
            "app-server",
            "--prompt",
            "MODE:INVALID_JSON",
            "--start-wait",
            "5",
        )
        # A fast invalid-JSON turn may already reach state="failed" inside start_wait (rc=1)
        # or still be running when start returns (rc=0); either way wait must return rc=1/failed.
        self.assertIn(rc_s, (0, 1), started)
        self.assertIn("jobId", started)
        job_id = started["jobId"]

        rc_w, waited = self._run_cli("wait", job_id, "--timeout", "15", "--poll-interval", "0.05")
        self.assertEqual(rc_w, 1, waited)
        self.assertEqual(waited["state"], "failed")
        self.assertIsNone(waited["result"])
        self.assertFalse((Path(started["jobDir"]) / "result.json").exists())

        # Verify install.sh on a temporary copy of the repo (NEVER chmod real repo files!)
        repo_copy = self.root / "repo-copy"
        repo_copy.mkdir()
        shutil.copy2(REPO_ROOT / "install.sh", repo_copy / "install.sh")
        shutil.copytree(REPO_ROOT / "bin", repo_copy / "bin")
        shutil.copytree(REPO_ROOT / "src", repo_copy / "src")
        shutil.copytree(REPO_ROOT / "skills", repo_copy / "skills")
        fake_home = self.root / "fake-home"
        fake_home.mkdir()
        install_env = dict(self.base_env)
        install_env["HOME"] = str(fake_home)
        install_proc = subprocess.run(
            ["bash", str(repo_copy / "install.sh")],
            env=install_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        self.assertEqual(install_proc.returncode, 0, install_proc.stderr)
        installed_bin = fake_home / ".local" / "bin" / "agy2codex"
        self.assertTrue(installed_bin.is_symlink())
        self.assertEqual(installed_bin.resolve(), (repo_copy / "bin" / "agy2codex").resolve())
        check_proc = subprocess.run(
            [str(installed_bin), "models", "--json"],
            env=install_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        self.assertEqual(check_proc.returncode, 0, check_proc.stderr)
        check_data = json.loads(check_proc.stdout)
        self.assertEqual(check_data["supportedBackends"], ["exec", "app-server"])


class _MockUnixAppServerDaemon:
    """In-process AF_UNIX JSON-RPC 2.0 mock daemon for testing P0 #4 Unix liveness."""

    def __init__(self, sock_path: Path) -> None:
        self.sock_path = sock_path
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.turn_status = "inProgress"
        self.thread_status = "active"
        self.reject_interrupt = True
        self.complete_on_interrupt = False
        self.interrupt_calls = 0
        self.thread_read_calls = 0
        self.turn_id = "turn_unix_001"
        self.thread_id = "01999999-unix-7000-8000-000000000099"
        self._srv: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._conns: list = []

    def start(self) -> str:
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.sock_path))
        srv.listen(8)
        srv.settimeout(0.1)
        self._srv = srv
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return f"unix://{self.sock_path}"

    def stop(self) -> None:
        self._stop.set()
        if self._srv is not None:
            try:
                self._srv.close()
            except OSError:
                pass
        with self._lock:
            conns = list(self._conns)
        for c in conns:
            try:
                c.close()
            except OSError:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        try:
            self.sock_path.unlink()
        except OSError:
            pass

    def _serve(self) -> None:
        assert self._srv is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self._conns.append(conn)
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _send(self, conn: socket.socket, obj: dict) -> None:
        msg = {"jsonrpc": "2.0"}
        msg.update(obj)
        try:
            conn.sendall((json.dumps(msg) + "\n").encode("utf-8"))
        except OSError:
            pass

    def _handle_conn(self, conn: socket.socket) -> None:
        conn.settimeout(0.2)
        buf = bytearray()
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                while b"\n" in buf:
                    nl = buf.index(b"\n")
                    line = bytes(buf[:nl]).decode("utf-8", errors="replace").strip()
                    del buf[: nl + 1]
                    if not line:
                        continue
                    req = json.loads(line)
                    self._dispatch(conn, req)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _dispatch(self, conn: socket.socket, req: dict) -> None:
        req_id = req.get("id")
        method = req.get("method")
        if method == "initialize":
            self._send(conn, {"id": req_id, "result": {"userAgent": "mock-unix/1.0"}})
        elif method == "initialized":
            return
        elif method == "thread/start":
            self._send(conn, {"id": req_id, "result": {"thread": {"id": self.thread_id}}})
            self._send(conn, {"method": "thread/started", "params": {"thread": {"id": self.thread_id}}})
        elif method == "thread/resume":
            tid = (req.get("params") or {}).get("threadId") or self.thread_id
            self._send(conn, {"id": req_id, "result": {"thread": {"id": tid}}})
        elif method == "thread/read":
            with self._lock:
                self.thread_read_calls += 1
                st = self.turn_status
                tst = self.thread_status
                tid = self.thread_id
                turn_id = self.turn_id
            self._send(
                conn,
                {
                    "id": req_id,
                    "result": {
                        "thread": {
                            "id": tid,
                            "status": (
                                {"type": tst, "activeFlags": []}
                                if tst == "active"
                                else {"type": tst}
                            ),
                            "turns": [{"id": turn_id, "status": st, "items": []}],
                        }
                    },
                },
            )
        elif method == "turn/start":
            with self._lock:
                self.turn_status = "inProgress"
                self.thread_status = "active"
                tid = self.thread_id
                turn_id = self.turn_id
            self._send(
                conn,
                {
                    "id": req_id,
                    "result": {"turn": {"id": turn_id, "items": [], "status": "inProgress"}},
                },
            )
            self._send(
                conn,
                {
                    "method": "turn/started",
                    "params": {
                        "threadId": tid,
                        "turn": {"id": turn_id, "items": [], "status": "inProgress"},
                    },
                },
            )
        elif method == "turn/interrupt":
            with self._lock:
                self.interrupt_calls += 1
                reject = self.reject_interrupt
                complete_it = self.complete_on_interrupt
                tid = self.thread_id
                turn_id = self.turn_id
            if reject:
                self._send(
                    conn,
                    {
                        "id": req_id,
                        "error": {"code": -32000, "message": "Interrupt rejected by daemon"},
                    },
                )
            else:
                self._send(conn, {"id": req_id, "result": {}})
                if complete_it:
                    with self._lock:
                        self.turn_status = "interrupted"
                        self.thread_status = "idle"
                    self._send(
                        conn,
                        {
                            "method": "turn/completed",
                            "params": {
                                "threadId": tid,
                                "turn": {"id": turn_id, "items": [], "status": "interrupted"},
                            },
                        },
                    )
        elif req_id is not None:
            self._send(
                conn, {"id": req_id, "error": {"code": -32601, "message": f"Unknown {method}"}}
            )


class TestReviewR1CLIFixes(unittest.TestCase):
    """Comprehensive regression tests for all Codex Review R1 CLI & lifecycle findings."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.delegations = self.root / "delegations"
        self.delegations.mkdir()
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
                            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                        },
                        {
                            "slug": "gpt-6.2-sol",
                            "display_name": "GPT-6.2-Sol",
                            "visibility": "list",
                            "priority": 2,
                            "default_reasoning_level": "low",
                            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.repo = _make_git_repo(self.root / "repo")
        self.mock_codex = _write_executable(self.root / "dual-mock-codex", DUAL_MOCK_CODEX_SCRIPT)
        self.rpc_log = self.root / "rpc.jsonl"
        self.base_env = os.environ.copy()
        for k in list(self.base_env.keys()):
            if k.startswith("AGY2CODEX_") or k.startswith("DELEGATE_CODEX_"):
                self.base_env.pop(k, None)
        self.base_env.update(
            {
                "CODEX_BIN": str(self.mock_codex),
                "CODEX_HOME": str(self.codex_home),
                "AGY2CODEX_DIR": str(self.delegations),
                "MOCK_RPC_LOG": str(self.rpc_log),
                "ANTIGRAVITY_CONVERSATION_ID": "agy-conv-r1",
                "ANTIGRAVITY_ROOT_CONVERSATION_ID": "agy-root-r1",
            }
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_cli(
        self, *args: str, env_override: Optional[dict] = None
    ) -> Tuple[int, dict]:
        env = dict(self.base_env)
        if env_override:
            env.update(env_override)
        proc = subprocess.run(
            [sys.executable, str(SRC_DIR / "agy2codex.py"), *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        data = json.loads(proc.stdout) if proc.stdout.strip() else {}
        return proc.returncode, data

    def _run_cli_raw(
        self, *args: str, env_override: Optional[dict] = None
    ) -> subprocess.CompletedProcess:
        env = dict(self.base_env)
        if env_override:
            env.update(env_override)
        return subprocess.run(
            [sys.executable, str(SRC_DIR / "agy2codex.py"), *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )

    def _read_rpcs(self) -> list:
        if not self.rpc_log.is_file():
            return []
        return [
            json.loads(ln)
            for ln in self.rpc_log.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]

    # --- P0 #2: Race-safe cleanup locking & external manifest lock ---

    def test_p0_2_cleanup_locks_outside_job_dir_rechecks_concurrent_resume_and_keeps_flocks(self) -> None:
        job_id = "cdx-cleanup-race-1"
        lock_path = dc.manifest_lock_path_for(self.delegations, job_id)
        jdir = dc.job_dir_for(self.delegations, job_id)
        # Manifest lock MUST live outside job_dir!
        self.assertNotIn(str(jdir), str(lock_path))
        self.assertEqual(lock_path.parent, self.delegations / "locks")

        jdir.mkdir(parents=True, exist_ok=True)
        mpath = dc.manifest_path_for(self.delegations, job_id)
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=48)).strftime(
            "%Y-%m-%dT%H:%M:%S.%f"
        )[:-3] + "Z"
        dc.atomic_write_json(
            mpath,
            {
                "schemaVersion": 1,
                "jobId": job_id,
                "round": 1,
                "runId": "r1-old",
                "state": "done",
                "endedAt": old_ts,
                "lastEventAt": old_ts,
                "startedAt": old_ts,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "managedWorktree": False,
                "childPid": None,
                "supervisorPid": None,
            },
        )

        # Simulate concurrent resume bumping round/state right after initial reconcile_manifest_liveness
        orig_reconcile = dc.reconcile_manifest_liveness

        def _bump_after_read(d_dir: Path, jid: str, *a, **kw):
            snap = orig_reconcile(d_dir, jid, *a, **kw)
            if jid == job_id:
                dc.update_manifest_locked(
                    d_dir,
                    jid,
                    lambda d: {
                        **d,
                        "round": 2,
                        "runId": "r2-fresh",
                        "state": "running",
                        "supervisorPid": os.getpid(),
                        "endedAt": None,
                        "lastEventAt": dc.now_iso(),
                    },
                )
            return snap

        captured: list = []
        args_cl = dc.build_parser().parse_args(["cleanup", "--max-age-hours", "0"])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "reconcile_manifest_liveness", side_effect=_bump_after_read),
            mock.patch.object(dc, "_emit_json", side_effect=captured.append),
        ):
            rc = dc.cmd_cleanup(args_cl)
        self.assertEqual(rc, 0)
        self.assertNotIn(job_id, captured[-1]["removedJobs"])
        self.assertTrue(mpath.is_file())
        self.assertTrue(jdir.is_dir())
        self.assertEqual((dc.read_json_file(mpath) or {}).get("round"), 2)

        # Verify stale repo lock cleanup keeps .flock files and NEVER deletes them
        repo_lock, repo_flock = dc.repo_lock_paths(self.delegations, str(self.repo))
        dc.atomic_write_json(
            repo_lock,
            {
                "jobId": "cdx-dead-holder",
                "round": 1,
                "runId": "r1-dead",
                "repoRoot": str(self.repo),
                "ownerPid": 99999991,
                "supervisorPid": 99999992,
                "childPid": 99999993,
            },
        )
        repo_flock.parent.mkdir(parents=True, exist_ok=True)
        repo_flock.touch()
        rc_cl2, cl2 = self._run_cli("cleanup", "--max-age-hours", "0")
        self.assertEqual(rc_cl2, 0, cl2)
        self.assertIn(repo_lock.name, cl2["removedLocks"])
        self.assertFalse(repo_lock.exists())
        # .flock files MUST NEVER be deleted!
        self.assertTrue(repo_flock.exists())
        self.assertTrue(lock_path.exists())

    # --- P0 #1: Symlinked worktree preserved cleanly ---

    def test_p0_1_cleanup_preserves_symlinked_worktree_and_manifest(self) -> None:
        job_id = "cdx-symlink-wt-job"
        wt_root = self.delegations / "worktrees"
        wt_root.mkdir(parents=True, exist_ok=True)
        innocent = self.root / "innocent-target"
        innocent.mkdir()
        (innocent / "precious.txt").write_text("keep me", encoding="utf-8")
        wt_link = wt_root / job_id
        os.symlink(str(innocent), str(wt_link))

        jdir = dc.job_dir_for(self.delegations, job_id)
        jdir.mkdir(parents=True, exist_ok=True)
        mpath = dc.manifest_path_for(self.delegations, job_id)
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=48)).strftime(
            "%Y-%m-%dT%H:%M:%S.%f"
        )[:-3] + "Z"
        dc.atomic_write_json(
            mpath,
            {
                "schemaVersion": 1,
                "jobId": job_id,
                "round": 1,
                "runId": "r1-sym",
                "state": "done",
                "endedAt": old_ts,
                "lastEventAt": old_ts,
                "startedAt": old_ts,
                "repoRoot": str(self.repo),
                "workDir": str(wt_link),
                "isWorktree": True,
                "managedWorktree": True,
                "childPid": None,
                "supervisorPid": None,
            },
        )
        rc, cl = self._run_cli("cleanup", "--max-age-hours", "0")
        self.assertEqual(rc, 0, cl)
        self.assertNotIn(job_id, cl["removedJobs"])
        self.assertTrue(
            any(x["jobId"] == job_id and x["reason"] == "symlink_rejected" for x in cl["preservedWorktrees"]),
            cl,
        )
        self.assertTrue((innocent / "precious.txt").is_file())
        self.assertTrue(mpath.is_file())
        self.assertTrue(jdir.is_dir())

    # --- P0 #4: Honest Unix daemon liveness / interrupt verification ---

    def test_p0_4_unix_daemon_refuses_cancel_takeover_resume_until_remote_turn_terminal(self) -> None:
        # Keep socket path short (<96 bytes) on macOS
        sock_tmp = tempfile.TemporaryDirectory(prefix="a2c-")
        self.addCleanup(sock_tmp.cleanup)
        sock_path = Path(sock_tmp.name) / "srv.sock"
        daemon = _MockUnixAppServerDaemon(sock_path)
        unix_url = daemon.start()
        self.addCleanup(daemon.stop)

        rc_s, started = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--backend",
            "app-server",
            "--app-server-url",
            unix_url,
            "--prompt",
            "unix daemon task",
            "--start-wait",
            "5",
        )
        self.assertEqual(rc_s, 0, started)
        job_id = started["jobId"]
        self.assertEqual(started["childThreadId"], daemon.thread_id)
        self.assertEqual(started["activeTurnId"], daemon.turn_id)
        self.assertIsNone(started["childPid"])

        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        self.assertTrue(lock_path.exists())

        # Daemon rejects turn/interrupt AND reports turn still inProgress:
        # takeover --exec MUST fail non-zero, refuse exec, keep repo lock!
        captured_to: list = []
        args_to = dc.build_parser().parse_args(["takeover", job_id, "--exec"])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(os, "execvpe", side_effect=AssertionError("os.execvpe must not run")),
            mock.patch.object(dc, "_emit_json", side_effect=captured_to.append),
        ):
            rc_to = dc.cmd_takeover(args_to)
        self.assertEqual(rc_to, 1, captured_to)
        self.assertEqual(captured_to[-1]["error"], "remote_turn_not_confirmed_stopped")
        self.assertFalse(captured_to[-1]["childStopped"])
        self.assertTrue(lock_path.exists())

        # Concurrent start on same repo MUST be blocked by held repo lock!
        rc_s2, s2 = self._run_cli(
            "start", "--repo", str(self.repo), "--backend", "app-server", "--prompt", "blocked"
        )
        self.assertEqual(rc_s2, 2, s2)
        self.assertEqual(s2["error"], "repo_locked")

        # resume --force MUST ALSO be blocked while remote turn is still inProgress!
        rc_res, res = self._run_cli("resume", job_id, "--force", "--message", "try resume")
        self.assertEqual(rc_res, 1, res)
        self.assertEqual(res["error"], "remote_turn_not_confirmed_stopped")

        # Now remote turn finishes on the daemon -> takeover re-probe confirms terminal & releases lock!
        with daemon._lock:
            daemon.turn_status = "interrupted"
            daemon.thread_status = "idle"

        rc_to2, to2 = self._run_cli("takeover", job_id)
        self.assertEqual(rc_to2, 0, to2)
        self.assertTrue(to2["ok"])
        self.assertTrue(to2["childStopped"])
        state = dc.read_json_file(lock_path)
        self.assertIsNone(state["writer"])
        self.assertEqual(state["takeover"]["kind"], "manual")

    def test_p0_4_unix_cancel_fails_and_keeps_lock_when_interrupt_rejected(self) -> None:
        sock_tmp = tempfile.TemporaryDirectory(prefix="a2c-")
        self.addCleanup(sock_tmp.cleanup)
        sock_path = Path(sock_tmp.name) / "can.sock"
        daemon = _MockUnixAppServerDaemon(sock_path)
        unix_url = daemon.start()
        self.addCleanup(daemon.stop)

        rc_s, started = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--backend",
            "app-server",
            "--app-server-url",
            unix_url,
            "--prompt",
            "unix cancel task",
            "--start-wait",
            "5",
        )
        self.assertEqual(rc_s, 0, started)
        job_id = started["jobId"]
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))

        rc_can, can = self._run_cli("cancel", job_id)
        self.assertEqual(rc_can, 1, can)
        self.assertFalse(can["ok"])
        self.assertFalse(can["childStopped"])
        self.assertEqual(can["error"], "remote_turn_not_confirmed_stopped")
        self.assertTrue(lock_path.exists())

        # Once daemon marks turn completed, retry cancel confirms stopped & releases lock
        with daemon._lock:
            daemon.turn_status = "completed"
            daemon.thread_status = "idle"
        rc_can2, can2 = self._run_cli("cancel", job_id)
        self.assertEqual(rc_can2, 0, can2)
        self.assertTrue(can2["ok"])
        self.assertTrue(can2["childStopped"])
        self.assertFalse(lock_path.exists())

    # --- P0 #5: PID reuse protection & terminal cancel/takeover safety ---

    def test_p0_5_pid_reuse_protection_and_terminal_cancel_takeover_never_signal(self) -> None:
        # 1. Mismatched start time -> terminate_pid_gracefully MUST NOT call os.kill!
        with (
            mock.patch.object(dc, "is_pid_alive", return_value=True),
            mock.patch.object(dc, "_get_pid_start_time", return_value="utc-v1:Tue Dec 15 10:00:00 2026"),
            mock.patch.object(os, "kill", side_effect=AssertionError("os.kill must not be called on reused PID")),
        ):
            stopped = dc.terminate_pid_gracefully(
                999999, expected_start_time="utc-v1:Mon Dec 14 09:00:00 2026"
            )
            self.assertTrue(stopped)

        # 2. Terminal states (done/failed/blocked/cancelled): cancel does NOT overwrite & does NOT signal
        for term_state in ("done", "failed", "blocked", "cancelled"):
            jid = f"cdx-term-{term_state}"
            dc.atomic_write_json(
                dc.manifest_path_for(self.delegations, jid),
                {
                    "schemaVersion": 1,
                    "jobId": jid,
                    "childThreadId": "01999-term-tid",
                    "childPid": os.getpid(),
                    "supervisorPid": os.getpid(),
                    "repoRoot": str(self.repo),
                    "workDir": str(self.repo),
                    "isWorktree": False,
                    "round": 1,
                    "runId": "r1-term",
                    "state": term_state,
                    "startedAt": dc.now_iso(),
                    "endedAt": dc.now_iso(),
                    "lastEventAt": dc.now_iso(),
                },
            )
            captured: list = []
            args_c = dc.build_parser().parse_args(["cancel", jid])
            with (
                mock.patch.dict(os.environ, self.base_env, clear=False),
                mock.patch.object(dc, "terminate_pid_gracefully", side_effect=AssertionError("must not signal")),
                mock.patch.object(dc, "_emit_json", side_effect=captured.append),
            ):
                rc = dc.cmd_cancel(args_c)
            self.assertEqual(rc, 0)
            self.assertEqual(captured[-1]["state"], term_state)
            self.assertTrue(captured[-1]["alreadyTerminal"])
            self.assertEqual(
                (dc.read_json_file(dc.manifest_path_for(self.delegations, jid)) or {}).get("state"),
                term_state,
            )

        # 3. Terminal takeover does NOT signal stale PID and returns takeoverCommand cleanly
        jid_to = "cdx-term-takeover"
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_to),
            {
                "schemaVersion": 1,
                "jobId": jid_to,
                "childThreadId": "01999-term-takeover-tid",
                "childPid": os.getpid(),
                "supervisorPid": os.getpid(),
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": "r1-to",
                "state": "done",
                "startedAt": dc.now_iso(),
                "endedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        captured_to: list = []
        args_t = dc.build_parser().parse_args(["takeover", jid_to])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "terminate_pid_gracefully", side_effect=AssertionError("must not signal")),
            mock.patch.object(dc, "_interrupt_app_server_if_active", side_effect=AssertionError("must not interrupt")),
            mock.patch.object(dc, "_emit_json", side_effect=captured_to.append),
        ):
            rc_t = dc.cmd_takeover(args_t)
        self.assertEqual(rc_t, 0)
        self.assertTrue(captured_to[-1]["ok"])
        self.assertIn("01999-term-takeover-tid", captured_to[-1]["takeoverCommand"])

    # --- P0 #7: stdio:// exit-42 after turn/completed fails strictly ---

    def test_p0_7_stdio_exit_42_after_turn_completed_fails_strictly(self) -> None:
        for mode_str in ("MODE:EXIT_42_AFTER_COMPLETE", "MODE:EXIT_42_AFTER_COMPLETE DELAY_EXIT"):
            rc_s, started = self._run_cli(
                "start",
                "--repo",
                str(self.repo),
                "--backend",
                "app-server",
                "--prompt",
                mode_str,
                "--start-wait",
                "5",
            )
            self.assertIn(rc_s, (0, 1), started)
            job_id = started["jobId"]
            rc_w, waited = self._run_cli("wait", job_id, "--timeout", "15", "--poll-interval", "0.05")
            self.assertEqual(rc_w, 1, waited)
            self.assertEqual(waited["state"], "failed")
            self.assertIsNone(waited["result"])
            self.assertIn("42", str(waited["manifest"].get("errorSummary")))
            self.assertFalse((Path(started["jobDir"]) / "result.json").exists())

    # --- P0 #8: wait never returns rejected or stale result ---

    def test_p0_8_wait_never_returns_uncommitted_or_mismatched_result(self) -> None:
        jid = "cdx-stale-result-wait"
        jdir = dc.job_dir_for(self.delegations, jid)
        jdir.mkdir(parents=True, exist_ok=True)
        rfile = jdir / "round-1-result.json"
        rfile.write_text(
            json.dumps(
                {
                    "status": "done",
                    "summary": "Stale/rejected result",
                    "files_changed": [],
                    "verification": [],
                    "question_for_parent": None,
                    "options": [],
                    "blocker_reason": None,
                }
            ),
            encoding="utf-8",
        )
        mpath = dc.manifest_path_for(self.delegations, jid)
        # Case 1: state=failed, committedResultRunId=None -> wait MUST return result=None
        dc.atomic_write_json(
            mpath,
            {
                "schemaVersion": 1,
                "jobId": jid,
                "round": 1,
                "runId": "r1-abc",
                "committedResultRunId": None,
                "state": "failed",
                "resultPath": str(rfile),
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "startedAt": dc.now_iso(),
                "endedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        rc1, w1 = self._run_cli("wait", jid, "--timeout", "5")
        self.assertEqual(rc1, 1)
        self.assertIsNone(w1["result"])

        # Case 2: committedResultRunId mismatches runId -> result=None
        dc.update_manifest_locked(
            self.delegations,
            jid,
            lambda d: {**d, "state": "done", "committedResultRunId": "r1-older"},
        )
        rc2, w2 = self._run_cli("wait", jid, "--timeout", "5")
        self.assertEqual((rc2, w2["resultIntegrity"]), (1, "run_mismatch"))
        self.assertIsNone(w2["result"])

        # Case 3: committedResultRunId matches but result.status ("done") != manifest.state ("failed") -> result=None
        dc.update_manifest_locked(
            self.delegations,
            jid,
            lambda d: {**d, "state": "failed", "committedResultRunId": "r1-abc"},
        )
        rc3, w3 = self._run_cli("wait", jid, "--timeout", "5")
        self.assertEqual(rc3, 1)
        self.assertIsNone(w3["result"])

    # --- P0 #9: Per-round control socket & runId/expectedTurnId IPC validation ---

    def test_p0_9_per_round_control_socket_and_stale_run_id_rejected(self) -> None:
        rc_s, started = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--backend",
            "app-server",
            "--prompt",
            "MODE:SLOW_STEER check per-round sock",
            "--start-wait",
            "5",
        )
        self.assertEqual(rc_s, 0, started)
        job_id = started["jobId"]
        run_id = started["runId"]
        sock_path = started["controlSocketPath"]
        self.assertIsNotNone(sock_path)
        # Socket path must be per-round (contains runId or hashed /tmp fallback)
        if not str(sock_path).startswith("/tmp/agy2codex-ctl-"):
            self.assertIn(run_id, str(sock_path))

        try:
            # Direct stale runId IPC MUST be rejected with stale_run_id!
            bad_resp = dc.app_server_backend.send_control_command(
                sock_path,
                {"cmd": "steer", "runId": "r99-wrong", "message": "should fail"},
                timeout=3.0,
            )
            self.assertFalse(bad_resp["ok"])
            self.assertEqual(bad_resp.get("code"), "stale_run_id")

            # Direct stale expectedTurnId IPC MUST be rejected with stale_turn_id!
            bad_turn = dc.app_server_backend.send_control_command(
                sock_path,
                {
                    "cmd": "steer",
                    "runId": run_id,
                    "expectedTurnId": "turn_wrong_999",
                    "message": "should fail",
                },
                timeout=3.0,
            )
            self.assertFalse(bad_turn["ok"])
            self.assertEqual(bad_turn.get("code"), "stale_turn_id")

            # Legitimate CLI steer sends matching runId & expectedTurnId and succeeds!
            rc_st, st = self._run_cli("steer", job_id, "--message", "good steer")
            self.assertEqual(rc_st, 0, st)
            self.assertTrue(st["ok"])
            rc_w, waited = self._run_cli("wait", job_id, "--timeout", "15", "--poll-interval", "0.05")
            self.assertEqual(rc_w, 0, waited)
            self.assertIn("good steer", waited["result"]["summary"])
        finally:
            self._run_cli("cancel", job_id)

    # --- P0 #10: Safe post-spawn failure rollback ---

    def test_p0_10_post_spawn_failure_keeps_lock_and_pre_spawn_rollback_respects_takeover(self) -> None:
        # 1. cmd_start: if post-spawn update_manifest_locked raises, repo lock MUST NOT be released!
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        captured_start: list = []
        args_start = dc.build_parser().parse_args(
            ["start", "--repo", str(self.repo), "--prompt", "hello", "--start-wait", "0.1"]
        )
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "spawn_detached_supervisor", return_value=os.getpid()),
            mock.patch.object(
                dc, "update_manifest_locked", side_effect=OSError("simulated post-spawn disk error")
            ),
            mock.patch.object(dc, "reconcile_manifest_liveness", side_effect=lambda d, j: dc.read_json_file(dc.manifest_path_for(d, j))),
            mock.patch.object(dc, "_emit_json", side_effect=captured_start.append),
        ):
            rc = dc.cmd_start(args_start)
        self.assertEqual(rc, 0)
        self.assertTrue(lock_path.exists())
        lock_path.unlink()

        # 2. cmd_resume: pre-spawn failure AFTER concurrent human_takeover MUST NOT overwrite human_takeover!
        jid = "cdx-resume-rollback-ht"
        mpath = dc.manifest_path_for(self.delegations, jid)
        dc.atomic_write_json(
            mpath,
            {
                "schemaVersion": 1,
                "harness": "agy2codex",
                "backend": "exec",
                "jobId": jid,
                "childThreadId": "01999-rb-tid",
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "mode": "yolo",
                "model": "gpt-6.2-sol",
                "effort": "low",
                "round": 1,
                "runId": "r1-rb",
                "state": "done",
                "startedAt": dc.now_iso(),
                "endedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )

        def _takeover_then_fail_spawn(d_dir: Path, job_id: str, rnum: int, cjson: Path) -> int:
            # Simulate human takeover arriving right before spawn fails!
            dc.update_manifest_locked(
                d_dir, job_id, lambda d: {**d, "state": "human_takeover", "endedAt": dc.now_iso()}
            )
            raise OSError("spawn failed")

        captured_res: list = []
        args_res = dc.build_parser().parse_args(["resume", jid, "--message", "next round"])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "spawn_detached_supervisor", side_effect=_takeover_then_fail_spawn),
            mock.patch.object(dc, "_emit_json", side_effect=captured_res.append),
        ):
            rc_r = dc.cmd_resume(args_res)
        self.assertEqual(rc_r, 1)
        self.assertEqual((dc.read_json_file(mpath) or {}).get("state"), "human_takeover")

    # --- P0 #11: Tri-state disabledPluginIds ---

    def test_p0_11_start_without_disable_plugin_omits_key_in_turn_start(self) -> None:
        rc_s, started = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--backend",
            "app-server",
            "--prompt",
            "MODE:HAPPY omit plugins",
            "--start-wait",
            "5",
        )
        self.assertEqual(rc_s, 0, started)
        self.assertIsNone(started["disabledPluginIds"])
        rc_w, waited = self._run_cli("wait", started["jobId"], "--timeout", "15", "--poll-interval", "0.05")
        self.assertEqual(rc_w, 0, waited)
        turn_starts = [r for r in self._read_rpcs() if r["method"] == "turn/start"]
        self.assertEqual(len(turn_starts), 1)
        self.assertNotIn("disabledPluginIds", turn_starts[0]["params"])

    # --- P0 #14: Abort if manifest missing during resume prep or supervisor startup ---

    def test_p0_14_abort_when_manifest_missing_during_resume_prep_or_supervisor(self) -> None:
        jid = "cdx-missing-manifest-res"
        mpath = dc.manifest_path_for(self.delegations, jid)
        dc.atomic_write_json(
            mpath,
            {
                "schemaVersion": 1,
                "harness": "agy2codex",
                "backend": "exec",
                "jobId": jid,
                "childThreadId": "01999-miss-tid",
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "mode": "yolo",
                "model": "gpt-6.2-sol",
                "effort": "low",
                "round": 1,
                "runId": "r1-miss",
                "state": "done",
                "startedAt": dc.now_iso(),
                "endedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        orig_update = dc.update_manifest_locked

        def _delete_before_prep(d_dir: Path, job_id: str, mutator):
            if job_id == jid and mpath.exists():
                mpath.unlink()
            return orig_update(d_dir, job_id, mutator)

        captured: list = []
        args_r = dc.build_parser().parse_args(["resume", jid, "--message", "go"])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "update_manifest_locked", side_effect=_delete_before_prep),
            mock.patch.object(dc, "spawn_detached_supervisor", side_effect=AssertionError("must not spawn")),
            mock.patch.object(dc, "_emit_json", side_effect=captured.append),
        ):
            rc = dc.cmd_resume(args_r)
        self.assertEqual(rc, 1)
        self.assertEqual(captured[-1]["error"], "job_not_found")
        self.assertFalse(lock_path.exists())
        self.assertFalse((dc.job_dir_for(self.delegations, jid) / "round-2-cmd.json").exists())

        # Supervisor startup (both exec and app-server) MUST abort cleanly if manifest is missing!
        for backend_name in ("exec", "app-server"):
            sup_jid = f"cdx-sup-missing-{backend_name}"
            jdir = dc.job_dir_for(self.delegations, sup_jid)
            jdir.mkdir(parents=True, exist_ok=True)
            dc.acquire_repo_lock(
                self.delegations, str(self.repo), sup_jid, round_num=1, run_id="r1-supmiss"
            )
            cmd_json = jdir / "round-1-cmd.json"
            dc.atomic_write_json(
                cmd_json,
                {
                    "backend": backend_name,
                    "argv": ["/bin/false"],
                    "cwd": str(self.repo),
                    "workDir": str(self.repo),
                    "repoRoot": str(self.repo),
                    "isWorktree": False,
                    "promptFile": str(jdir / "round-1-prompt.md"),
                    "resultFile": str(jdir / "round-1-result.json"),
                    "eventsFile": str(jdir / "round-1-events.jsonl"),
                    "stderrFile": str(jdir / "round-1-stderr.log"),
                    "runId": "r1-supmiss",
                },
            )
            rc_sup = dc.run_supervisor(
                self.delegations, sup_jid, 1, cmd_json, expected_run_id="r1-supmiss"
            )
            self.assertEqual(rc_sup, 1)
            self.assertFalse(lock_path.exists())

    # --- P1 #1: Reject app-server-only flags under exec & blank plugin IDs ---

    def test_p1_1_reject_app_server_flags_under_exec_and_blank_plugin_ids(self) -> None:
        # start under exec rejects --app-server-url and --disable-plugin with exit 2
        rc1, out1 = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--backend",
            "exec",
            "--app-server-url",
            "unix:///tmp/nope.sock",
            "--prompt",
            "hi",
        )
        self.assertEqual(rc1, 2, out1)
        self.assertEqual(out1["error"], "unsupported_option")

        rc2, out2 = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--backend",
            "exec",
            "--disable-plugin",
            "plugin.foo",
            "--prompt",
            "hi",
        )
        self.assertEqual(rc2, 2, out2)
        self.assertEqual(out2["error"], "unsupported_option")

        # start under app-server rejects blank/whitespace --disable-plugin with exit 2 (invalid_arguments)
        for bad_pid in ("", "   "):
            rc_b, out_b = self._run_cli(
                "start",
                "--repo",
                str(self.repo),
                "--backend",
                "app-server",
                "--disable-plugin",
                bad_pid,
                "--prompt",
                "hi",
            )
            self.assertEqual(rc_b, 2, out_b)
            self.assertEqual(out_b["error"], "invalid_arguments")

        # resume under exec rejects --app-server-url, --disable-plugin, --clear-disabled-plugins with exit 2
        jid_exec = "cdx-exec-flags-resume"
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_exec),
            {
                "schemaVersion": 1,
                "backend": "exec",
                "jobId": jid_exec,
                "childThreadId": "01999-exec-tid",
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "round": 1,
                "runId": "r1-ef",
                "state": "done",
                "startedAt": dc.now_iso(),
                "endedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        for bad_flags in (
            ["--app-server-url", "unix:///tmp/a.sock"],
            ["--disable-plugin", "plugin.foo"],
            ["--clear-disabled-plugins"],
        ):
            rc_re, out_re = self._run_cli(
                "resume", jid_exec, "--message", "next", *bad_flags
            )
            self.assertEqual(rc_re, 2, out_re)
            self.assertEqual(out_re["error"], "unsupported_option")

        # resume under app-server rejects blank --disable-plugin with exit 2 (invalid_arguments)
        jid_as = "cdx-as-blank-plugin-resume"
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_as),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "jobId": jid_as,
                "childThreadId": "01999-as-tid",
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "round": 1,
                "runId": "r1-as",
                "state": "done",
                "startedAt": dc.now_iso(),
                "endedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        rc_ab, out_ab = self._run_cli(
            "resume", jid_as, "--message", "next", "--disable-plugin", "   "
        )
        self.assertEqual(rc_ab, 2, out_ab)
        self.assertEqual(out_ab["error"], "invalid_arguments")

    # --- P1 #3: Finite floats, heartbeat no-stall, sleep clamping ---

    def test_p1_3_finite_float_validation_heartbeat_no_stall_and_sleep_clamping(self) -> None:
        jid = "cdx-wait-timing-job"
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid),
            {
                "schemaVersion": 1,
                "backend": "exec",
                "jobId": jid,
                "supervisorPid": os.getpid(),
                "childPid": os.getpid(),
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "round": 1,
                "runId": "r1-tm",
                "state": "running",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )

        # Reject NaN / inf / negative cleanly with exit code 2
        for bad_args in (
            ("wait", jid, "--heartbeat", "nan"),
            ("wait", jid, "--heartbeat", "inf"),
            ("wait", jid, "--heartbeat", "-1"),
            ("wait", jid, "--timeout", "nan"),
            ("wait", jid, "--timeout", "-0.5"),
            ("wait", jid, "--poll-interval", "0"),
            ("wait", jid, "--poll-interval", "inf"),
            ("watch", jid, "--timeout", "inf"),
            ("watch", jid, "--poll-interval", "nan"),
        ):
            rc, out = self._run_cli(*bad_args)
            self.assertEqual(rc, 2, f"args={bad_args} out={out}")
            self.assertEqual(out["error"], "invalid_argument")

        # Heartbeat 1e-20 MUST NOT stall; must respect timeout promptly!
        t0 = time.monotonic()
        rc_hb, out_hb = self._run_cli(
            "wait", jid, "--heartbeat", "1e-20", "--timeout", "0.2", "--poll-interval", "0.05"
        )
        elapsed_hb = time.monotonic() - t0
        self.assertEqual(rc_hb, 124, out_hb)
        self.assertTrue(out_hb["timedOut"])
        self.assertLess(elapsed_hb, 3.0)

        # poll-interval > timeout MUST clamp sleep in wait AND watch!
        t1 = time.monotonic()
        rc_wc, out_wc = self._run_cli(
            "wait", jid, "--timeout", "0.15", "--poll-interval", "60"
        )
        elapsed_wc = time.monotonic() - t1
        self.assertEqual(rc_wc, 124, out_wc)
        self.assertLess(elapsed_wc, 3.0)

        t2 = time.monotonic()
        proc_watch = self._run_cli_raw(
            "watch", jid, "--timeout", "0.15", "--poll-interval", "60"
        )
        elapsed_watch = time.monotonic() - t2
        self.assertEqual(proc_watch.returncode, 124, proc_watch.stderr)
        self.assertLess(elapsed_watch, 3.0)

    # --- P1 #4: Safe text file reading (no raw tracebacks) ---

    def test_p1_4_safe_text_file_reading_no_traceback_on_invalid_utf8(self) -> None:
        bad_file = self.root / "bad-binary.bin"
        bad_file.write_bytes(b"\xff\xfe\x80\x81not-utf8")

        # 1. start --spec
        p_st = self._run_cli_raw("start", "--repo", str(self.repo), "--spec", str(bad_file))
        self.assertNotEqual(p_st.returncode, 0)
        self.assertNotIn("Traceback", p_st.stderr)
        d_st = json.loads(p_st.stdout)
        self.assertFalse(d_st["ok"])
        self.assertEqual(d_st["error"], "invalid_utf8")

        # 2. resume --message-file & --spec
        jid = "cdx-bad-utf8-job"
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "jobId": jid,
                "childThreadId": "01999-utf8-tid",
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "round": 1,
                "runId": "r1-u8",
                "state": "done",
                "startedAt": dc.now_iso(),
                "endedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        for flag in ("--message-file", "--spec"):
            p_r = self._run_cli_raw("resume", jid, flag, str(bad_file))
            self.assertNotEqual(p_r.returncode, 0)
            self.assertNotIn("Traceback", p_r.stderr)
            d_r = json.loads(p_r.stdout)
            self.assertFalse(d_r["ok"])
            self.assertEqual(d_r["error"], "invalid_utf8")

            p_s = self._run_cli_raw("steer", jid, flag, str(bad_file))
            self.assertNotEqual(p_s.returncode, 0)
            self.assertNotIn("Traceback", p_s.stderr)
            d_s = json.loads(p_s.stdout)
            self.assertFalse(d_s["ok"])
            self.assertEqual(d_s["error"], "invalid_utf8")


class _R2MockUnixDaemon(_MockUnixAppServerDaemon):
    """Extended mock AF_UNIX daemon for Codex Review R2 fault injection tests."""

    def __init__(self, sock_path: Path) -> None:
        super().__init__(sock_path)
        self.drop_on_turn_start = False
        self.malformed_turn_completed = False
        self.turn_start_calls = 0
        self.turns: list = []
        self.on_turn_start_hook = None

    def _dispatch(self, conn: socket.socket, req: dict) -> None:
        req_id = req.get("id")
        method = req.get("method")
        if method == "thread/read":
            with self._lock:
                self.thread_read_calls += 1
                tst = self.thread_status
                tid = self.thread_id
                turns = (
                    list(self.turns)
                    if self.turns
                    else [{"id": self.turn_id, "status": self.turn_status, "items": []}]
                )
            self._send(
                conn,
                {
                    "id": req_id,
                    "result": {
                        "thread": {
                            "id": tid,
                            "status": (
                                {"type": tst, "activeFlags": []}
                                if tst == "active"
                                else {"type": tst}
                            ),
                            "turns": turns,
                        }
                    },
                },
            )
            return
        if method == "turn/start":
            with self._lock:
                self.turn_start_calls += 1
                drop = self.drop_on_turn_start
                malformed = self.malformed_turn_completed
                tid = self.thread_id
                turn_id = self.turn_id
                hook = self.on_turn_start_hook
                self.turn_status = "inProgress"
                self.thread_status = "active"
            if hook is not None:
                hook()
            if drop:
                # Accept turn/start remotely, then drop connection BEFORE replying!
                try:
                    conn.close()
                except OSError:
                    pass
                return
            self._send(
                conn,
                {
                    "id": req_id,
                    "result": {"turn": {"id": turn_id, "items": [], "status": "inProgress"}},
                },
            )
            if malformed:
                self._send(conn, {"method": "turn/completed", "params": {}})
                return
            self._send(
                conn,
                {
                    "method": "turn/started",
                    "params": {
                        "threadId": tid,
                        "turn": {"id": turn_id, "items": [], "status": "inProgress"},
                    },
                },
            )
            return
        super()._dispatch(conn, req)


class TestReviewR2CLIFixes(unittest.TestCase):
    """Comprehensive regression tests for all 11 Codex Review R2 CLI findings."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.delegations = self.root / "delegations"
        self.delegations.mkdir()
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
                            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                        },
                        {
                            "slug": "gpt-6.2-sol",
                            "display_name": "GPT-6.2-Sol",
                            "visibility": "list",
                            "priority": 2,
                            "default_reasoning_level": "low",
                            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.repo = _make_git_repo(self.root / "repo")
        self.mock_codex = _write_executable(self.root / "dual-mock-codex", DUAL_MOCK_CODEX_SCRIPT)
        self.base_env = os.environ.copy()
        for k in list(self.base_env.keys()):
            if k.startswith("AGY2CODEX_") or k.startswith("DELEGATE_CODEX_"):
                self.base_env.pop(k, None)
        self.base_env.update(
            {
                "CODEX_BIN": str(self.mock_codex),
                "CODEX_HOME": str(self.codex_home),
                "AGY2CODEX_DIR": str(self.delegations),
                "ANTIGRAVITY_CONVERSATION_ID": "agy-conv-r2",
                "ANTIGRAVITY_ROOT_CONVERSATION_ID": "agy-root-r2",
            }
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_cli(self, *args: str, env_override: Optional[dict] = None) -> Tuple[int, dict]:
        env = dict(self.base_env)
        if env_override:
            env.update(env_override)
        proc = subprocess.run(
            [sys.executable, str(SRC_DIR / "agy2codex.py"), *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        data = json.loads(proc.stdout) if proc.stdout.strip() else {}
        return proc.returncode, data

    def _make_app_server_cmd_spec(
        self,
        job_id: str,
        *,
        round_num: int,
        run_id: str,
        listen_url: str,
        work_dir: Optional[str] = None,
        is_worktree: bool = False,
        managed_worktree: bool = False,
        resume_thread_id: Optional[str] = None,
    ) -> dict:
        jdir = dc.job_dir_for(self.delegations, job_id)
        jdir.mkdir(parents=True, exist_ok=True)
        prompt_file = jdir / f"round-{round_num}-prompt.md"
        prompt_file.write_text("do work\n", encoding="utf-8")
        schema_path = dc._ensure_schema_in_job_dir(jdir)
        wd = work_dir or str(self.repo)
        return {
            "backend": "app-server",
            "argv": [],
            "codexBin": str(self.mock_codex),
            "appServerUrl": listen_url,
            "disabledPluginIds": None,
            "cwd": wd,
            "workDir": wd,
            "model": None,
            "effort": None,
            "serviceTier": None,
            "mode": "yolo",
            "promptFile": str(prompt_file),
            "resultFile": str(jdir / f"round-{round_num}-result.json"),
            "eventsFile": str(jdir / f"round-{round_num}-events.jsonl"),
            "streamFile": str(jdir / "stream.jsonl"),
            "stderrFile": str(jdir / f"round-{round_num}-stderr.log"),
            "schemaFile": str(schema_path),
            "timingsFile": str(jdir / f"round-{round_num}-timings.json"),
            "images": [],
            "resumeThreadId": resume_thread_id,
            "repoRoot": str(self.repo),
            "isWorktree": is_worktree,
            "managedWorktree": managed_worktree,
            "isResume": bool(resume_thread_id),
            "round": round_num,
            "runId": run_id,
        }

    # --- R2 P0 #1: Persist pending remote turn BEFORE turn/start; lost response & protocol_error keep lock ---

    def test_r2_p0_1_pending_remote_turn_persisted_before_turn_start_and_keeps_lock(self) -> None:
        sock_tmp = tempfile.TemporaryDirectory(prefix="a2c-r2p1-")
        self.addCleanup(sock_tmp.cleanup)
        sock_path = Path(sock_tmp.name) / "d.sock"
        daemon = _R2MockUnixDaemon(sock_path)
        daemon.drop_on_turn_start = True
        unix_url = daemon.start()
        self.addCleanup(daemon.stop)

        job_id = f"cdx-r2-p01-drop-{uuid.uuid4().hex[:8]}"
        run_id = "r1-drop01"
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        dc.acquire_repo_lock(
            self.delegations,
            str(self.repo),
            job_id,
            round_num=1,
            run_id=run_id,
            backend="app-server",
            app_server_url=unix_url,
        )
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, job_id),
            {
                "schemaVersion": 1,
                "harness": "agy2codex",
                "backend": "app-server",
                "appServerUrl": unix_url,
                "jobId": job_id,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": run_id,
                "state": "starting",
                "activeTurnId": None,
                "lastTurnId": "stale-prior-turn",
                "lastTurnRunId": "r0-stale",
                "remoteTurnConfirmedTerminal": None,
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        # Snapshot manifest & lock AT THE EXACT MOMENT daemon receives turn/start!
        snaps: dict = {}

        def _capture_on_turn_start() -> None:
            snaps["manifest"] = dc.read_json_file(dc.manifest_path_for(self.delegations, job_id))
            snaps["lock"] = dc.read_json_file(lock_path)["writer"]

        daemon.on_turn_start_hook = _capture_on_turn_start
        cmd_spec = self._make_app_server_cmd_spec(
            job_id, round_num=1, run_id=run_id, listen_url=unix_url
        )
        dc._run_app_server_supervisor(
            self.delegations, job_id, 1, cmd_spec, expected_run_id=run_id
        )

        # Before turn/start reached daemon, manifest & repo lock MUST already record pending remote turn
        self.assertEqual(snaps["manifest"]["childThreadId"], daemon.thread_id)
        self.assertIsNone(snaps["manifest"]["activeTurnId"])
        self.assertIsNone(snaps["manifest"]["lastTurnId"])
        self.assertIsNone(snaps["manifest"]["lastTurnRunId"])
        self.assertIs(snaps["manifest"]["remoteTurnConfirmedTerminal"], False)
        self.assertEqual(snaps["lock"]["childThreadId"], daemon.thread_id)
        self.assertIs(snaps["lock"]["remoteTurnConfirmedTerminal"], False)

        # Because turn/start response was lost while thread is active, manifest MUST stay unconfirmed & lock HELD!
        m_after = dc.read_json_file(dc.manifest_path_for(self.delegations, job_id)) or {}
        self.assertEqual(m_after["state"], "failed")
        self.assertIs(m_after["remoteTurnConfirmedTerminal"], False)
        self.assertTrue(lock_path.exists())
        lk_after = dc.read_json_file(lock_path)["writer"] or {}
        self.assertIs(lk_after["remoteTurnConfirmedTerminal"], False)
        self.assertTrue(dc._is_lock_holder_alive(self.delegations, lk_after))

        # (b) If manifest fence/lock persistence fails in on_turn_submitting, turn/start MUST NEVER be sent!
        daemon.on_turn_start_hook = None
        daemon.turn_start_calls = 0
        daemon.drop_on_turn_start = False
        dc.release_repo_lock(self.delegations, str(self.repo), job_id)
        job_id_abort = f"cdx-r2-p01-abort-{uuid.uuid4().hex[:8]}"
        run_id_abort = "r1-abort01"
        dc.acquire_repo_lock(
            self.delegations,
            str(self.repo),
            job_id_abort,
            round_num=1,
            run_id=run_id_abort,
            backend="app-server",
            app_server_url=unix_url,
        )
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, job_id_abort),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "appServerUrl": unix_url,
                "jobId": job_id_abort,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": run_id_abort,
                "state": "starting",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        orig_update_lock = dc.update_repo_lock_pids
        call_n = {"n": 0}

        def _fail_second_lock_update(*args, **kwargs):
            call_n["n"] += 1
            if kwargs.get("clear_turn_ids"):
                return False
            return orig_update_lock(*args, **kwargs)

        cmd_spec_abort = self._make_app_server_cmd_spec(
            job_id_abort, round_num=1, run_id=run_id_abort, listen_url=unix_url
        )
        with mock.patch.object(dc, "update_repo_lock_pids", side_effect=_fail_second_lock_update):
            dc._run_app_server_supervisor(
                self.delegations, job_id_abort, 1, cmd_spec_abort, expected_run_id=run_id_abort
            )
        self.assertEqual(daemon.turn_start_calls, 0, "turn/start must NEVER be sent when persistence fails")

        # (c) Malformed turn/completed ({}) => protocol_error=True, turn_confirmed_terminal=False => lock MUST stay held!
        dc.release_repo_lock(self.delegations, str(self.repo), job_id_abort)
        daemon.malformed_turn_completed = True
        job_id_proto = f"cdx-r2-p01-proto-{uuid.uuid4().hex[:8]}"
        run_id_proto = "r1-proto01"
        dc.acquire_repo_lock(
            self.delegations,
            str(self.repo),
            job_id_proto,
            round_num=1,
            run_id=run_id_proto,
            backend="app-server",
            app_server_url=unix_url,
        )
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, job_id_proto),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "appServerUrl": unix_url,
                "jobId": job_id_proto,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": run_id_proto,
                "state": "starting",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        cmd_spec_proto = self._make_app_server_cmd_spec(
            job_id_proto, round_num=1, run_id=run_id_proto, listen_url=unix_url
        )
        dc._run_app_server_supervisor(
            self.delegations, job_id_proto, 1, cmd_spec_proto, expected_run_id=run_id_proto
        )
        m_proto = dc.read_json_file(dc.manifest_path_for(self.delegations, job_id_proto)) or {}
        self.assertEqual(m_proto["state"], "failed")
        self.assertIs(m_proto["remoteTurnConfirmedTerminal"], False)
        self.assertTrue(lock_path.exists())

    # --- R2 P0 #2: Round 1's lastTurnId must NEVER prove Round 2 stopped ---

    def test_r2_p0_2_round1_last_turn_id_never_proves_round2_stopped(self) -> None:
        sock_tmp = tempfile.TemporaryDirectory(prefix="a2c-r2p2-")
        self.addCleanup(sock_tmp.cleanup)
        sock_path = Path(sock_tmp.name) / "r2.sock"
        daemon = _R2MockUnixDaemon(sock_path)
        # Round 1 turn is completed, Round 2 turn is STILL inProgress!
        daemon.thread_status = "active"
        daemon.turns = [
            {"id": "turn_round_1", "status": "completed", "items": []},
            {"id": "turn_round_2", "status": "inProgress", "items": []},
        ]
        unix_url = daemon.start()
        self.addCleanup(daemon.stop)

        # (a) cmd_resume._prep_resume MUST clear activeTurnId, lastTurnId, lastTurnRunId, remoteTurnConfirmedTerminal
        jid_prep = "cdx-r2-p02-prep"
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_prep),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "appServerUrl": unix_url,
                "jobId": jid_prep,
                "childThreadId": daemon.thread_id,
                "activeTurnId": "turn_round_1",
                "lastTurnId": "turn_round_1",
                "lastTurnRunId": "r1-prev",
                "remoteTurnConfirmedTerminal": True,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": "r1-prev",
                "state": "need_parent_input",
                "startedAt": dc.now_iso(),
                "endedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        captured_prep: dict = {}

        def _spy_spawn(*_args, **_kwargs):
            captured_prep.update(
                dc.read_json_file(dc.manifest_path_for(self.delegations, jid_prep)) or {}
            )
            raise RuntimeError("stop after prep")

        args_r = dc.build_parser().parse_args(["resume", jid_prep, "--message", "go round 2"])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "spawn_detached_supervisor", side_effect=_spy_spawn),
            mock.patch.object(dc, "_emit_json"),
        ):
            dc.cmd_resume(args_r)
        self.assertIsNone(captured_prep.get("activeTurnId"))
        self.assertIsNone(captured_prep.get("lastTurnId"))
        self.assertIsNone(captured_prep.get("lastTurnRunId"))
        self.assertIsNone(captured_prep.get("remoteTurnConfirmedTerminal"))

        # (b) Even if a manifest/lock still carries stale lastTurnId from r1 under r2,
        # _current_run_turn_id MUST return None and probe MUST block unlock, takeover, and resume!
        jid = "cdx-r2-p02-stale-turn"
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        dc.acquire_repo_lock(
            self.delegations,
            str(self.repo),
            jid,
            owner_pid=99999999,
            round_num=2,
            run_id="r2-curr",
            backend="app-server",
            app_server_url=unix_url,
            child_thread_id=daemon.thread_id,
        )
        dc.update_repo_lock_pids(
            self.delegations,
            str(self.repo),
            jid,
            expected_round=2,
            expected_run_id="r2-curr",
            last_turn_id="turn_round_1",
            last_turn_run_id="r1-old",
            remote_turn_confirmed_terminal=False,
        )
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "appServerUrl": unix_url,
                "jobId": jid,
                "childThreadId": daemon.thread_id,
                "activeTurnId": None,
                "lastTurnId": "turn_round_1",
                "lastTurnRunId": "r1-old",
                "remoteTurnConfirmedTerminal": False,
                "supervisorPid": 99999999,
                "supervisorPidStartTime": "Mon Jan 01 00:00:00 2020",
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 2,
                "runId": "r2-curr",
                "state": "running",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        m_snap = dc.read_json_file(dc.manifest_path_for(self.delegations, jid))
        self.assertIsNone(dc._current_run_turn_id(m_snap))

        # Reconcile MUST keep remoteTurnConfirmedTerminal=False and MUST NOT release repo lock!
        reconciled = dc.reconcile_manifest_liveness(self.delegations, jid)
        assert reconciled is not None
        self.assertEqual(reconciled["state"], "failed")
        self.assertIs(reconciled["remoteTurnConfirmedTerminal"], False)
        self.assertTrue(lock_path.exists())
        self.assertTrue(dc._is_lock_holder_alive(self.delegations, dc.read_json_file(lock_path)["writer"] or {}))

        # takeover --exec and resume MUST BOTH refuse!
        rc_to, out_to = self._run_cli("takeover", jid, "--exec")
        self.assertEqual(rc_to, 1, out_to)
        self.assertEqual(out_to["error"], "remote_turn_not_confirmed_stopped")
        self.assertTrue(lock_path.exists())

        rc_res, out_res = self._run_cli("resume", jid, "--force", "--message", "blocked")
        self.assertEqual(rc_res, 1, out_res)
        self.assertEqual(out_res["error"], "remote_turn_not_confirmed_stopped")

    # --- R2 P0 #5: Per-run stopPendingRunId blocks retry bypass on cancel/takeover/resume ---

    def test_r2_p0_5_stop_pending_run_id_blocks_retry_bypass(self) -> None:
        jid = "cdx-r2-p05-stop-pending"
        run_id = "r1-stoppend"
        my_pid = os.getpid()
        my_start = dc._get_pid_start_time(my_pid)
        dc.acquire_repo_lock(
            self.delegations,
            str(self.repo),
            jid,
            owner_pid=my_pid,
            round_num=1,
            run_id=run_id,
        )
        dc.update_repo_lock_pids(
            self.delegations,
            str(self.repo),
            jid,
            child_pid=my_pid,
            child_pid_start_time=my_start,
            expected_round=1,
            expected_run_id=run_id,
        )
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid),
            {
                "schemaVersion": 1,
                "backend": "exec",
                "jobId": jid,
                "childThreadId": "01999-r2-p05-tid",
                "childPid": my_pid,
                "childPidStartTime": my_start,
                "supervisorPid": None,
                "supervisorPidStartTime": None,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": run_id,
                "state": "running",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))

        # 1. First cancel fails to stop child -> persists stopPending=True & stopPendingRunId=run_id
        c1: list = []
        args_c = dc.build_parser().parse_args(["cancel", jid])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "terminate_pid_gracefully", return_value=False),
            mock.patch.object(dc, "_emit_json", side_effect=c1.append),
        ):
            rc1 = dc.cmd_cancel(args_c)
        self.assertEqual(rc1, 1)
        self.assertFalse(c1[-1]["childStopped"])
        self.assertTrue(lock_path.exists())
        m1 = dc.read_json_file(dc.manifest_path_for(self.delegations, jid)) or {}
        self.assertEqual(m1["state"], "cancelled")
        self.assertIs(m1["stopPending"], True)
        self.assertEqual(m1["stopPendingRunId"], run_id)

        # 2. Retry cancel MUST re-verify and MUST NOT report childStopped=True while still alive!
        c2: list = []
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "terminate_pid_gracefully", return_value=False) as m_term,
            mock.patch.object(dc, "_emit_json", side_effect=c2.append),
        ):
            rc2 = dc.cmd_cancel(args_c)
        self.assertEqual(rc2, 1)
        self.assertTrue(m_term.called)
        self.assertFalse(c2[-1]["childStopped"])
        self.assertTrue(lock_path.exists())

        # 3. Retry takeover --exec MUST refuse and NOT call os.execvpe!
        to1: list = []
        args_to = dc.build_parser().parse_args(["takeover", jid, "--exec"])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "terminate_pid_gracefully", return_value=False),
            mock.patch.object(os, "execvpe", side_effect=AssertionError("must not exec")),
            mock.patch.object(dc, "_emit_json", side_effect=to1.append),
        ):
            rc_to1 = dc.cmd_takeover(args_to)
        self.assertEqual(rc_to1, 1)
        self.assertFalse(to1[-1]["childStopped"])
        self.assertTrue(lock_path.exists())

        # 4. Resume MUST ALSO refuse while stopPending is unconfirmed and process is alive!
        res1: list = []
        args_res = dc.build_parser().parse_args(["resume", jid, "--force", "--message", "next"])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "_emit_json", side_effect=res1.append),
        ):
            rc_res1 = dc.cmd_resume(args_res)
        self.assertEqual(rc_res1, 1)
        self.assertEqual(res1[-1]["error"], "stop_pending_unconfirmed")

        # 5. Once process exit IS confirmed, retry takeover clears stopPending and releases lock!
        to2: list = []
        args_to_noexec = dc.build_parser().parse_args(["takeover", jid])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "terminate_pid_gracefully", return_value=True),
            mock.patch.object(dc, "_emit_json", side_effect=to2.append),
        ):
            rc_to2 = dc.cmd_takeover(args_to_noexec)
        self.assertEqual(rc_to2, 0)
        self.assertTrue(to2[-1]["childStopped"])
        state = dc.read_json_file(lock_path)
        self.assertIsNone(state["writer"])
        self.assertEqual(state["takeover"]["kind"], "manual")
        m_final = dc.read_json_file(dc.manifest_path_for(self.delegations, jid)) or {}
        self.assertIs(m_final.get("stopPending"), False)
        self.assertIsNone(m_final.get("stopPendingRunId"))

    # --- R2 P0 #6: Three-state process identity (same / gone_or_reused / unknown) ---

    def test_r2_p0_6_three_state_process_identity_unknown_never_signals_or_unlocks(self) -> None:
        # 1. Direct _inspect_process_identity coverage for all 3 states
        self.assertEqual(dc._inspect_process_identity(99999999, "Mon Jan 01 00:00:00 2020"), "gone_or_reused")
        self.assertEqual(dc._inspect_process_identity(None, "Mon Jan 01 00:00:00 2020"), "gone_or_reused")

        with (
            mock.patch.object(dc, "is_pid_alive", return_value=True),
            mock.patch.object(dc, "_get_pid_start_time", return_value="utc-v1:Tue Dec 15 10:00:00 2026"),
        ):
            self.assertEqual(dc._inspect_process_identity(12345, "utc-v1:Tue Dec 15 10:00:00 2026"), "same")
            self.assertEqual(dc._inspect_process_identity(12345, "utc-v1:Mon Dec 14 09:00:00 2026"), "gone_or_reused")
            # Missing/empty/legacy-unversioned expected_start_time on a live PID MUST be 'unknown', NEVER 'same' or 'gone_or_reused'!
            self.assertEqual(dc._inspect_process_identity(12345, None), "unknown")
            self.assertEqual(dc._inspect_process_identity(12345, ""), "unknown")
            self.assertEqual(dc._inspect_process_identity(12345, "Tue Dec 15 10:00:00 2026"), "unknown")

        # ps failure/timeout (_get_pid_start_time -> None) on a live PID MUST be 'unknown'!
        with (
            mock.patch.object(dc, "is_pid_alive", return_value=True),
            mock.patch.object(dc, "_get_pid_start_time", return_value=None),
            mock.patch.object(os, "kill", side_effect=AssertionError("os.kill must NOT be called when identity is unknown")),
        ):
            self.assertEqual(dc._inspect_process_identity(12345, "utc-v1:Tue Dec 15 10:00:00 2026"), "unknown")
            # terminate_pid_gracefully MUST NOT signal and MUST return False!
            self.assertFalse(
                dc.terminate_pid_gracefully(12345, expected_start_time="utc-v1:Tue Dec 15 10:00:00 2026")
            )
            self.assertFalse(dc.terminate_pid_gracefully(12345, expected_start_time=None))

        # 2. End-to-end cancel & takeover --exec when ps times out: no signal, childStopped=False, lock KEPT!
        jid = "cdx-r2-p06-unknown"
        run_id = "r1-unk01"
        fake_pid = 424242
        dc.acquire_repo_lock(
            self.delegations, str(self.repo), jid, owner_pid=fake_pid, round_num=1, run_id=run_id
        )
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid),
            {
                "schemaVersion": 1,
                "backend": "exec",
                "jobId": jid,
                "childThreadId": "01999-r2-p06-tid",
                "childPid": fake_pid,
                "childPidStartTime": "Tue Dec 15 10:00:00 2026",
                "supervisorPid": None,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": run_id,
                "state": "running",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        out_to: list = []
        args_to = dc.build_parser().parse_args(["takeover", jid, "--exec"])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "is_pid_alive", return_value=True),
            mock.patch.object(dc, "_get_pid_start_time", return_value=None),
            mock.patch.object(os, "kill", side_effect=AssertionError("must not kill unknown PID")),
            mock.patch.object(os, "execvpe", side_effect=AssertionError("must not exec when unknown")),
            mock.patch.object(dc, "_emit_json", side_effect=out_to.append),
        ):
            rc_to = dc.cmd_takeover(args_to)
            lock_still_alive = dc._is_lock_holder_alive(
                self.delegations, dc.read_json_file(lock_path)["writer"] or {}
            )
        self.assertEqual(rc_to, 1)
        self.assertFalse(out_to[-1]["childStopped"])
        self.assertTrue(lock_path.exists())
        self.assertTrue(lock_still_alive)

    # --- R2 P0 #7: Slow-start launcher protection & pre-spawn lock ownership check ---

    def test_r2_p0_7_slow_start_launcher_protection_and_pre_spawn_lock_check(self) -> None:
        # 1. Slow-starting job (>2s old) with live launcherPid MUST NOT be marked failed or lose lock!
        jid = "cdx-r2-p07-slow"
        run_id = "r1-slow01"
        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime(
            "%Y-%m-%dT%H:%M:%S.%f"
        )[:-3] + "Z"
        my_pid = os.getpid()
        my_start = dc._get_pid_start_time(my_pid)
        dc.acquire_repo_lock(
            self.delegations, str(self.repo), jid, owner_pid=my_pid, round_num=1, run_id=run_id
        )
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid),
            {
                "schemaVersion": 1,
                "backend": "exec",
                "jobId": jid,
                "childPid": None,
                "supervisorPid": None,
                "launcherPid": my_pid,
                "launcherPidStartTime": my_start,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": run_id,
                "state": "starting",
                "startedAt": old_ts,
                "lastEventAt": old_ts,
            },
        )
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        rec = dc.reconcile_manifest_liveness(self.delegations, jid, startup_grace_seconds=2.0)
        assert rec is not None
        self.assertEqual(rec["state"], "starting")
        self.assertTrue(lock_path.exists())
        self.assertTrue(dc._is_lock_holder_alive(self.delegations, dc.read_json_file(lock_path)["writer"] or {}))

        # 2. Pre-spawn repo lock & active-state check in BOTH exec AND app-server supervisors!
        # Give repo lock to ANOTHER job ("other-job") and verify late supervisors abort BEFORE spawning!
        dc.release_repo_lock(self.delegations, str(self.repo), jid)
        dc.acquire_repo_lock(
            self.delegations, str(self.repo), "other-job", owner_pid=my_pid, round_num=1, run_id="r1-other"
        )

        # (a) exec supervisor MUST NOT spawn child when repo lock is owned by other-job
        jdir = dc.job_dir_for(self.delegations, jid)
        jdir.mkdir(parents=True, exist_ok=True)
        prompt_f = jdir / "round-1-prompt.md"
        prompt_f.write_text("hi\n", encoding="utf-8")
        spawn_marker = jdir / "should-not-exist.marker"
        spawn_script = _write_executable(
            self.root / "exec-marker-script",
            f"#!/bin/sh\ntouch {str(spawn_marker)!r}\n",
        )
        cmd_exec_path = jdir / "round-1-cmd.json"
        dc.atomic_write_json(
            cmd_exec_path,
            {
                "backend": "exec",
                "argv": [str(spawn_script)],
                "cwd": str(self.repo),
                "promptFile": str(prompt_f),
                "resultFile": str(jdir / "round-1-result.json"),
                "eventsFile": str(jdir / "round-1-events.jsonl"),
                "stderrFile": str(jdir / "round-1-stderr.log"),
                "repoRoot": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": run_id,
            },
        )
        rc_exec = dc.run_supervisor(self.delegations, jid, 1, cmd_exec_path, expected_run_id=run_id)
        self.assertEqual(rc_exec, 1)
        self.assertFalse(spawn_marker.exists(), "exec supervisor must not spawn after losing lock")
        self.assertEqual((dc.read_json_file(lock_path)["writer"] or {}).get("jobId"), "other-job")

        # (b) app-server supervisor MUST NOT call run_app_server_round when repo lock is owned by other-job
        jid_as = "cdx-r2-p07-as"
        run_id_as = "r1-slowas"
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_as),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "jobId": jid_as,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": run_id_as,
                "state": "starting",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        cmd_as = self._make_app_server_cmd_spec(
            jid_as, round_num=1, run_id=run_id_as, listen_url="stdio://"
        )
        with mock.patch.object(
            dc.app_server_backend,
            "run_app_server_round",
            side_effect=AssertionError("app-server supervisor must not spawn after losing lock"),
        ):
            rc_as = dc._run_app_server_supervisor(
                self.delegations, jid_as, 1, cmd_as, expected_run_id=run_id_as
            )
        self.assertEqual(rc_as, 1)
        self.assertEqual((dc.read_json_file(lock_path)["writer"] or {}).get("jobId"), "other-job")

    # --- R2 P0 #8: Stale probe MUST NEVER release a newer round's lock ---

    def test_r2_p0_8_stale_probe_never_releases_newer_rounds_lock(self) -> None:
        jid = "cdx-r2-p08-stale-probe"
        unix_url = "unix:///tmp/nonexistent-r2-p08.sock"
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        dc.acquire_repo_lock(
            self.delegations,
            str(self.repo),
            jid,
            owner_pid=99999999,
            round_num=1,
            run_id="r1-old",
            backend="app-server",
            app_server_url=unix_url,
            child_thread_id="tid-1",
        )
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "appServerUrl": unix_url,
                "jobId": jid,
                "childThreadId": "tid-1",
                "activeTurnId": "turn-1",
                "lastTurnId": "turn-1",
                "lastTurnRunId": "r1-old",
                "supervisorPid": 99999999,
                "supervisorPidStartTime": "Mon Jan 01 00:00:00 2020",
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": "r1-old",
                "state": "running",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )

        # Simulate concurrent round 2 advancing & failing with unconfirmed remote turn DURING round 1's probe!
        def _probe_and_advance_to_r2(*_args, **_kwargs):
            dc.atomic_write_json(
                dc.manifest_path_for(self.delegations, jid),
                {
                    "schemaVersion": 1,
                    "backend": "app-server",
                    "appServerUrl": unix_url,
                    "jobId": jid,
                    "childThreadId": "tid-1",
                    "activeTurnId": "turn-2",
                    "lastTurnId": "turn-2",
                    "lastTurnRunId": "r2-new",
                    "remoteTurnConfirmedTerminal": False,
                    "supervisorPid": 99999998,
                    "supervisorPidStartTime": "Mon Jan 01 00:00:00 2020",
                    "repoRoot": str(self.repo),
                    "workDir": str(self.repo),
                    "isWorktree": False,
                    "round": 2,
                    "runId": "r2-new",
                    "state": "failed",
                    "startedAt": dc.now_iso(),
                    "endedAt": dc.now_iso(),
                    "lastEventAt": dc.now_iso(),
                },
            )
            dc.atomic_write_json(
                lock_path,
                {
                    "jobId": jid,
                    "round": 2,
                    "runId": "r2-new",
                    "repoRoot": os.path.realpath(str(self.repo)),
                    "backend": "app-server",
                    "appServerUrl": unix_url,
                    "childThreadId": "tid-1",
                    "activeTurnId": "turn-2",
                    "lastTurnId": "turn-2",
                    "lastTurnRunId": "r2-new",
                    "remoteTurnConfirmedTerminal": False,
                },
            )
            # Round 1's stale probe claims round 1 is terminal!
            return {"ok": True, "reachable": True, "terminal": True, "active": False}

        with mock.patch.object(
            dc.app_server_backend, "probe_unix_turn_status", side_effect=_probe_and_advance_to_r2
        ):
            dc.reconcile_manifest_liveness(self.delegations, jid)

        # Round 2's lock MUST still exist and Round 2's manifest MUST remain untouched!
        self.assertTrue(lock_path.exists())
        lk = dc.read_json_file(lock_path) or {}
        self.assertEqual(lk.get("round"), 2)
        self.assertEqual(lk.get("runId"), "r2-new")
        m_after = dc.read_json_file(dc.manifest_path_for(self.delegations, jid)) or {}
        self.assertEqual(m_after.get("round"), 2)
        self.assertEqual(m_after.get("runId"), "r2-new")
        self.assertIs(m_after.get("remoteTurnConfirmedTerminal"), False)

    # --- R2 P0 #9: Managed worktree integrity on resume, takeover & supervisor (no metadata overwrite) ---

    def test_r2_p0_9_managed_worktree_integrity_and_no_metadata_overwrite(self) -> None:
        jid = "cdx-r2-p09-wt"
        wt_path = dc.app_server_backend.create_managed_worktree(
            self.repo, self.delegations, jid
        )
        tid = "01999999-r2-p09-wt-tid"
        # Create fake rollout JSONL pointing at main repo to test sync_session_workdir refusal
        sess_dir = self.codex_home / "sessions" / "2026" / "12" / "15"
        sess_dir.mkdir(parents=True)
        (sess_dir / f"rollout-{tid}.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {"id": tid, "cwd": str(self.repo)}}) + "\n",
            encoding="utf-8",
        )
        manifest = {
            "schemaVersion": 1,
            "backend": "app-server",
            "jobId": jid,
            "childThreadId": tid,
            "repoRoot": str(self.repo),
            "workDir": str(wt_path),
            "isWorktree": True,
            "managedWorktree": True,
            "round": 1,
            "runId": "r1-wt01",
            "state": "done",
            "startedAt": dc.now_iso(),
            "endedAt": dc.now_iso(),
            "lastEventAt": dc.now_iso(),
        }
        dc.atomic_write_json(dc.manifest_path_for(self.delegations, jid), manifest)

        # 1. sync_session_workdir MUST NOT overwrite workDir when managedWorktree=True!
        with mock.patch.dict(os.environ, self.base_env, clear=False):
            synced = dc.sync_session_workdir(self.delegations, jid, manifest)
        self.assertEqual(synced["workDir"], str(wt_path))
        self.assertEqual(
            (dc.read_json_file(dc.manifest_path_for(self.delegations, jid)) or {})["workDir"],
            str(wt_path),
        )

        # 2. Swap managed worktree directory with a symlink pointing to the main repo!
        shutil.rmtree(str(wt_path))
        os.symlink(str(self.repo), str(wt_path))

        # resume MUST abort with invalid_managed_worktree and non-zero exit
        rc_res, out_res = self._run_cli("resume", jid, "--message", "try bypass")
        self.assertEqual(rc_res, 1, out_res)
        self.assertEqual(out_res["error"], "invalid_managed_worktree")

        # takeover AND takeover --exec MUST abort with invalid_managed_worktree (never chdir/exec!)
        rc_to, out_to = self._run_cli("takeover", jid)
        self.assertEqual(rc_to, 1, out_to)
        self.assertEqual(out_to["error"], "invalid_managed_worktree")

        rc_to_ex, out_to_ex = self._run_cli("takeover", jid, "--exec")
        self.assertEqual(rc_to_ex, 1, out_to_ex)
        self.assertEqual(out_to_ex["error"], "invalid_managed_worktree")

        # app-server supervisor MUST abort before spawning when managed worktree is tampered
        dc.update_manifest_locked(
            self.delegations, jid, lambda d: {**d, "state": "starting"}
        )
        cmd_as = self._make_app_server_cmd_spec(
            jid,
            round_num=1,
            run_id="r1-wt01",
            listen_url="stdio://",
            work_dir=str(wt_path),
            is_worktree=True,
            managed_worktree=True,
        )
        with mock.patch.object(
            dc.app_server_backend,
            "run_app_server_round",
            side_effect=AssertionError("must not spawn with tampered managed worktree"),
        ):
            rc_sup = dc._run_app_server_supervisor(
                self.delegations, jid, 1, cmd_as, expected_run_id="r1-wt01"
            )
        self.assertEqual(rc_sup, 1)
        m_sup = dc.read_json_file(dc.manifest_path_for(self.delegations, jid)) or {}
        self.assertEqual(m_sup["state"], "failed")
        self.assertIn("invalid_managed_worktree", str(m_sup.get("errorSummary")))

    # --- R2 P1 #2: Legacy manifest v1 compatibility in cmd_wait ---

    def test_r2_p1_2_legacy_v1_manifest_wait_compatibility(self) -> None:
        jid = "cdx-r2-p12-legacy"
        jdir = dc.job_dir_for(self.delegations, jid)
        jdir.mkdir(parents=True, exist_ok=True)
        r1_file = jdir / "round-1-result.json"
        latest_file = jdir / "result.json"
        valid_payload = {
            "status": "need_parent_input",
            "summary": "Need clarification on API shape",
            "files_changed": [],
            "verification": [],
            "question_for_parent": "Should endpoint return 200 or 204?",
            "options": ["200", "204"],
            "blocker_reason": None,
        }
        dc.atomic_write_json(r1_file, valid_payload)
        dc.atomic_write_json(latest_file, valid_payload)
        # Pre-v2 legacy manifest: NO runId and NO committedResultRunId keys!
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid),
            {
                "schemaVersion": 1,
                "jobId": jid,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "round": 1,
                "state": "need_parent_input",
                "startedAt": dc.now_iso(),
                "endedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
                "jobDir": str(jdir),
                "resultPath": str(r1_file),
            },
        )
        rc, out = self._run_cli("wait", jid, "--timeout", "1")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["state"], "need_parent_input")
        self.assertIsNotNone(out["result"])
        self.assertEqual(
            out["result"]["question_for_parent"], "Should endpoint return 200 or 204?"
        )

        # If latest result.json disagrees with round-1-result.json, cmd_wait MUST return result=None
        disagree_payload = dict(valid_payload, summary="Different summary")
        dc.atomic_write_json(latest_file, disagree_payload)
        rc2, out2 = self._run_cli("wait", jid, "--timeout", "1")
        self.assertEqual(rc2, 0, out2)
        self.assertIsNone(out2["result"])

        # Restore agreement, then verify v2 manifest (with runId present and committedResultRunId=None) stays strict!
        dc.atomic_write_json(latest_file, valid_payload)
        dc.update_manifest_locked(
            self.delegations,
            jid,
            lambda d: {**d, "runId": "r1-v2", "committedResultRunId": None},
        )
        rc3, out3 = self._run_cli("wait", jid, "--timeout", "1")
        self.assertEqual(rc3, 0, out3)
        self.assertIsNone(out3["result"])

    # --- R2 P1 #4: Strictly read-only cleanup --dry-run ---

    def test_r2_p1_4_cleanup_dry_run_strictly_read_only(self) -> None:
        jid = "cdx-r2-p14-dryrun"
        mpath = dc.manifest_path_for(self.delegations, jid)
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        # Write manifest & lock directly (without creating any .flock files)
        dc.atomic_write_json(
            mpath,
            {
                "schemaVersion": 1,
                "backend": "exec",
                "jobId": jid,
                "supervisorPid": 99999999,
                "supervisorPidStartTime": "Mon Jan 01 00:00:00 2020",
                "childPid": None,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": "r1-dry",
                "state": "running",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        dc.atomic_write_json(
            lock_path,
            {
                "jobId": jid,
                "round": 1,
                "runId": "r1-dry",
                "repoRoot": os.path.realpath(str(self.repo)),
                "ownerPid": 99999999,
                "ownerPidStartTime": "Mon Jan 01 00:00:00 2020",
                "supervisorPid": 99999999,
                "supervisorPidStartTime": "Mon Jan 01 00:00:00 2020",
                "childPid": None,
            },
        )
        manifest_bytes_before = mpath.read_bytes()
        manifest_mtime_before = mpath.stat().st_mtime_ns
        lock_bytes_before = lock_path.read_bytes()
        lock_mtime_before = lock_path.stat().st_mtime_ns
        locks_listing_before = sorted(p.name for p in lock_path.parent.iterdir())

        for max_age in ("0", "24"):
            rc, out = self._run_cli("cleanup", "--dry-run", "--max-age-hours", max_age)
            self.assertEqual(rc, 0, out)
            self.assertTrue(out["dryRun"])
            self.assertEqual(mpath.read_bytes(), manifest_bytes_before)
            self.assertEqual(mpath.stat().st_mtime_ns, manifest_mtime_before)
            self.assertEqual(lock_path.read_bytes(), lock_bytes_before)
            self.assertEqual(lock_path.stat().st_mtime_ns, lock_mtime_before)
            self.assertEqual(
                sorted(p.name for p in lock_path.parent.iterdir()),
                locks_listing_before,
            )

    # --- R2 P1 #6: Persist control socket (dev, ino) & unlink orphaned socket on crash recovery ---

    def test_r2_p1_6_control_socket_stat_persisted_and_orphan_unlinked_on_crash_recovery(self) -> None:
        jid = f"cdx-r2-p16-sock-{uuid.uuid4().hex[:8]}"
        run_id = "r1-sock01"
        jdir = dc.job_dir_for(self.delegations, jid)
        jdir.mkdir(parents=True, exist_ok=True)
        sock_path = dc.app_server_backend.resolve_control_socket_path(jdir, jid, run_id=run_id)
        srv = dc.app_server_backend.JobControlServer(
            sock_path, lambda _req: {"ok": True}, run_id=run_id
        )
        srv.start()
        sock_stat = srv.socket_owner_stat
        self.assertIsNotNone(sock_stat)
        assert sock_stat is not None
        # Simulate SIGKILL: close server socket without calling srv.stop() so socket file remains orphaned!
        srv._stop_event.set()
        if srv._srv_sock is not None:
            srv._srv_sock.close()
            srv._srv_sock = None
        if srv._thread is not None:
            srv._thread.join(timeout=2.0)
        self.assertTrue(sock_path.exists())

        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "jobId": jid,
                "supervisorPid": 99999999,
                "supervisorPidStartTime": "Mon Jan 01 00:00:00 2020",
                "childPid": None,
                "controlSocketPath": str(sock_path),
                "controlSocketStat": sock_stat,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": True,
                "round": 1,
                "runId": run_id,
                "state": "running",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )

        # Crash recovery MUST unlink the verified orphaned socket AND clear both manifest fields!
        recovered = dc.reconcile_manifest_liveness(self.delegations, jid)
        assert recovered is not None
        self.assertEqual(recovered["state"], "failed")
        self.assertIsNone(recovered.get("controlSocketPath"))
        self.assertIsNone(recovered.get("controlSocketStat"))
        self.assertFalse(sock_path.exists())

        # Also verify mismatched inode is NEVER unlinked!
        other_sock = dc.app_server_backend.resolve_control_socket_path(
            jdir, jid, run_id="r2-sock02"
        )
        srv2 = dc.app_server_backend.JobControlServer(
            other_sock, lambda _req: {"ok": True}, run_id="r2-sock02"
        )
        srv2.start()
        self.addCleanup(srv2.stop)
        other_stat = srv2.socket_owner_stat
        assert other_stat is not None
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "jobId": jid,
                "supervisorPid": 99999999,
                "supervisorPidStartTime": "Mon Jan 01 00:00:00 2020",
                "childPid": None,
                "controlSocketPath": str(other_sock),
                "controlSocketStat": {"dev": other_stat["dev"], "ino": other_stat["ino"] + 99999},
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": True,
                "round": 2,
                "runId": "r2-sock02",
                "state": "running",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        dc.reconcile_manifest_liveness(self.delegations, jid)
        self.assertTrue(other_sock.exists(), "Socket with mismatched inode must NOT be unlinked")

        # Also verify _run_app_server_supervisor wires on_control_socket_started and persists controlSocketStat!
        sock_tmp = tempfile.TemporaryDirectory(prefix="a2c-r2p16-")
        self.addCleanup(sock_tmp.cleanup)
        d_sock = Path(sock_tmp.name) / "p16.sock"
        daemon = _R2MockUnixDaemon(d_sock)
        daemon.drop_on_turn_start = True
        unix_url = daemon.start()
        self.addCleanup(daemon.stop)
        jid_live = f"cdx-r2-p16-live-{uuid.uuid4().hex[:8]}"
        run_live = "r1-socklive"
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_live),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "appServerUrl": unix_url,
                "jobId": jid_live,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": True,
                "round": 1,
                "runId": run_live,
                "state": "starting",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        live_snap: dict = {}

        def _snap_on_turn_start() -> None:
            live_snap.update(
                dc.read_json_file(dc.manifest_path_for(self.delegations, jid_live)) or {}
            )

        daemon.on_turn_start_hook = _snap_on_turn_start
        cmd_live = self._make_app_server_cmd_spec(
            jid_live, round_num=1, run_id=run_live, listen_url=unix_url, is_worktree=True
        )
        dc._run_app_server_supervisor(
            self.delegations, jid_live, 1, cmd_live, expected_run_id=run_live
        )
        self.assertIsInstance(live_snap.get("controlSocketPath"), str)
        self.assertIsInstance(live_snap.get("controlSocketStat"), dict)
        self.assertIsInstance(live_snap["controlSocketStat"].get("dev"), int)
        self.assertIsInstance(live_snap["controlSocketStat"].get("ino"), int)


class TestR3ReviewFixes(unittest.TestCase):
    """Regression tests for Codex Review R3 CLI findings (P0 #1-#3, P1 #1-#3)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = _make_git_repo(self.root / "repo")
        self.delegations = self.root / "delegations"
        self.delegations.mkdir(parents=True, exist_ok=True)
        self.base_env = os.environ.copy()
        for k in list(self.base_env.keys()):
            if k.startswith("AGY2CODEX_") or k.startswith("DELEGATE_CODEX_"):
                self.base_env.pop(k, None)
        self.base_env.update(
            {
                "AGY2CODEX_DIR": str(self.delegations),
                "AGY2CODEX_BACKEND": "app-server",
                "CODEX_HOME": str(self.root / "codex-home"),
            }
        )

    # --- R3 P0 #1: Re-probe unconfirmed remote terminal jobs (e.g. failed) on cancel & takeover ---

    def test_r3_p0_1_cancel_and_takeover_reprobe_unconfirmed_failed_unix_job(self) -> None:
        sock_tmp = tempfile.TemporaryDirectory(prefix="a2c-r3p01-")
        self.addCleanup(sock_tmp.cleanup)
        sock_path = Path(sock_tmp.name) / "r3p01.sock"
        daemon = _R2MockUnixDaemon(sock_path)
        daemon.thread_status = "active"
        daemon.turn_status = "inProgress"
        unix_url = daemon.start()
        self.addCleanup(daemon.stop)

        # (a) Failed unix:// job with remoteTurnConfirmedTerminal=False and stopPending=False
        jid_can = "cdx-r3-p01-cancel"
        run_can = "r1-r3p01c"
        dc.acquire_repo_lock(
            self.delegations,
            str(self.repo),
            jid_can,
            owner_pid=99999999,
            round_num=1,
            run_id=run_can,
            backend="app-server",
            app_server_url=unix_url,
            child_thread_id=daemon.thread_id,
        )
        dc.update_repo_lock_pids(
            self.delegations,
            str(self.repo),
            jid_can,
            expected_round=1,
            expected_run_id=run_can,
            active_turn_id=daemon.turn_id,
            last_turn_id=daemon.turn_id,
            last_turn_run_id=run_can,
            remote_turn_confirmed_terminal=False,
        )
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_can),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "appServerUrl": unix_url,
                "jobId": jid_can,
                "childThreadId": daemon.thread_id,
                "activeTurnId": daemon.turn_id,
                "lastTurnId": daemon.turn_id,
                "lastTurnRunId": run_can,
                "remoteTurnConfirmedTerminal": False,
                "stopPending": False,
                "stopPendingRunId": None,
                "supervisorPid": 99999999,
                "supervisorPidStartTime": "utc-v1:Mon Jan 01 00:00:00 2020",
                "childPid": None,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": run_can,
                "state": "failed",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
                "endedAt": dc.now_iso(),
            },
        )

        # 1. cancel MUST re-probe, refuse to confirm stop, keep lock, return non-zero!
        out_c1: list = []
        args_c = dc.build_parser().parse_args(["cancel", jid_can])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "_emit_json", side_effect=out_c1.append),
        ):
            rc_c1 = dc.cmd_cancel(args_c)
        self.assertGreater(daemon.thread_read_calls, 0)
        self.assertEqual(rc_c1, 1)
        self.assertFalse(out_c1[-1]["childStopped"])
        self.assertEqual(out_c1[-1]["error"], "remote_turn_not_confirmed_stopped")
        self.assertTrue(lock_path.exists())

        # 2. Once daemon confirms terminal, cancel clears remoteTurnConfirmedTerminal=True & releases lock!
        daemon.thread_status = "idle"
        daemon.turn_status = "completed"
        out_c2: list = []
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "_emit_json", side_effect=out_c2.append),
        ):
            rc_c2 = dc.cmd_cancel(args_c)
        self.assertEqual(rc_c2, 0)
        self.assertTrue(out_c2[-1]["childStopped"])
        self.assertFalse(lock_path.exists())
        m_can_done = dc.read_json_file(dc.manifest_path_for(self.delegations, jid_can)) or {}
        self.assertIs(m_can_done.get("remoteTurnConfirmedTerminal"), True)
        self.assertIs(m_can_done.get("stopPending"), False)

        # (b) Same scenario for takeover --exec on failed unconfirmed unix:// job
        daemon.thread_status = "active"
        daemon.turn_status = "inProgress"
        prev_reads = daemon.thread_read_calls
        jid_to = "cdx-r3-p01-takeover"
        run_to = "r1-r3p01t"
        dc.acquire_repo_lock(
            self.delegations,
            str(self.repo),
            jid_to,
            owner_pid=99999999,
            round_num=1,
            run_id=run_to,
            backend="app-server",
            app_server_url=unix_url,
            child_thread_id=daemon.thread_id,
        )
        dc.update_repo_lock_pids(
            self.delegations,
            str(self.repo),
            jid_to,
            expected_round=1,
            expected_run_id=run_to,
            active_turn_id=daemon.turn_id,
            last_turn_id=daemon.turn_id,
            last_turn_run_id=run_to,
            remote_turn_confirmed_terminal=False,
        )
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_to),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "appServerUrl": unix_url,
                "jobId": jid_to,
                "childThreadId": daemon.thread_id,
                "activeTurnId": daemon.turn_id,
                "lastTurnId": daemon.turn_id,
                "lastTurnRunId": run_to,
                "remoteTurnConfirmedTerminal": False,
                "stopPending": False,
                "stopPendingRunId": None,
                "supervisorPid": 99999999,
                "supervisorPidStartTime": "utc-v1:Mon Jan 01 00:00:00 2020",
                "childPid": None,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": run_to,
                "state": "failed",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
                "endedAt": dc.now_iso(),
            },
        )

        out_t1: list = []
        args_to_exec = dc.build_parser().parse_args(["takeover", jid_to, "--exec"])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(os, "execvpe", side_effect=AssertionError("must not exec")),
            mock.patch.object(dc, "_emit_json", side_effect=out_t1.append),
        ):
            rc_t1 = dc.cmd_takeover(args_to_exec)
        self.assertGreater(daemon.thread_read_calls, prev_reads)
        self.assertEqual(rc_t1, 1)
        self.assertFalse(out_t1[-1]["childStopped"])
        self.assertEqual(out_t1[-1]["error"], "remote_turn_not_confirmed_stopped")
        self.assertTrue(lock_path.exists())

        # Once daemon confirms terminal, takeover succeeds and releases lock
        daemon.thread_status = "idle"
        daemon.turn_status = "completed"
        out_t2: list = []
        args_to = dc.build_parser().parse_args(["takeover", jid_to])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "_emit_json", side_effect=out_t2.append),
        ):
            rc_t2 = dc.cmd_takeover(args_to)
        self.assertEqual(rc_t2, 0)
        self.assertTrue(out_t2[-1]["childStopped"])
        state = dc.read_json_file(lock_path)
        self.assertIsNone(state["writer"])
        self.assertEqual(state["takeover"]["kind"], "manual")
        m_to_done = dc.read_json_file(dc.manifest_path_for(self.delegations, jid_to)) or {}
        self.assertIs(m_to_done.get("remoteTurnConfirmedTerminal"), True)
        self.assertIs(m_to_done.get("stopPending"), False)

    # --- R3 P0 #2: Atomic start-vs-stop handoff catches late childPid & new turn ---

    def test_r3_p0_2_atomic_start_vs_stop_handoff_catches_late_child_pid_and_new_turn(self) -> None:
        # (a) Simulated race: late live childPid registered during supervisor shutdown MUST be caught & killed!
        repo_a = _make_git_repo(self.root / "repo-r3p02a")
        jid_a = "cdx-r3-p02-late-child"
        run_a = "r1-latec"
        sup_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        late_child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        threading.Thread(target=sup_proc.wait, daemon=True).start()
        threading.Thread(target=late_child.wait, daemon=True).start()
        self.addCleanup(lambda: (sup_proc.kill(), sup_proc.wait()) if sup_proc.poll() is None else None)
        self.addCleanup(lambda: (late_child.kill(), late_child.wait()) if late_child.poll() is None else None)

        sup_start = dc._get_pid_start_time(sup_proc.pid)
        late_child_start = dc._get_pid_start_time(late_child.pid)
        dc.acquire_repo_lock(
            self.delegations,
            str(repo_a),
            jid_a,
            owner_pid=sup_proc.pid,
            round_num=1,
            run_id=run_a,
        )
        lock_a, _ = dc.repo_lock_paths(self.delegations, str(repo_a))
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_a),
            {
                "schemaVersion": 1,
                "backend": "exec",
                "jobId": jid_a,
                "supervisorPid": sup_proc.pid,
                "supervisorPidStartTime": sup_start,
                "childPid": None,
                "childPidStartTime": None,
                "repoRoot": str(repo_a),
                "workDir": str(repo_a),
                "isWorktree": False,
                "round": 1,
                "runId": run_a,
                "state": "starting",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )

        orig_terminate = dc.terminate_pid_gracefully
        injected = {"done": False}

        def _inject_late_child_on_sup_stop(pid, *a, **kw):
            if pid == sup_proc.pid and not injected["done"]:
                injected["done"] = True

                def _reg_late(disk):
                    disk["childPid"] = late_child.pid
                    disk["childPidStartTime"] = late_child_start
                    return disk

                dc.update_manifest_locked(self.delegations, jid_a, _reg_late)
            return orig_terminate(pid, *a, **kw)

        out_a: list = []
        args_a = dc.build_parser().parse_args(["cancel", jid_a])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "terminate_pid_gracefully", side_effect=_inject_late_child_on_sup_stop),
            mock.patch.object(dc, "_emit_json", side_effect=out_a.append),
        ):
            rc_a = dc.cmd_cancel(args_a)
        self.assertEqual(rc_a, 0)
        self.assertTrue(out_a[-1]["childStopped"])
        self.assertIsNotNone(sup_proc.wait(timeout=2.0))
        self.assertIsNotNone(late_child.wait(timeout=2.0))
        self.assertFalse(lock_a.exists())

        # (b) Late live childPid with unverified/unknown identity MUST fail cancel & takeover --exec and KEEP lock!
        repo_b = _make_git_repo(self.root / "repo-r3p02b")
        jid_b = "cdx-r3-p02-late-unk"
        run_b = "r1-lateu"
        sup_b = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        unk_child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        threading.Thread(target=sup_b.wait, daemon=True).start()
        threading.Thread(target=unk_child.wait, daemon=True).start()
        self.addCleanup(lambda: (sup_b.kill(), sup_b.wait()) if sup_b.poll() is None else None)
        self.addCleanup(lambda: (unk_child.kill(), unk_child.wait()) if unk_child.poll() is None else None)

        dc.acquire_repo_lock(
            self.delegations, str(repo_b), jid_b, owner_pid=sup_b.pid, round_num=1, run_id=run_b
        )
        lock_b, _ = dc.repo_lock_paths(self.delegations, str(repo_b))
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_b),
            {
                "schemaVersion": 1,
                "backend": "exec",
                "jobId": jid_b,
                "supervisorPid": sup_b.pid,
                "supervisorPidStartTime": dc._get_pid_start_time(sup_b.pid),
                "childPid": None,
                "childPidStartTime": None,
                "repoRoot": str(repo_b),
                "workDir": str(repo_b),
                "isWorktree": False,
                "round": 1,
                "runId": run_b,
                "state": "starting",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        inj_b = {"done": False}

        def _inject_unk_child(pid, *a, **kw):
            if pid == sup_b.pid and not inj_b["done"]:
                inj_b["done"] = True

                def _reg_unk(disk):
                    disk["childPid"] = unk_child.pid
                    disk["childPidStartTime"] = None  # unknown identity!
                    return disk

                dc.update_manifest_locked(self.delegations, jid_b, _reg_unk)
            return orig_terminate(pid, *a, **kw)

        out_b: list = []
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "terminate_pid_gracefully", side_effect=_inject_unk_child),
            mock.patch.object(dc, "_emit_json", side_effect=out_b.append),
        ):
            rc_b = dc.cmd_cancel(dc.build_parser().parse_args(["cancel", jid_b]))
        self.assertEqual(rc_b, 1)
        self.assertFalse(out_b[-1]["childStopped"])
        self.assertEqual(out_b[-1]["error"], "child_still_alive")
        self.assertTrue(lock_b.exists())
        mb = dc.read_json_file(dc.manifest_path_for(self.delegations, jid_b)) or {}
        self.assertIs(mb.get("stopPending"), True)
        self.assertEqual(mb.get("stopPendingRunId"), run_b)

        # (c) Unix app-server: new turn registered during supervisor stop MUST be re-probed AFTER supervisor stops!
        sock_tmp = tempfile.TemporaryDirectory(prefix="a2c-r3p02c-")
        self.addCleanup(sock_tmp.cleanup)
        d_sock = Path(sock_tmp.name) / "r3p02c.sock"
        daemon = _R2MockUnixDaemon(d_sock)
        daemon.thread_status = "idle"
        daemon.turns = [{"id": "turn_old", "status": "completed", "items": []}]
        unix_url = daemon.start()
        self.addCleanup(daemon.stop)

        repo_c = _make_git_repo(self.root / "repo-r3p02c")
        jid_c = "cdx-r3-p02-late-turn"
        run_c = "r1-latet"
        sup_c = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        threading.Thread(target=sup_c.wait, daemon=True).start()
        self.addCleanup(lambda: (sup_c.kill(), sup_c.wait()) if sup_c.poll() is None else None)

        dc.acquire_repo_lock(
            self.delegations,
            str(repo_c),
            jid_c,
            owner_pid=sup_c.pid,
            round_num=1,
            run_id=run_c,
            backend="app-server",
            app_server_url=unix_url,
            child_thread_id=daemon.thread_id,
        )
        dc.update_repo_lock_pids(
            self.delegations,
            str(repo_c),
            jid_c,
            expected_round=1,
            expected_run_id=run_c,
            remote_turn_confirmed_terminal=False,
        )
        lock_c, _ = dc.repo_lock_paths(self.delegations, str(repo_c))
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_c),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "appServerUrl": unix_url,
                "jobId": jid_c,
                "childThreadId": daemon.thread_id,
                "activeTurnId": None,
                "lastTurnId": None,
                "lastTurnRunId": None,
                "remoteTurnConfirmedTerminal": False,
                "supervisorPid": sup_c.pid,
                "supervisorPidStartTime": dc._get_pid_start_time(sup_c.pid),
                "childPid": None,
                "repoRoot": str(repo_c),
                "workDir": str(repo_c),
                "isWorktree": False,
                "round": 1,
                "runId": run_c,
                "state": "running",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        inj_c = {"done": False}

        def _inject_late_turn_on_sup_stop(pid, *a, **kw):
            if pid == sup_c.pid and not inj_c["done"]:
                inj_c["done"] = True
                # Daemon accepts late turn/start & supervisor records lastTurnId right before dying!
                daemon.thread_status = "active"
                daemon.turns = [
                    {"id": "turn_old", "status": "completed", "items": []},
                    {"id": "turn_late_new", "status": "inProgress", "items": []},
                ]

                def _reg_turn(disk):
                    disk["lastTurnId"] = "turn_late_new"
                    disk["lastTurnRunId"] = run_c
                    disk["activeTurnId"] = "turn_late_new"
                    disk["remoteTurnConfirmedTerminal"] = False
                    return disk

                dc.update_manifest_locked(self.delegations, jid_c, _reg_turn)
            return orig_terminate(pid, *a, **kw)

        out_c: list = []
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "terminate_pid_gracefully", side_effect=_inject_late_turn_on_sup_stop),
            mock.patch.object(dc, "_emit_json", side_effect=out_c.append),
        ):
            rc_c = dc.cmd_cancel(dc.build_parser().parse_args(["cancel", jid_c]))
        self.assertEqual(rc_c, 1)
        self.assertFalse(out_c[-1]["childStopped"])
        self.assertEqual(out_c[-1]["error"], "remote_turn_not_confirmed_stopped")
        self.assertTrue(lock_c.exists())
        mc = dc.read_json_file(dc.manifest_path_for(self.delegations, jid_c)) or {}
        self.assertIs(mc.get("stopPending"), True)
        self.assertEqual(mc.get("lastTurnId"), "turn_late_new")

        # Once daemon finishes turn_late_new, retry cancel confirms stop & releases lock
        daemon.thread_status = "idle"
        daemon.turns = [
            {"id": "turn_old", "status": "completed", "items": []},
            {"id": "turn_late_new", "status": "completed", "items": []},
        ]
        out_c2: list = []
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "_emit_json", side_effect=out_c2.append),
        ):
            rc_c2 = dc.cmd_cancel(dc.build_parser().parse_args(["cancel", jid_c]))
        self.assertEqual(rc_c2, 0)
        self.assertTrue(out_c2[-1]["childStopped"])
        self.assertFalse(lock_c.exists())

        # (d) run_supervisor exec backend: cancel landing during Popen STILL persists childPid & kills child!
        repo_d = _make_git_repo(self.root / "repo-r3p02d")
        jid_d = "cdx-r3-p02-sup-popen-race"
        run_d = "r1-popenrace"
        jdir_d = dc.job_dir_for(self.delegations, jid_d)
        jdir_d.mkdir(parents=True, exist_ok=True)
        prompt_d = jdir_d / "round-1-prompt.txt"
        prompt_d.write_text("hello", encoding="utf-8")
        cmd_d_path = jdir_d / "round-1-cmd.json"
        dc.atomic_write_json(
            cmd_d_path,
            {
                "backend": "exec",
                "argv": [sys.executable, "-c", "import time; time.sleep(30)"],
                "cwd": str(repo_d),
                "promptFile": str(prompt_d),
                "resultFile": str(jdir_d / "round-1-result.json"),
                "eventsFile": str(jdir_d / "round-1-events.jsonl"),
                "stderrFile": str(jdir_d / "round-1-stderr.log"),
                "repoRoot": str(repo_d),
                "isWorktree": True,
                "managedWorktree": False,
                "round": 1,
                "runId": run_d,
            },
        )
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_d),
            {
                "schemaVersion": 1,
                "backend": "exec",
                "jobId": jid_d,
                "repoRoot": str(repo_d),
                "workDir": str(repo_d),
                "isWorktree": True,
                "round": 1,
                "runId": run_d,
                "state": "starting",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        orig_popen = subprocess.Popen
        spawned_pids: list = []
        cancel_observed_child: list = []
        cancel_thread_holder: list = []

        def _concurrent_cancel_worker() -> None:
            # Must block on manifest_lock_path_for until Popen + childPid registration complete!
            def _mark_can(disk):
                cancel_observed_child.append(disk.get("childPid"))
                disk["state"] = "cancelled"
                disk["stopPending"] = True
                disk["stopPendingRunId"] = run_d
                return disk

            m_after = dc.update_manifest_locked(self.delegations, jid_d, _mark_can)
            if m_after and m_after.get("childPid"):
                dc.terminate_pid_gracefully(
                    m_after["childPid"],
                    first_sig=signal.SIGTERM,
                    wait_seconds=1.0,
                    fallback_sig=signal.SIGKILL,
                    fallback_wait=0.5,
                    expected_start_time=m_after.get("childPidStartTime"),
                )

        def _popen_raced_by_cancel(*pa, **pkw):
            proc = orig_popen(*pa, **pkw)
            cmd_arg = pa[0] if pa else pkw.get("args")
            if isinstance(cmd_arg, list) and cmd_arg and cmd_arg[0] == sys.executable:
                spawned_pids.append(proc.pid)
                # Launch concurrent cancel while supervisor still holds manifest flock across Popen!
                t = threading.Thread(target=_concurrent_cancel_worker, daemon=True)
                cancel_thread_holder.append(t)
                t.start()
                time.sleep(0.05)  # Give cancel thread time to block on manifest flock
            return proc

        with mock.patch.object(subprocess, "Popen", side_effect=_popen_raced_by_cancel):
            rc_sup = dc.run_supervisor(self.delegations, jid_d, 1, cmd_d_path, expected_run_id=run_d)
        for t in cancel_thread_holder:
            t.join(timeout=5.0)
        self.assertEqual(rc_sup, 0)
        self.assertEqual(len(spawned_pids), 1)
        # Concurrent cancel MUST have observed childPid ALREADY registered atomically!
        self.assertEqual(cancel_observed_child, [spawned_pids[0]])
        md = dc.read_json_file(dc.manifest_path_for(self.delegations, jid_d)) or {}
        self.assertEqual(md.get("state"), "cancelled")
        self.assertEqual(md.get("childPid"), spawned_pids[0])
        self.assertTrue(
            isinstance(md.get("childPidStartTime"), str)
            and md["childPidStartTime"].startswith("utc-v1:")
        )
        self.assertFalse(dc.is_pid_alive(spawned_pids[0]))

    # --- R3 P0 #3: Timezone-invariant PID start-time fingerprint + legacy unknown ---

    def test_r3_p0_3_timezone_invariant_pid_start_time_and_legacy_unknown(self) -> None:
        my_pid = os.getpid()
        with mock.patch.dict(os.environ, {"TZ": "UTC"}, clear=False):
            start_utc = dc._get_pid_start_time(my_pid)
        self.assertIsNotNone(start_utc)
        assert start_utc is not None
        self.assertTrue(start_utc.startswith("utc-v1:"), f"Expected utc-v1: prefix, got {start_utc!r}")

        # Checking under a completely different timezone MUST still return 'same'!
        with mock.patch.dict(os.environ, {"TZ": "Asia/Shanghai"}, clear=False):
            self.assertEqual(dc._inspect_process_identity(my_pid, start_utc), "same")

        # Legacy unversioned local-TZ string on a live PID MUST return 'unknown' (NEVER 'gone_or_reused'!)
        legacy_str = start_utc[len("utc-v1:") :]
        self.assertEqual(dc._inspect_process_identity(my_pid, legacy_str), "unknown")
        self.assertEqual(dc._inspect_process_identity(my_pid, "utc-v1:"), "unknown")
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (child.kill(), child.wait()) if child.poll() is None else None)
        child_utc = dc._get_pid_start_time(child.pid)
        self.assertIsNotNone(child_utc)
        assert child_utc is not None
        child_legacy = child_utc[len("utc-v1:") :]
        self.assertEqual(dc._inspect_process_identity(child.pid, child_legacy), "unknown")
        orig_kill = os.kill

        def _guard_kill(pid, sig):
            if sig != 0:
                raise AssertionError(f"os.kill({pid}, {sig}) must NOT send signal on legacy unknown identity")
            return orig_kill(pid, sig)

        with mock.patch.object(os, "kill", side_effect=_guard_kill):
            self.assertFalse(dc.terminate_pid_gracefully(child.pid, expected_start_time=child_legacy))

    # --- R3 P1 #1: cleanup --dry-run shares inspect_managed_worktree_for_cleanup & never writes index ---

    def test_r3_p1_1_cleanup_dry_run_preserves_locked_missing_wt_and_never_touches_index(self) -> None:
        old_iso = (dc.now_utc() - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # (a) Locked missing-dir worktree: dry-run MUST report preserved (worktree_locked), NOT removable!
        jid_locked = "cdx-r3-p11-locked"
        wt_locked = dc.app_server_backend.create_managed_worktree(
            str(self.repo), self.delegations, jid_locked
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "lock", str(wt_locked)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        shutil.rmtree(str(wt_locked))
        self.assertFalse(wt_locked.exists())
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_locked),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "jobId": jid_locked,
                "repoRoot": str(self.repo),
                "workDir": str(wt_locked),
                "isWorktree": True,
                "managedWorktree": True,
                "round": 1,
                "runId": "r1-lockwt",
                "state": "done",
                "startedAt": old_iso,
                "lastEventAt": old_iso,
                "endedAt": old_iso,
            },
        )

        # (b) Clean worktree with mtime-touched tracked file: dry-run MUST NOT refresh .git/index!
        jid_idx = "cdx-r3-p11-index"
        wt_idx = dc.app_server_backend.create_managed_worktree(
            str(self.repo), self.delegations, jid_idx
        )
        tracked = wt_idx / "README.md"
        st_tr = tracked.stat()
        os.utime(str(tracked), ns=(st_tr.st_atime_ns, st_tr.st_mtime_ns + 5_000_000_000))
        git_dir_out = subprocess.check_output(
            ["git", "--no-optional-locks", "-C", str(wt_idx), "rev-parse", "--git-dir"],
            text=True,
        ).strip()
        idx_path = (wt_idx / git_dir_out / "index").resolve()
        self.assertTrue(idx_path.is_file())
        idx_before = (idx_path.stat().st_mtime_ns, idx_path.stat().st_ino)
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_idx),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "jobId": jid_idx,
                "repoRoot": str(self.repo),
                "workDir": str(wt_idx),
                "isWorktree": True,
                "managedWorktree": True,
                "round": 1,
                "runId": "r1-idxwt",
                "state": "done",
                "startedAt": old_iso,
                "lastEventAt": old_iso,
                "endedAt": old_iso,
            },
        )

        out_dry: list = []
        args_dry = dc.build_parser().parse_args(["cleanup", "--max-age-hours", "0", "--dry-run"])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "_emit_json", side_effect=out_dry.append),
        ):
            rc_dry = dc.cmd_cleanup(args_dry)
        self.assertEqual(rc_dry, 0)
        res = out_dry[-1]
        self.assertNotIn(jid_locked, res["removedJobs"])
        self.assertTrue(
            any(
                p.get("jobId") == jid_locked and p.get("reason") == "worktree_locked"
                for p in res["preservedWorktrees"]
            ),
            f"Expected locked missing worktree preserved, got: {res}",
        )
        self.assertIn(jid_idx, res["removedJobs"])
        idx_after = (idx_path.stat().st_mtime_ns, idx_path.stat().st_ino)
        self.assertEqual(idx_before, idx_after, "cleanup --dry-run MUST NOT refresh worktree git index!")

    # --- R3 P1 #2: Legacy cmd_wait requires BOTH round result AND published result.json ---

    def test_r3_p1_2_legacy_wait_requires_published_result_json(self) -> None:
        jid = "cdx-r3-p12-legacy-nopub"
        jdir = dc.job_dir_for(self.delegations, jid)
        jdir.mkdir(parents=True, exist_ok=True)
        r1_file = jdir / "round-1-result.json"
        failed_payload = {
            "status": "failed",
            "summary": "Unpublished round-1 failure before crash",
            "files_changed": [],
            "verification": [],
            "question_for_parent": None,
            "options": [],
            "blocker_reason": "something failed",
        }
        ok_valid, _, val_err = dc.validate_result_payload(failed_payload)
        self.assertTrue(ok_valid, f"Test fixture payload must be schema-valid: {val_err}")
        dc.atomic_write_json(r1_file, failed_payload)
        # Deliberately do NOT write job_dir/result.json!
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid),
            {
                "schemaVersion": 1,
                "harness": "agy2codex",
                "jobId": jid,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "state": "failed",
                "resultPath": str(r1_file),
                "jobDir": str(jdir),
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
                "endedAt": dc.now_iso(),
            },
        )

        out1: list = []
        args_w = dc.build_parser().parse_args(["wait", jid, "--timeout", "1"])
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "_emit_json", side_effect=out1.append),
        ):
            rc1 = dc.cmd_wait(args_w)
        self.assertEqual(rc1, 1)
        self.assertIsNone(out1[-1]["result"])

        # Once published result.json exists and matches round-1-result.json + state, wait returns it
        dc.atomic_write_json(jdir / "result.json", failed_payload)
        out2: list = []
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "_emit_json", side_effect=out2.append),
        ):
            rc2 = dc.cmd_wait(args_w)
        self.assertEqual(rc2, 1)
        self.assertEqual(out2[-1]["result"], failed_payload)

    # --- R3 P1 #3: cleanup unlinks orphaned /tmp control socket before deleting job record ---

    def test_r3_p1_3_cleanup_unlinks_orphaned_tmp_control_socket(self) -> None:
        long_del = self.root / ("long_delegation_dir_" + "x" * 90)
        long_del.mkdir(parents=True, exist_ok=True)
        jid = f"cdx-r3-p13-tmpsock-{uuid.uuid4().hex[:8]}"
        run_id = "r1-r3p13"
        jdir = dc.job_dir_for(long_del, jid)
        jdir.mkdir(parents=True, exist_ok=True)
        sock_path = dc.app_server_backend.resolve_control_socket_path(jdir, jid, run_id=run_id)
        self.assertNotEqual(sock_path.parent.resolve(), jdir.resolve())

        # Create a real AF_UNIX socket file (simulating double-SIGKILL leaving /tmp socket behind)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(sock_path))
            srv.listen(1)
            st = os.lstat(str(sock_path))
            sock_stat = {"dev": int(st.st_dev), "ino": int(st.st_ino)}
        finally:
            srv.close()
        self.addCleanup(lambda: sock_path.unlink() if sock_path.exists() else None)
        self.assertTrue(sock_path.exists())

        old_iso = (dc.now_utc() - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        dc.atomic_write_json(
            dc.manifest_path_for(long_del, jid),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "jobId": jid,
                "supervisorPid": 99999999,
                "supervisorPidStartTime": "utc-v1:Mon Jan 01 00:00:00 2020",
                "childPid": None,
                "controlSocketPath": str(sock_path),
                "controlSocketStat": sock_stat,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": True,
                "round": 1,
                "runId": run_id,
                "state": "cancelled",
                "stopPending": False,
                "startedAt": old_iso,
                "lastEventAt": old_iso,
                "endedAt": old_iso,
            },
        )
        env = dict(self.base_env)
        env["AGY2CODEX_DIR"] = str(long_del)

        # Dry-run MUST NOT unlink the /tmp socket
        out_dry: list = []
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch.object(dc, "_emit_json", side_effect=out_dry.append),
        ):
            dc.cmd_cleanup(dc.build_parser().parse_args(["cleanup", "--max-age-hours", "0", "--dry-run"]))
        self.assertTrue(sock_path.exists())

        # Actual cleanup MUST unlink the /tmp socket before deleting the job record!
        out_clean: list = []
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch.object(dc, "_emit_json", side_effect=out_clean.append),
        ):
            rc_clean = dc.cmd_cleanup(dc.build_parser().parse_args(["cleanup", "--max-age-hours", "0"]))
        self.assertEqual(rc_clean, 0)
        self.assertIn(jid, out_clean[-1]["removedJobs"])
        self.assertFalse(sock_path.exists(), "Orphaned /tmp control socket must be unlinked by cleanup!")
        self.assertFalse(dc.manifest_path_for(long_del, jid).exists())


class TestR4ReviewFixes(unittest.TestCase):
    """Regression tests for all 4 final surgical P0 findings from Codex Review R4."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = _make_git_repo(self.root / "repo")
        self.delegations = self.root / "delegations"
        self.codex_home = self.root / "codex_home"
        self.codex_home.mkdir(parents=True, exist_ok=True)
        self.base_env = {
            "AGY2CODEX_DIR": str(self.delegations),
            "CODEX_HOME": str(self.codex_home),
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # --- R4 #1 (P0 #2): Atomic spawn + PID registration under manifest lock (stdio:// & exec) ---

    def test_r4_p0_1_stdio_cancel_during_stalled_handshake_terminates_registered_child(self) -> None:
        # Fake codex app-server that records its PID on startup and stalls forever during initialize!
        marker_file = self.root / "stalled_child_pid.txt"
        stalled_codex = self.root / "stalled-codex"
        stalled_codex.write_text(
            f"""#!{sys.executable}
import os, sys, time
with open({str(marker_file)!r}, "w", encoding="utf-8") as fh:
    fh.write(str(os.getpid()))
    fh.flush()
# Stall forever before answering JSON-RPC initialize / thread/start!
while True:
    time.sleep(1.0)
""",
            encoding="utf-8",
        )
        stalled_codex.chmod(0o755)

        jid = f"cdx-r4-p01-stalled-handshake-{uuid.uuid4().hex[:8]}"
        run_id = "r1-stalled-hs"
        jdir = dc.job_dir_for(self.delegations, jid)
        jdir.mkdir(parents=True, exist_ok=True)
        prompt_file = jdir / "round-1-prompt.txt"
        prompt_file.write_text("stall in initialize", encoding="utf-8")
        cmd_file = jdir / "round-1-cmd.json"
        dc.atomic_write_json(
            cmd_file,
            {
                "backend": "app-server",
                "codexBin": str(stalled_codex),
                "appServerUrl": "stdio://",
                "cwd": str(self.repo),
                "workDir": str(self.repo),
                "promptFile": str(prompt_file),
                "resultFile": str(jdir / "round-1-result.json"),
                "eventsFile": str(jdir / "round-1-events.jsonl"),
                "streamFile": str(jdir / "stream.jsonl"),
                "stderrFile": str(jdir / "round-1-stderr.log"),
                "timingsFile": str(jdir / "round-1-timings.json"),
                "mode": "yolo",
                "repoRoot": str(self.repo),
                "isWorktree": False,
                "managedWorktree": False,
                "round": 1,
                "runId": run_id,
            },
        )
        dc.acquire_repo_lock(
            self.delegations,
            str(self.repo),
            jid,
            owner_pid=os.getpid(),
            round_num=1,
            run_id=run_id,
            backend="app-server",
            app_server_url="stdio://",
        )
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "appServerUrl": "stdio://",
                "jobId": jid,
                "childThreadId": None,
                "childPid": None,
                "childPidStartTime": None,
                "supervisorPid": None,
                "supervisorPidStartTime": None,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": run_id,
                "state": "starting",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )

        # Launch a real detached supervisor process running _supervise!
        sup_env = dict(os.environ)
        sup_env.update(self.base_env)
        sup_proc = subprocess.Popen(
            [
                sys.executable,
                str(Path(dc.__file__).resolve()),
                "_supervise",
                "--delegations-dir",
                str(self.delegations),
                "--job-id",
                jid,
                "--round",
                "1",
                "--cmd-json",
                str(cmd_file),
                "--run-id",
                run_id,
            ],
            env=sup_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        threading.Thread(target=sup_proc.wait, daemon=True).start()
        self.addCleanup(
            lambda: (sup_proc.kill(), sup_proc.wait()) if sup_proc.poll() is None else None
        )

        # Wait until the stalled app-server child starts up (handshake NEVER finishes!)
        deadline = time.monotonic() + 10.0
        child_pid = None
        while time.monotonic() < deadline:
            if marker_file.is_file():
                raw = marker_file.read_text(encoding="utf-8").strip()
                if raw.isdigit():
                    child_pid = int(raw)
                    break
            time.sleep(0.05)
        self.assertIsNotNone(child_pid, "Stalled app-server child did not start")
        assert child_pid is not None
        self.addCleanup(
            lambda: os.kill(child_pid, signal.SIGKILL) if dc.is_pid_alive(child_pid) else None
        )

        # Verify childPid & childPidStartTime are ALREADY persisted in manifest & repo lock
        # BEFORE initialize / thread/start ever completes!
        m_during = dc.read_manifest_locked(self.delegations, jid) or {}
        lock_during = dc.read_json_file(lock_path)["writer"] or {}
        self.assertIsNone(m_during.get("childThreadId"))
        self.assertEqual(m_during.get("childPid"), child_pid)
        self.assertTrue(
            isinstance(m_during.get("childPidStartTime"), str)
            and m_during["childPidStartTime"].startswith("utc-v1:")
        )
        self.assertEqual(lock_during.get("childPid"), child_pid)
        self.assertTrue(dc.is_pid_alive(child_pid))

        # Cancel mid-handshake -> MUST terminate BOTH supervisor AND real child process,
        # and only release lock once child is confirmed gone!
        out_cancel: list = []
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "_emit_json", side_effect=out_cancel.append),
        ):
            rc = dc.cmd_cancel(dc.build_parser().parse_args(["cancel", jid]))
        self.assertEqual(rc, 0)
        self.assertTrue(out_cancel[-1]["childStopped"])
        self.assertTrue(out_cancel[-1]["supervisorStopped"])
        self.assertFalse(
            dc.is_pid_alive(child_pid),
            "Stalled stdio:// app-server child MUST be terminated on mid-handshake cancel!",
        )
        self.assertIsNotNone(sup_proc.wait(timeout=3.0))
        self.assertFalse(lock_path.exists())

    def test_r4_p0_1_exec_atomic_pre_spawn_abort_never_spawns_child(self) -> None:
        jid = "cdx-r4-p01-exec-abort"
        run_id = "r1-exec-abort"
        jdir = dc.job_dir_for(self.delegations, jid)
        jdir.mkdir(parents=True, exist_ok=True)
        prompt_file = jdir / "round-1-prompt.txt"
        prompt_file.write_text("hi", encoding="utf-8")
        cmd_file = jdir / "round-1-cmd.json"
        dc.atomic_write_json(
            cmd_file,
            {
                "backend": "exec",
                "argv": [sys.executable, "-c", "import time; time.sleep(30)"],
                "cwd": str(self.repo),
                "promptFile": str(prompt_file),
                "resultFile": str(jdir / "round-1-result.json"),
                "eventsFile": str(jdir / "round-1-events.jsonl"),
                "stderrFile": str(jdir / "round-1-stderr.log"),
                "repoRoot": str(self.repo),
                "isWorktree": True,
                "managedWorktree": False,
                "round": 1,
                "runId": run_id,
            },
        )
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid),
            {
                "schemaVersion": 1,
                "backend": "exec",
                "jobId": jid,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": True,
                "round": 1,
                "runId": run_id,
                "state": "cancelled",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        with mock.patch.object(subprocess, "Popen") as popen_mock:
            rc = dc.run_supervisor(self.delegations, jid, 1, cmd_file, expected_run_id=run_id)
        self.assertEqual(rc, 0)
        self.assertEqual(popen_mock.call_count, 0)

    # --- R4 #2 (P0 #2): Atomic Unix turn/start lock + unconfirmed in-flight submit guard ---

    def test_r4_p0_2_unix_stop_before_send_vs_die_after_send_before_turn_id(self) -> None:
        sock_tmp = tempfile.TemporaryDirectory(prefix="a2c-r4p02-")
        self.addCleanup(sock_tmp.cleanup)
        d_sock = Path(sock_tmp.name) / "r4p02.sock"

        # Custom daemon that can: (a) report idle+turns=[] on thread/read after drop_on_turn_start,
        # and (b) later materialize the queued turn in completed state!
        class _QueuedSubmitDaemon(_R2MockUnixDaemon):
            def __init__(self, sock_path: Path) -> None:
                super().__init__(sock_path)
                self.override_idle_empty_on_drop = False
                self.custom_turns: Optional[list] = None
                self.on_thread_start_hook = None

            def _dispatch(self, conn: socket.socket, req: dict) -> None:
                method = req.get("method")
                req_id = req.get("id")
                if method == "thread/start":
                    if self.on_thread_start_hook is not None:
                        self.on_thread_start_hook()
                    self._send(
                        conn,
                        {
                            "id": req_id,
                            "result": {"thread": {"id": self.thread_id, "turns": []}},
                        },
                    )
                    return
                if method == "thread/read":
                    with self._lock:
                        self.thread_read_calls += 1
                        tst = self.thread_status
                        tid = self.thread_id
                        turns = (
                            list(self.custom_turns)
                            if self.custom_turns is not None
                            else list(self.turns)
                        )
                    self._send(
                        conn,
                        {
                            "id": req_id,
                            "result": {
                                "thread": {
                                    "id": tid,
                                    "status": (
                                        {"type": tst, "activeFlags": []}
                                        if tst == "active"
                                        else {"type": tst}
                                    ),
                                    "turns": turns,
                                }
                            },
                        },
                    )
                    return
                if method == "turn/start" and self.override_idle_empty_on_drop:
                    with self._lock:
                        self.turn_start_calls += 1
                        # Simulate queued turn/start on daemon: thread/read still sees idle + []!
                        self.thread_status = "idle"
                        self.custom_turns = []
                    try:
                        conn.close()
                    except OSError:
                        pass
                    return
                super()._dispatch(conn, req)

        daemon = _QueuedSubmitDaemon(d_sock)
        unix_url = daemon.start()
        self.addCleanup(daemon.stop)

        # (a) Stop arrives BEFORE turn/start send -> clean abort, 0 turn/start sent, confirmed & unlocked!
        repo_a = _make_git_repo(self.root / "repo-r4p02a")
        jid_a = f"cdx-r4-p02-stop-before-send-{uuid.uuid4().hex[:8]}"
        run_a = "r1-sbs"
        jdir_a = dc.job_dir_for(self.delegations, jid_a)
        jdir_a.mkdir(parents=True, exist_ok=True)
        prompt_a = jdir_a / "round-1-prompt.txt"
        prompt_a.write_text("stop before turn/start", encoding="utf-8")
        cmd_a = jdir_a / "round-1-cmd.json"
        dc.atomic_write_json(
            cmd_a,
            {
                "backend": "app-server",
                "appServerUrl": unix_url,
                "cwd": str(repo_a),
                "workDir": str(repo_a),
                "promptFile": str(prompt_a),
                "resultFile": str(jdir_a / "round-1-result.json"),
                "eventsFile": str(jdir_a / "round-1-events.jsonl"),
                "streamFile": str(jdir_a / "stream.jsonl"),
                "stderrFile": str(jdir_a / "round-1-stderr.log"),
                "timingsFile": str(jdir_a / "round-1-timings.json"),
                "mode": "yolo",
                "repoRoot": str(repo_a),
                "isWorktree": False,
                "managedWorktree": False,
                "round": 1,
                "runId": run_a,
            },
        )
        dc.acquire_repo_lock(
            self.delegations,
            str(repo_a),
            jid_a,
            owner_pid=os.getpid(),
            round_num=1,
            run_id=run_a,
            backend="app-server",
            app_server_url=unix_url,
        )
        lock_a, _ = dc.repo_lock_paths(self.delegations, str(repo_a))
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_a),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "appServerUrl": unix_url,
                "jobId": jid_a,
                "repoRoot": str(repo_a),
                "workDir": str(repo_a),
                "isWorktree": False,
                "round": 1,
                "runId": run_a,
                "state": "starting",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )

        def _cancel_right_after_thread_start() -> None:
            def _mark_c(disk):
                disk["state"] = "cancelled"
                return disk

            dc.update_manifest_locked(self.delegations, jid_a, _mark_c)

        daemon.on_thread_start_hook = _cancel_right_after_thread_start
        try:
            rc_a = dc.run_supervisor(self.delegations, jid_a, 1, cmd_a, expected_run_id=run_a)
        finally:
            daemon.on_thread_start_hook = None
        self.assertEqual(rc_a, 0)
        self.assertEqual(daemon.turn_start_calls, 0)
        ma = dc.read_json_file(dc.manifest_path_for(self.delegations, jid_a)) or {}
        self.assertEqual(ma.get("state"), "cancelled")
        self.assertIs(ma.get("remoteTurnConfirmedTerminal"), True)
        self.assertIs(ma.get("remoteTurnSubmitUncertain"), False)
        self.assertFalse(lock_a.exists())

        # (b) Supervisor disconnects AFTER turn/start bytes sent, BEFORE turnId response,
        # while thread/read returns idle + turns=[] -> MUST stay unconfirmed, keep lock, return non-zero!
        repo_b = _make_git_repo(self.root / "repo-r4p02b")
        jid_b = f"cdx-r4-p02-uncertain-submit-{uuid.uuid4().hex[:8]}"
        run_b = "r1-uncsub"
        jdir_b = dc.job_dir_for(self.delegations, jid_b)
        jdir_b.mkdir(parents=True, exist_ok=True)
        prompt_b = jdir_b / "round-1-prompt.txt"
        prompt_b.write_text("die after turn/start bytes sent", encoding="utf-8")
        cmd_b = jdir_b / "round-1-cmd.json"
        dc.atomic_write_json(
            cmd_b,
            {
                "backend": "app-server",
                "appServerUrl": unix_url,
                "cwd": str(repo_b),
                "workDir": str(repo_b),
                "promptFile": str(prompt_b),
                "resultFile": str(jdir_b / "round-1-result.json"),
                "eventsFile": str(jdir_b / "round-1-events.jsonl"),
                "streamFile": str(jdir_b / "stream.jsonl"),
                "stderrFile": str(jdir_b / "round-1-stderr.log"),
                "timingsFile": str(jdir_b / "round-1-timings.json"),
                "mode": "yolo",
                "repoRoot": str(repo_b),
                "isWorktree": False,
                "managedWorktree": False,
                "round": 1,
                "runId": run_b,
            },
        )
        dc.acquire_repo_lock(
            self.delegations,
            str(repo_b),
            jid_b,
            owner_pid=os.getpid(),
            round_num=1,
            run_id=run_b,
            backend="app-server",
            app_server_url=unix_url,
        )
        lock_b, _ = dc.repo_lock_paths(self.delegations, str(repo_b))
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_b),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "appServerUrl": unix_url,
                "jobId": jid_b,
                "repoRoot": str(repo_b),
                "workDir": str(repo_b),
                "isWorktree": False,
                "round": 1,
                "runId": run_b,
                "state": "starting",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )
        daemon.override_idle_empty_on_drop = True
        try:
            dc.run_supervisor(self.delegations, jid_b, 1, cmd_b, expected_run_id=run_b)
        finally:
            daemon.override_idle_empty_on_drop = False

        # Clear supervisorPid to a dead PID so cancel/takeover does not signal test process
        def _dead_sup(disk):
            disk["supervisorPid"] = 99999999
            disk["supervisorPidStartTime"] = "utc-v1:Mon Jan 01 00:00:00 2020"
            return disk

        dc.update_manifest_locked(self.delegations, jid_b, _dead_sup)
        dc.update_repo_lock_pids(
            self.delegations,
            str(repo_b),
            jid_b,
            supervisor_pid=99999999,
            supervisor_pid_start_time="utc-v1:Mon Jan 01 00:00:00 2020",
            expected_round=1,
            expected_run_id=run_b,
        )

        mb = dc.read_json_file(dc.manifest_path_for(self.delegations, jid_b)) or {}
        self.assertEqual(mb.get("state"), "failed")
        self.assertIsNone(mb.get("lastTurnId"))
        self.assertIs(mb.get("remoteTurnConfirmedTerminal"), False)
        self.assertIs(mb.get("remoteTurnSubmitUncertain"), True)
        self.assertEqual(mb.get("preSubmitTurnIds"), [])
        self.assertTrue(lock_b.exists(), "Repo lock MUST remain held while in-flight submit is unconfirmed!")

        # cancel MUST stay unconfirmed (idle + turns=[] cannot exclude queued turn/start), keep lock, return 1!
        out_cb: list = []
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "_emit_json", side_effect=out_cb.append),
        ):
            rc_cb = dc.cmd_cancel(dc.build_parser().parse_args(["cancel", jid_b]))
        self.assertEqual(rc_cb, 1)
        self.assertEqual(out_cb[-1]["error"], "remote_turn_not_confirmed_stopped")
        self.assertIn("in_flight_submit_unconfirmed", out_cb[-1]["message"])
        self.assertTrue(lock_b.exists())

        # takeover --exec MUST also refuse and keep lock!
        out_tb: list = []
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "_emit_json", side_effect=out_tb.append),
            mock.patch.object(os, "execvpe") as exec_mock,
        ):
            rc_tb = dc.cmd_takeover(dc.build_parser().parse_args(["takeover", jid_b, "--exec"]))
        self.assertEqual(rc_tb, 1)
        self.assertEqual(out_tb[-1]["error"], "remote_turn_not_confirmed_stopped")
        self.assertEqual(exec_mock.call_count, 0)
        self.assertTrue(lock_b.exists())

        # Another job trying to acquire the repo lock MUST be blocked!
        with self.assertRaises(dc.RepoLockError):
            dc.acquire_repo_lock(self.delegations, str(repo_b), "cdx-other-job", round_num=1, run_id="r1-other")

        # (c) Once daemon observes the new turn in completed/interrupted state -> confirmed & lock released!
        daemon.thread_status = "idle"
        daemon.custom_turns = [{"id": "turn_queued_materialized_1", "status": "interrupted", "items": []}]
        out_tb2: list = []
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "_emit_json", side_effect=out_tb2.append),
        ):
            rc_tb2 = dc.cmd_takeover(dc.build_parser().parse_args(["takeover", jid_b]))
        self.assertEqual(rc_tb2, 0)
        self.assertTrue(out_tb2[-1]["childStopped"])
        state = dc.read_json_file(lock_b)
        self.assertIsNone(state["writer"])
        self.assertEqual(state["takeover"]["kind"], "manual")
        mb2 = dc.read_json_file(dc.manifest_path_for(self.delegations, jid_b)) or {}
        self.assertIs(mb2.get("remoteTurnConfirmedTerminal"), True)
        self.assertIs(mb2.get("remoteTurnSubmitUncertain"), False)
        self.assertIs(mb2.get("stopPending"), False)

    # --- R4 #4 (P0 #1): Read-only remote re-probe on cancel when human_takeover has unconfirmed stop ---

    def test_r4_p0_4_cancel_reprobes_human_takeover_unconfirmed_remote_stop(self) -> None:
        sock_tmp = tempfile.TemporaryDirectory(prefix="a2c-r4p04-")
        self.addCleanup(sock_tmp.cleanup)
        d_sock = Path(sock_tmp.name) / "r4p04.sock"
        daemon = _R2MockUnixDaemon(d_sock)
        daemon.thread_status = "active"
        daemon.turns = [{"id": "turn_ht_1", "status": "inProgress", "items": []}]
        unix_url = daemon.start()
        self.addCleanup(daemon.stop)

        jid = "cdx-r4-p04-ht-reprobe"
        run_id = "r1-htreprobe"
        dc.acquire_repo_lock(
            self.delegations,
            str(self.repo),
            jid,
            owner_pid=99999999,
            round_num=1,
            run_id=run_id,
            backend="app-server",
            app_server_url=unix_url,
            child_thread_id=daemon.thread_id,
        )
        dc.update_repo_lock_pids(
            self.delegations,
            str(self.repo),
            jid,
            supervisor_pid=99999999,
            supervisor_pid_start_time="utc-v1:Mon Jan 01 00:00:00 2020",
            expected_round=1,
            expected_run_id=run_id,
            active_turn_id="turn_ht_1",
            last_turn_id="turn_ht_1",
            last_turn_run_id=run_id,
            remote_turn_confirmed_terminal=False,
            stop_pending=True,
            stop_pending_run_id=run_id,
        )
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "appServerUrl": unix_url,
                "jobId": jid,
                "childThreadId": daemon.thread_id,
                "activeTurnId": "turn_ht_1",
                "lastTurnId": "turn_ht_1",
                "lastTurnRunId": run_id,
                "remoteTurnConfirmedTerminal": False,
                "remoteTurnSubmitUncertain": False,
                "stopPending": True,
                "stopPendingRunId": run_id,
                "supervisorPid": 99999999,
                "supervisorPidStartTime": "utc-v1:Mon Jan 01 00:00:00 2020",
                "childPid": None,
                "repoRoot": str(self.repo),
                "workDir": str(self.repo),
                "isWorktree": False,
                "round": 1,
                "runId": run_id,
                "state": "human_takeover",
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
                "endedAt": dc.now_iso(),
            },
        )

        # 1. While remote turn is still inProgress: cancel MUST invoke probe_unix_turn_status (count==1),
        #    refuse cancellation without signaling any PIDs, keep human_takeover, keep remoteTurnConfirmedTerminal=False, keep lock!
        orig_probe = dc.app_server_backend.probe_unix_turn_status
        probe_calls_1: list = []

        def _spy_probe_1(*pa, **pkw):
            probe_calls_1.append((pa, pkw))
            return orig_probe(*pa, **pkw)

        out1: list = []
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc.app_server_backend, "probe_unix_turn_status", side_effect=_spy_probe_1),
            mock.patch.object(dc, "terminate_pid_gracefully") as term_mock1,
            mock.patch.object(dc, "_emit_json", side_effect=out1.append),
        ):
            rc1 = dc.cmd_cancel(dc.build_parser().parse_args(["cancel", jid]))
        self.assertEqual(rc1, 1)
        self.assertEqual(len(probe_calls_1), 1)
        self.assertEqual(term_mock1.call_count, 0)
        self.assertEqual(out1[-1]["error"], "already_human_takeover")
        self.assertEqual(out1[-1]["state"], "human_takeover")
        self.assertIs(out1[-1]["remoteTurnConfirmedTerminal"], False)
        self.assertIs(out1[-1]["childStopped"], False)
        self.assertIs(out1[-1]["probeConfirmed"], False)
        self.assertTrue(lock_path.exists())
        m1 = dc.read_json_file(dc.manifest_path_for(self.delegations, jid)) or {}
        self.assertEqual(m1.get("state"), "human_takeover")
        self.assertIs(m1.get("remoteTurnConfirmedTerminal"), False)
        self.assertIs(m1.get("stopPending"), True)

        # 2. Once daemon finishes turn_ht_1: cancel STILL refuses cancellation (state stays human_takeover,
        #    exit 1, error=already_human_takeover, never signals PIDs), invokes read-only probe (count==1),
        #    updates remoteTurnConfirmedTerminal=True + stopPending=False, and releases fenced repo lock!
        daemon.thread_status = "idle"
        daemon.turns = [{"id": "turn_ht_1", "status": "completed", "items": []}]
        probe_calls_2: list = []

        def _spy_probe_2(*pa, **pkw):
            probe_calls_2.append((pa, pkw))
            return orig_probe(*pa, **pkw)

        out2: list = []
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc.app_server_backend, "probe_unix_turn_status", side_effect=_spy_probe_2),
            mock.patch.object(dc, "terminate_pid_gracefully") as term_mock2,
            mock.patch.object(dc, "_emit_json", side_effect=out2.append),
        ):
            rc2 = dc.cmd_cancel(dc.build_parser().parse_args(["cancel", jid]))
        self.assertEqual(rc2, 1)
        self.assertEqual(len(probe_calls_2), 1)
        self.assertEqual(term_mock2.call_count, 0)
        self.assertEqual(out2[-1]["error"], "already_human_takeover")
        self.assertEqual(out2[-1]["state"], "human_takeover")
        self.assertIs(out2[-1]["remoteTurnConfirmedTerminal"], True)
        self.assertIs(out2[-1]["childStopped"], True)
        self.assertIs(out2[-1]["probeConfirmed"], True)
        self.assertFalse(lock_path.exists(), "Confirmed human_takeover re-probe MUST release fenced repo lock!")
        m2 = dc.read_json_file(dc.manifest_path_for(self.delegations, jid)) or {}
        self.assertEqual(m2.get("state"), "human_takeover")
        self.assertIs(m2.get("remoteTurnConfirmedTerminal"), True)
        self.assertIs(m2.get("stopPending"), False)
        self.assertIsNone(m2.get("stopPendingRunId"))

    # --- R5 #1 (P0): Reap child inside lock if manifest write raises ENOSPC after Popen ---

    def test_r5_p0_1_reap_child_inside_lock_on_manifest_enospc_exec_and_stdio(self) -> None:
        # Part A: exec path (run_supervisor)
        repo_e = _make_git_repo(self.root / "repo-r5p01-exec")
        jid_e = "cdx-r5-p01-exec-enospc"
        run_e = "r1-exec-enospc"
        jdir_e = dc.job_dir_for(self.delegations, jid_e)
        jdir_e.mkdir(parents=True, exist_ok=True)
        prompt_e = jdir_e / "round-1-prompt.txt"
        prompt_e.write_text("trigger enospc after popen", encoding="utf-8")
        cmd_e = jdir_e / "round-1-cmd.json"
        dc.atomic_write_json(
            cmd_e,
            {
                "backend": "exec",
                "argv": [sys.executable, "-c", "import time; time.sleep(60)"],
                "cwd": str(repo_e),
                "promptFile": str(prompt_e),
                "eventsFile": str(jdir_e / "round-1-events.jsonl"),
                "stderrFile": str(jdir_e / "round-1-stderr.log"),
                "resultFile": str(jdir_e / "round-1-result.json"),
                "timingsFile": str(jdir_e / "round-1-timings.json"),
                "repoRoot": str(repo_e),
                "isWorktree": False,
                "round": 1,
                "runId": run_e,
            },
        )
        mpath_e = dc.manifest_path_for(self.delegations, jid_e)
        mlock_e = dc.manifest_lock_path_for(self.delegations, jid_e)
        dc.acquire_repo_lock(
            self.delegations, str(repo_e), jid_e, owner_pid=os.getpid(), round_num=1, run_id=run_e
        )
        dc.atomic_write_json(
            mpath_e,
            {
                "schemaVersion": 1,
                "backend": "exec",
                "jobId": jid_e,
                "repoRoot": str(repo_e),
                "workDir": str(repo_e),
                "isWorktree": False,
                "round": 1,
                "runId": run_e,
                "state": "starting",
                "childPid": None,
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )

        exec_events: list = []
        exec_procs: list = []
        real_popen = subprocess.Popen
        real_atomic_write = dc.atomic_write_json
        real_flock = dc.file_flock
        real_term = dc.terminate_pid_gracefully

        def _cleanup_procs(procs: list) -> None:
            for p in procs:
                try:
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=2.0)
                except Exception:
                    pass

        self.addCleanup(_cleanup_procs, exec_procs)

        @contextlib.contextmanager
        def _spy_flock_exec(lock_path: Path):
            is_mlock = Path(lock_path) == mlock_e
            with real_flock(lock_path):
                if is_mlock and exec_procs:
                    exec_events.append("mlock_reentered")
                elif is_mlock:
                    exec_events.append("mlock_acquired")
                try:
                    yield
                finally:
                    if is_mlock and exec_procs:
                        exec_events.append("mlock_released")

        def _spy_popen_exec(*pa, **pkw):
            proc = real_popen(*pa, **pkw)
            cmd = pa[0] if pa else pkw.get("args")
            if isinstance(cmd, list) and any("sleep(60)" in str(x) for x in cmd):
                orig_wait = proc.wait

                def _tracked_wait(*wa, **wkw):
                    exec_events.append("wait_called")
                    return orig_wait(*wa, **wkw)

                proc.wait = _tracked_wait  # type: ignore[method-assign]
                exec_procs.append(proc)
                exec_events.append("popen_returned")
            return proc

        def _spy_write_exec(path: Path, data: dict):
            if Path(path) == mpath_e and exec_procs:
                exec_events.append("manifest_write_enospc")
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_atomic_write(path, data)

        def _spy_term_exec(*ta, **tkw):
            if exec_procs:
                exec_events.append("terminate_called")
            return real_term(*ta, **tkw)

        with (
            mock.patch.object(subprocess, "Popen", side_effect=_spy_popen_exec),
            mock.patch.object(dc, "atomic_write_json", side_effect=_spy_write_exec),
            mock.patch.object(dc, "file_flock", side_effect=_spy_flock_exec),
            mock.patch.object(dc, "terminate_pid_gracefully", side_effect=_spy_term_exec),
        ):
            with self.assertRaises(OSError) as ctx_e:
                dc.run_supervisor(self.delegations, jid_e, 1, cmd_e, expected_run_id=run_e)
        self.assertEqual(ctx_e.exception.errno, errno.ENOSPC)
        self.assertEqual(len(exec_procs), 1)
        child_e = exec_procs[0]
        self.assertIsNotNone(child_e.poll(), "Exec child MUST be terminated and reaped on ENOSPC!")
        self.assertFalse(dc.is_pid_alive(child_e.pid))
        self.assertIn("terminate_called", exec_events)
        self.assertIn("wait_called", exec_events)
        self.assertIn("mlock_released", exec_events)
        self.assertLess(
            exec_events.index("terminate_called"),
            exec_events.index("mlock_released"),
            f"Child MUST be terminated BEFORE manifest lock release: {exec_events}",
        )
        self.assertLess(
            exec_events.index("wait_called"),
            exec_events.index("mlock_released"),
            f"Child MUST be waited/reaped BEFORE manifest lock release: {exec_events}",
        )
        me_disk = dc.read_json_file(mpath_e) or {}
        self.assertIsNone(me_disk.get("childPid"))

        # Part B: stdio:// app-server path (_run_app_server_supervisor's _spawn_under_lock)
        repo_s = _make_git_repo(self.root / "repo-r5p01-stdio")
        jid_s = f"cdx-r5-p01-stdio-enospc-{uuid.uuid4().hex[:8]}"
        run_s = "r1-stdio-enospc"
        jdir_s = dc.job_dir_for(self.delegations, jid_s)
        jdir_s.mkdir(parents=True, exist_ok=True)
        prompt_s = jdir_s / "round-1-prompt.txt"
        prompt_s.write_text("trigger enospc in stdio spawn_under_lock", encoding="utf-8")
        cmd_s = jdir_s / "round-1-cmd.json"
        dc.atomic_write_json(
            cmd_s,
            {
                "backend": "app-server",
                "appServerUrl": "stdio://",
                "codexBin": sys.executable,
                "cwd": str(repo_s),
                "workDir": str(repo_s),
                "promptFile": str(prompt_s),
                "eventsFile": str(jdir_s / "round-1-events.jsonl"),
                "streamFile": str(jdir_s / "stream.jsonl"),
                "stderrFile": str(jdir_s / "round-1-stderr.log"),
                "resultFile": str(jdir_s / "round-1-result.json"),
                "timingsFile": str(jdir_s / "round-1-timings.json"),
                "mode": "yolo",
                "repoRoot": str(repo_s),
                "isWorktree": False,
                "managedWorktree": False,
                "round": 1,
                "runId": run_s,
            },
        )
        mpath_s = dc.manifest_path_for(self.delegations, jid_s)
        mlock_s = dc.manifest_lock_path_for(self.delegations, jid_s)
        dc.acquire_repo_lock(
            self.delegations,
            str(repo_s),
            jid_s,
            owner_pid=os.getpid(),
            round_num=1,
            run_id=run_s,
            backend="app-server",
            app_server_url="stdio://",
        )
        dc.atomic_write_json(
            mpath_s,
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "appServerUrl": "stdio://",
                "jobId": jid_s,
                "repoRoot": str(repo_s),
                "workDir": str(repo_s),
                "isWorktree": False,
                "round": 1,
                "runId": run_s,
                "state": "starting",
                "childPid": None,
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )

        stdio_events: list = []
        stdio_procs: list = []
        enospc_injected = {"done": False}
        self.addCleanup(_cleanup_procs, stdio_procs)

        @contextlib.contextmanager
        def _spy_flock_stdio(lock_path: Path):
            is_mlock = Path(lock_path) == mlock_s
            with real_flock(lock_path):
                try:
                    yield
                finally:
                    if is_mlock and stdio_procs and "mlock_released" not in stdio_events:
                        stdio_events.append("mlock_released")

        def _spy_popen_stdio(*pa, **pkw):
            cmd = pa[0] if pa else pkw.get("args")
            if isinstance(cmd, list) and "app-server" in cmd:
                proc = real_popen(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                orig_wait = proc.wait

                def _tracked_wait(*wa, **wkw):
                    stdio_events.append("wait_called")
                    return orig_wait(*wa, **wkw)

                proc.wait = _tracked_wait  # type: ignore[method-assign]
                stdio_procs.append(proc)
                stdio_events.append("popen_returned")
                return proc
            return real_popen(*pa, **pkw)

        def _spy_write_stdio(path: Path, data: dict):
            if (
                Path(path) == mpath_s
                and stdio_procs
                and not enospc_injected["done"]
                and data.get("childPid") == stdio_procs[0].pid
            ):
                enospc_injected["done"] = True
                stdio_events.append("manifest_write_enospc")
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_atomic_write(path, data)

        def _spy_term_stdio(*ta, **tkw):
            if stdio_procs:
                stdio_events.append("terminate_called")
            return real_term(*ta, **tkw)

        with (
            mock.patch.object(subprocess, "Popen", side_effect=_spy_popen_stdio),
            mock.patch.object(dc, "atomic_write_json", side_effect=_spy_write_stdio),
            mock.patch.object(dc, "file_flock", side_effect=_spy_flock_stdio),
            mock.patch.object(dc, "terminate_pid_gracefully", side_effect=_spy_term_stdio),
        ):
            dc.run_supervisor(self.delegations, jid_s, 1, cmd_s, expected_run_id=run_s)
        self.assertTrue(enospc_injected["done"])
        self.assertEqual(len(stdio_procs), 1)
        child_s = stdio_procs[0]
        self.assertIsNotNone(child_s.poll(), "stdio:// child MUST be terminated and reaped on ENOSPC!")
        self.assertFalse(dc.is_pid_alive(child_s.pid))
        self.assertIn("terminate_called", stdio_events)
        self.assertIn("wait_called", stdio_events)
        self.assertIn("mlock_released", stdio_events)
        self.assertLess(
            stdio_events.index("terminate_called"),
            stdio_events.index("mlock_released"),
            f"stdio:// child MUST be terminated BEFORE manifest lock release: {stdio_events}",
        )
        self.assertLess(
            stdio_events.index("wait_called"),
            stdio_events.index("mlock_released"),
            f"stdio:// child MUST be waited/reaped BEFORE manifest lock release: {stdio_events}",
        )
        ms_disk = dc.read_json_file(mpath_s) or {}
        self.assertEqual(ms_disk.get("state"), "failed")
        self.assertIsNone(ms_disk.get("childPid"))

    # --- R5 #2 (P0): Never treat missing thread/resume turns as [] baseline on unix:// ---

    def test_r5_p0_2_unix_resume_missing_turns_disconnect_keeps_repo_lock(self) -> None:
        sock_tmp = tempfile.TemporaryDirectory(prefix="a2c-r5p02-")
        self.addCleanup(sock_tmp.cleanup)
        d_sock = Path(sock_tmp.name) / "r5p02.sock"

        class _ResumeMissingTurnsDaemon(_R2MockUnixDaemon):
            def __init__(self, sock_path: Path) -> None:
                super().__init__(sock_path)
                self.turn_start_dropped = False

            def _dispatch(self, conn: socket.socket, req: dict) -> None:
                method = req.get("method")
                req_id = req.get("id")
                if method == "thread/resume":
                    tid = (req.get("params") or {}).get("threadId") or self.thread_id
                    # Deliberately omit `turns` from thread/resume response!
                    self._send(conn, {"id": req_id, "result": {"thread": {"id": tid}}})
                    return
                if method == "thread/read":
                    with self._lock:
                        self.thread_read_calls += 1
                        dropped = self.turn_start_dropped
                        tid = self.thread_id
                    if not dropped:
                        # Before turn/start: simulate thread/read fallback unavailable!
                        self._send(
                            conn,
                            {
                                "id": req_id,
                                "error": {
                                    "code": -32004,
                                    "message": "thread/read temporarily unavailable",
                                },
                            },
                        )
                        return
                    # After turn/start disconnect: daemon reports idle + 1 pre-existing completed turn!
                    self._send(
                        conn,
                        {
                            "id": req_id,
                            "result": {
                                "thread": {
                                    "id": tid,
                                    "status": {"type": "idle"},
                                    "turns": [
                                        {
                                            "id": "turn_preexisting_r1",
                                            "status": "completed",
                                            "items": [],
                                        }
                                    ],
                                }
                            },
                        },
                    )
                    return
                if method == "turn/start":
                    with self._lock:
                        self.turn_start_calls += 1
                        self.turn_start_dropped = True
                    try:
                        conn.close()
                    except OSError:
                        pass
                    return
                super()._dispatch(conn, req)

        daemon = _ResumeMissingTurnsDaemon(d_sock)
        unix_url = daemon.start()
        self.addCleanup(daemon.stop)

        repo_u = _make_git_repo(self.root / "repo-r5p02-unix")
        jid_u = f"cdx-r5-p02-resume-unknown-{uuid.uuid4().hex[:8]}"
        run_u = "r2-resume-unk"
        jdir_u = dc.job_dir_for(self.delegations, jid_u)
        jdir_u.mkdir(parents=True, exist_ok=True)
        prompt_u = jdir_u / "round-2-prompt.txt"
        prompt_u.write_text("follow-up with missing turns baseline", encoding="utf-8")
        cmd_u = jdir_u / "round-2-cmd.json"
        dc.atomic_write_json(
            cmd_u,
            {
                "backend": "app-server",
                "appServerUrl": unix_url,
                "cwd": str(repo_u),
                "workDir": str(repo_u),
                "promptFile": str(prompt_u),
                "resultFile": str(jdir_u / "round-2-result.json"),
                "eventsFile": str(jdir_u / "round-2-events.jsonl"),
                "streamFile": str(jdir_u / "stream.jsonl"),
                "stderrFile": str(jdir_u / "round-2-stderr.log"),
                "timingsFile": str(jdir_u / "round-2-timings.json"),
                "mode": "yolo",
                "repoRoot": str(repo_u),
                "isWorktree": False,
                "managedWorktree": False,
                "round": 2,
                "runId": run_u,
                "resumeThreadId": daemon.thread_id,
            },
        )
        dc.acquire_repo_lock(
            self.delegations,
            str(repo_u),
            jid_u,
            owner_pid=os.getpid(),
            round_num=2,
            run_id=run_u,
            backend="app-server",
            app_server_url=unix_url,
            child_thread_id=daemon.thread_id,
        )
        lock_u, _ = dc.repo_lock_paths(self.delegations, str(repo_u))
        dc.atomic_write_json(
            dc.manifest_path_for(self.delegations, jid_u),
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "appServerUrl": unix_url,
                "jobId": jid_u,
                "childThreadId": daemon.thread_id,
                "repoRoot": str(repo_u),
                "workDir": str(repo_u),
                "isWorktree": False,
                "round": 2,
                "runId": run_u,
                "state": "starting",
                "remoteTurnConfirmedTerminal": True,
                "remoteTurnSubmitUncertain": False,
                "preSubmitTurnIds": None,
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )

        dc.run_supervisor(self.delegations, jid_u, 2, cmd_u, expected_run_id=run_u)

        # Clear supervisorPid to a dead PID so cancel/lock checks evaluate remote state cleanly
        def _dead_sup(disk: dict) -> dict:
            disk["supervisorPid"] = 99999999
            disk["supervisorPidStartTime"] = "utc-v1:Mon Jan 01 00:00:00 2020"
            return disk

        dc.update_manifest_locked(self.delegations, jid_u, _dead_sup)
        dc.update_repo_lock_pids(
            self.delegations,
            str(repo_u),
            jid_u,
            supervisor_pid=99999999,
            supervisor_pid_start_time="utc-v1:Mon Jan 01 00:00:00 2020",
            expected_round=2,
            expected_run_id=run_u,
        )

        mu = dc.read_json_file(dc.manifest_path_for(self.delegations, jid_u)) or {}
        self.assertEqual(mu.get("state"), "failed")
        self.assertIsNone(mu.get("lastTurnId"))
        self.assertIs(mu.get("remoteTurnConfirmedTerminal"), False)
        self.assertIs(mu.get("remoteTurnSubmitUncertain"), True)
        self.assertIsNone(mu.get("preSubmitTurnIds"))
        self.assertTrue(
            lock_u.exists(),
            "Repo lock MUST remain held when thread/resume omitted turns and submit was uncertain!",
        )

        # _verify_unix_remote_turn_stopped MUST refuse terminal=True with baseline_unknown
        stopped_ok, stop_err = dc._verify_unix_remote_turn_stopped(
            self.delegations, jid_u, mu, {}
        )
        self.assertFalse(stopped_ok)
        self.assertEqual(stop_err, "in_flight_submit_baseline_unknown")

        # Another job MUST still be blocked by the held repo lock
        with self.assertRaises(dc.RepoLockError):
            dc.acquire_repo_lock(
                self.delegations, str(repo_u), "cdx-r5-other", round_num=1, run_id="r1-other"
            )

        # cancel MUST refuse to unlock and report in_flight_submit_baseline_unknown
        out_c: list = []
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(dc, "_emit_json", side_effect=out_c.append),
        ):
            rc_c = dc.cmd_cancel(dc.build_parser().parse_args(["cancel", jid_u]))
        self.assertEqual(rc_c, 1)
        self.assertEqual(out_c[-1]["error"], "remote_turn_not_confirmed_stopped")
        self.assertIn("in_flight_submit_baseline_unknown", out_c[-1]["message"])
        self.assertTrue(lock_u.exists())

    # --- R6 P0 #1: Reap real /bin/sleep child inside manifest flock on lock-loss even when start_time is None ---

    def test_r6_p0_1_reap_sleep_child_inside_lock_on_lock_lost_with_unknown_start_time(self) -> None:
        sleep_bin = "/bin/sleep" if Path("/bin/sleep").exists() else (shutil.which("sleep") or "/bin/sleep")
        real_popen = subprocess.Popen
        real_flock = dc.file_flock
        real_update_lock = dc.update_repo_lock_pids
        real_get_start = dc._get_pid_start_time

        def _cleanup_procs(procs: list) -> None:
            for p in procs:
                try:
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=2.0)
                except Exception:
                    pass

        # Part A: exec path (run_supervisor)
        repo_e = _make_git_repo(self.root / "repo-r6p01-exec")
        jid_e = f"cdx-r6-p01-exec-{uuid.uuid4().hex[:8]}"
        run_e = "r1-exec-locklost"
        jdir_e = dc.job_dir_for(self.delegations, jid_e)
        jdir_e.mkdir(parents=True, exist_ok=True)
        prompt_e = jdir_e / "round-1-prompt.txt"
        prompt_e.write_text("trigger lock loss after popen with unknown start time", encoding="utf-8")
        cmd_e = jdir_e / "round-1-cmd.json"
        dc.atomic_write_json(
            cmd_e,
            {
                "backend": "exec",
                "argv": [sleep_bin, "60"],
                "cwd": str(repo_e),
                "promptFile": str(prompt_e),
                "eventsFile": str(jdir_e / "round-1-events.jsonl"),
                "stderrFile": str(jdir_e / "round-1-stderr.log"),
                "resultFile": str(jdir_e / "round-1-result.json"),
                "timingsFile": str(jdir_e / "round-1-timings.json"),
                "repoRoot": str(repo_e),
                "isWorktree": False,
                "round": 1,
                "runId": run_e,
            },
        )
        mpath_e = dc.manifest_path_for(self.delegations, jid_e)
        mlock_e = dc.manifest_lock_path_for(self.delegations, jid_e)
        lock_e, _ = dc.repo_lock_paths(self.delegations, str(repo_e))
        dc.acquire_repo_lock(
            self.delegations, str(repo_e), jid_e, owner_pid=os.getpid(), round_num=1, run_id=run_e
        )
        dc.atomic_write_json(
            mpath_e,
            {
                "schemaVersion": 1,
                "backend": "exec",
                "jobId": jid_e,
                "repoRoot": str(repo_e),
                "workDir": str(repo_e),
                "isWorktree": False,
                "round": 1,
                "runId": run_e,
                "state": "starting",
                "childPid": None,
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )

        exec_procs: list = []
        exec_events: list = []
        child_alive_at_unlock = {"alive": None}
        self.addCleanup(_cleanup_procs, exec_procs)

        @contextlib.contextmanager
        def _spy_flock_exec(lock_path: Path):
            is_mlock = Path(lock_path) == mlock_e
            with real_flock(lock_path):
                try:
                    yield
                finally:
                    if is_mlock and exec_procs and "mlock_released" not in exec_events:
                        child_alive_at_unlock["alive"] = (
                            exec_procs[0].poll() is None or dc.is_pid_alive(exec_procs[0].pid)
                        )
                        exec_events.append("mlock_released")

        def _spy_popen_exec(*pa, **pkw):
            proc = real_popen(*pa, **pkw)
            cmd = pa[0] if pa else pkw.get("args")
            if isinstance(cmd, list) and cmd == [sleep_bin, "60"]:
                orig_wait = proc.wait

                def _tracked_wait(*wa, **wkw):
                    exec_events.append("wait_called")
                    return orig_wait(*wa, **wkw)

                proc.wait = _tracked_wait  # type: ignore[method-assign]
                exec_procs.append(proc)
                exec_events.append("popen_returned")
            return proc

        def _fail_child_lock_update(*args, **kwargs):
            if kwargs.get("child_pid") is not None:
                exec_events.append("lock_update_false")
                return False
            return real_update_lock(*args, **kwargs)

        def _none_child_start_time(pid: Optional[int]) -> Optional[str]:
            if exec_procs and pid == exec_procs[0].pid:
                return None
            return real_get_start(pid)

        with (
            mock.patch.object(subprocess, "Popen", side_effect=_spy_popen_exec),
            mock.patch.object(dc, "file_flock", side_effect=_spy_flock_exec),
            mock.patch.object(dc, "update_repo_lock_pids", side_effect=_fail_child_lock_update),
            mock.patch.object(dc, "_get_pid_start_time", side_effect=_none_child_start_time),
        ):
            rc_e = dc.run_supervisor(self.delegations, jid_e, 1, cmd_e, expected_run_id=run_e)

        self.assertEqual(rc_e, 1)
        self.assertEqual(len(exec_procs), 1)
        child_e = exec_procs[0]
        self.assertIs(
            child_alive_at_unlock["alive"],
            False,
            f"Real /bin/sleep child MUST be dead BEFORE manifest flock release: {exec_events}",
        )
        self.assertIsNotNone(child_e.poll(), "Real /bin/sleep child MUST be reaped!")
        self.assertFalse(dc.is_pid_alive(child_e.pid), "Real /bin/sleep child MUST NOT survive!")
        self.assertIn("lock_update_false", exec_events)
        self.assertIn("wait_called", exec_events)
        self.assertIn("mlock_released", exec_events)
        self.assertLess(
            exec_events.index("wait_called"),
            exec_events.index("mlock_released"),
            f"Child MUST be waited/reaped BEFORE manifest lock release: {exec_events}",
        )
        me_disk = dc.read_json_file(mpath_e) or {}
        self.assertEqual(me_disk.get("state"), "failed")
        self.assertIsNone(me_disk.get("childPid"))
        self.assertTrue(
            lock_e.exists(),
            "Supervisor that lost repo lock MUST NOT delete the repo lock file!",
        )

        # Part B: stdio:// app-server path (_run_app_server_supervisor's _spawn_under_lock)
        repo_s = _make_git_repo(self.root / "repo-r6p01-stdio")
        jid_s = f"cdx-r6-p01-stdio-{uuid.uuid4().hex[:8]}"
        run_s = "r1-stdio-locklost"
        jdir_s = dc.job_dir_for(self.delegations, jid_s)
        jdir_s.mkdir(parents=True, exist_ok=True)
        prompt_s = jdir_s / "round-1-prompt.txt"
        prompt_s.write_text("trigger stdio lock loss with unknown start time", encoding="utf-8")
        cmd_s = jdir_s / "round-1-cmd.json"
        dc.atomic_write_json(
            cmd_s,
            {
                "backend": "app-server",
                "appServerUrl": "stdio://",
                "codexBin": sys.executable,
                "cwd": str(repo_s),
                "workDir": str(repo_s),
                "promptFile": str(prompt_s),
                "eventsFile": str(jdir_s / "round-1-events.jsonl"),
                "streamFile": str(jdir_s / "stream.jsonl"),
                "stderrFile": str(jdir_s / "round-1-stderr.log"),
                "resultFile": str(jdir_s / "round-1-result.json"),
                "timingsFile": str(jdir_s / "round-1-timings.json"),
                "mode": "yolo",
                "repoRoot": str(repo_s),
                "isWorktree": False,
                "managedWorktree": False,
                "round": 1,
                "runId": run_s,
            },
        )
        mpath_s = dc.manifest_path_for(self.delegations, jid_s)
        mlock_s = dc.manifest_lock_path_for(self.delegations, jid_s)
        lock_s, _ = dc.repo_lock_paths(self.delegations, str(repo_s))
        dc.acquire_repo_lock(
            self.delegations,
            str(repo_s),
            jid_s,
            owner_pid=os.getpid(),
            round_num=1,
            run_id=run_s,
            backend="app-server",
            app_server_url="stdio://",
        )
        dc.atomic_write_json(
            mpath_s,
            {
                "schemaVersion": 1,
                "backend": "app-server",
                "appServerUrl": "stdio://",
                "jobId": jid_s,
                "repoRoot": str(repo_s),
                "workDir": str(repo_s),
                "isWorktree": False,
                "round": 1,
                "runId": run_s,
                "state": "starting",
                "childPid": None,
                "startedAt": dc.now_iso(),
                "lastEventAt": dc.now_iso(),
            },
        )

        stdio_procs: list = []
        stdio_events: list = []
        stdio_alive_at_unlock = {"alive": None}
        self.addCleanup(_cleanup_procs, stdio_procs)

        @contextlib.contextmanager
        def _spy_flock_stdio(lock_path: Path):
            is_mlock = Path(lock_path) == mlock_s
            with real_flock(lock_path):
                try:
                    yield
                finally:
                    if is_mlock and stdio_procs and "mlock_released" not in stdio_events:
                        stdio_alive_at_unlock["alive"] = (
                            stdio_procs[0].poll() is None or dc.is_pid_alive(stdio_procs[0].pid)
                        )
                        stdio_events.append("mlock_released")

        def _spy_popen_stdio(*pa, **pkw):
            cmd = pa[0] if pa else pkw.get("args")
            if isinstance(cmd, list) and "app-server" in cmd:
                proc = real_popen(
                    [sleep_bin, "60"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                orig_wait = proc.wait

                def _tracked_wait(*wa, **wkw):
                    stdio_events.append("wait_called")
                    return orig_wait(*wa, **wkw)

                proc.wait = _tracked_wait  # type: ignore[method-assign]
                stdio_procs.append(proc)
                stdio_events.append("popen_returned")
                return proc
            return real_popen(*pa, **pkw)

        def _fail_stdio_child_lock_update(*args, **kwargs):
            if kwargs.get("child_pid") is not None:
                stdio_events.append("lock_update_false")
                return False
            return real_update_lock(*args, **kwargs)

        def _none_stdio_child_start_time(pid: Optional[int]) -> Optional[str]:
            if stdio_procs and pid == stdio_procs[0].pid:
                return None
            return real_get_start(pid)

        with (
            mock.patch.object(subprocess, "Popen", side_effect=_spy_popen_stdio),
            mock.patch.object(dc, "file_flock", side_effect=_spy_flock_stdio),
            mock.patch.object(dc, "update_repo_lock_pids", side_effect=_fail_stdio_child_lock_update),
            mock.patch.object(dc, "_get_pid_start_time", side_effect=_none_stdio_child_start_time),
        ):
            rc_s = dc.run_supervisor(self.delegations, jid_s, 1, cmd_s, expected_run_id=run_s)

        self.assertEqual(rc_s, 1)
        self.assertEqual(len(stdio_procs), 1)
        child_s = stdio_procs[0]
        self.assertIs(
            stdio_alive_at_unlock["alive"],
            False,
            f"stdio:// /bin/sleep child MUST be dead BEFORE manifest flock release: {stdio_events}",
        )
        self.assertIsNotNone(child_s.poll(), "stdio:// /bin/sleep child MUST be reaped!")
        self.assertFalse(dc.is_pid_alive(child_s.pid), "stdio:// /bin/sleep child MUST NOT survive!")
        self.assertIn("lock_update_false", stdio_events)
        self.assertIn("wait_called", stdio_events)
        self.assertIn("mlock_released", stdio_events)
        self.assertLess(
            stdio_events.index("wait_called"),
            stdio_events.index("mlock_released"),
            f"stdio:// child MUST be waited/reaped BEFORE manifest lock release: {stdio_events}",
        )
        ms_disk = dc.read_json_file(mpath_s) or {}
        self.assertEqual(ms_disk.get("state"), "failed")
        self.assertIn("Repo lock ownership lost", str(ms_disk.get("errorSummary")))
        self.assertIsNone(ms_disk.get("childPid"))
        self.assertTrue(
            lock_s.exists(),
            "stdio:// supervisor that lost repo lock MUST NOT delete the repo lock file!",
        )


class TestRepeatedFileEditsTelemetry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.delegations = self.root / "delegations"
        self.delegations.mkdir()

        # Primary Git repo
        self.repo = self.root / "repo-main"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(self.repo), check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=str(self.repo),
            check=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"],
            cwd=str(self.repo),
            check=True,
        )
        (self.repo / "src").mkdir()
        (self.repo / "src" / "alpha.py").write_text("x = 1\n", encoding="utf-8")
        (self.repo / "src" / "beta.py").write_text("y = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(self.repo), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(self.repo), check=True)

        # Linked Git worktree sharing the same git common dir
        self.worktree = self.root / "repo-wt"
        subprocess.run(
            ["git", "worktree", "add", "-q", "--detach", str(self.worktree)],
            cwd=str(self.repo),
            check=True,
        )

        # Second unrelated Git repo
        self.other_repo = self.root / "repo-other"
        self.other_repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(self.other_repo), check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=str(self.other_repo),
            check=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"],
            cwd=str(self.other_repo),
            check=True,
        )
        (self.other_repo / "src").mkdir()
        (self.other_repo / "src" / "alpha.py").write_text("z = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(self.other_repo), check=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", "init"],
            cwd=str(self.other_repo),
            check=True,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_job(
        self,
        job_id: str,
        *,
        parent_id: Optional[str],
        root_id: Optional[str],
        repo_root: Path,
        work_dir: Optional[Path] = None,
        changed_files: Optional[List[str]] = None,
        legacy_result_files: Optional[List[str]] = None,
        started_at: str,
        ended_at: str,
        state: str = "done",
        include_common_dir: bool = True,
    ) -> Dict[str, Any]:
        wd = work_dir or repo_root
        jdir = dc.job_dir_for(self.delegations, job_id)
        jdir.mkdir(parents=True, exist_ok=True)
        rpath = jdir / "round-1-result.json"
        m: Dict[str, Any] = {
            "schemaVersion": 1,
            "harness": "agy2codex",
            "backend": "app-server",
            "jobId": job_id,
            "parentConversationId": parent_id,
            "rootConversationId": root_id,
            "repoRoot": str(repo_root),
            "workDir": str(wd),
            "isWorktree": wd != repo_root,
            "managedWorktree": False,
            "state": state,
            "round": 1,
            "runId": "r1-test",
            "committedResultRunId": "r1-test" if state in dc.VALID_RESULT_STATUSES else None,
            "startedAt": started_at,
            "endedAt": ended_at,
            "lastEventAt": ended_at,
            "jobDir": str(jdir),
            "resultPath": str(rpath),
        }
        if include_common_dir:
            m["repoCommonDir"] = dc.detect_git_common_dir(str(wd), str(repo_root))
        if changed_files is not None:
            m["changedFiles"] = changed_files
        if legacy_result_files is not None:
            # Genuine legacy manifests predate fenced v2 commits.
            m.pop("runId")
            m.pop("committedResultRunId")
            res_payload = {
                "status": state,
                "summary": "ok",
                "files_changed": legacy_result_files,
                "verification": [],
                "question_for_parent": None,
                "options": [],
                "blocker_reason": None,
            }
            dc.atomic_write_json(rpath, res_payload)
            dc.atomic_write_json(jdir / "result.json", res_payload)
        dc.atomic_write_json(dc.manifest_path_for(self.delegations, job_id), m)
        return m

    def test_spans_worktrees_skips_readonly_and_handles_interleaved_tracks(self) -> None:
        self.assertEqual(dc.DEFAULT_REPEATED_FILE_EDITS_THRESHOLD, 3)

        m1 = self._write_job(
            "cdx-20261217-010000-000001",
            parent_id="worker-a",
            root_id="root-session-1",
            repo_root=self.repo,
            changed_files=["./src/alpha.py"],
            started_at="2026-12-17T01:00:00.000Z",
            ended_at="2026-12-17T01:05:00.000Z",
        )
        # First modifying job -> no repeated edits yet
        self.assertIsNone(dc.compute_repeated_file_edits(self.delegations, m1))

        # Interleaved read-only review job (0 files) under Coordinator
        m_rev = self._write_job(
            "cdx-20261217-010600-000002",
            parent_id="root-session-1",
            root_id="root-session-1",
            repo_root=self.repo,
            changed_files=[],
            started_at="2026-12-17T01:06:00.000Z",
            ended_at="2026-12-17T01:10:00.000Z",
        )
        self.assertIsNone(dc.compute_repeated_file_edits(self.delegations, m_rev))

        # Second modifying job from a different Swarm worker inside a linked Git worktree
        # using an absolute path inside the worktree: below default threshold=3!
        m2 = self._write_job(
            "cdx-20261217-011100-000003",
            parent_id="worker-b",
            root_id="root-session-1",
            repo_root=self.worktree,
            work_dir=self.worktree,
            changed_files=[str(self.worktree / "src" / "alpha.py")],
            started_at="2026-12-17T01:11:00.000Z",
            ended_at="2026-12-17T01:15:00.000Z",
        )
        self.assertIsNone(dc.compute_repeated_file_edits(self.delegations, m2))

        # Explicit env threshold=2 still surfaces count=2
        with mock.patch.dict(os.environ, {"AGY2CODEX_REPEATED_FILE_EDITS_THRESHOLD": "2"}):
            rep2 = dc.compute_repeated_file_edits(self.delegations, m2)
            self.assertIsNotNone(rep2)
            assert rep2 is not None
            self.assertEqual(rep2["threshold"], 2)
            self.assertEqual(rep2["scope"], "root_session_repo")
            self.assertEqual(len(rep2["files"]), 1)
            self.assertEqual(rep2["files"][0]["path"], "src/alpha.py")
            self.assertEqual(rep2["files"][0]["consecutiveJobs"], 2)
            self.assertEqual(rep2["files"][0]["recentJobs"], 2)
            self.assertEqual(
                rep2["files"][0]["jobIds"],
                ["cdx-20261217-010000-000001", "cdx-20261217-011100-000003"],
            )

        # Interleaved parallel track modifying an unrelated file src/beta.py
        m3 = self._write_job(
            "cdx-20261217-011600-000004",
            parent_id="worker-c",
            root_id="root-session-1",
            repo_root=self.repo,
            changed_files=["src/beta.py"],
            started_at="2026-12-17T01:16:00.000Z",
            ended_at="2026-12-17T01:18:00.000Z",
        )
        self.assertIsNone(dc.compute_repeated_file_edits(self.delegations, m3))

        # Third edit to src/alpha.py after the interleaved parallel track triggers default threshold=3!
        m4 = self._write_job(
            "cdx-20261217-011900-000005",
            parent_id="worker-b",
            root_id="root-session-1",
            repo_root=self.worktree,
            work_dir=self.worktree,
            changed_files=["src/alpha.py"],
            started_at="2026-12-17T01:19:00.000Z",
            ended_at="2026-12-17T01:22:00.000Z",
        )
        rep4 = dc.compute_repeated_file_edits(self.delegations, m4)
        self.assertIsNotNone(rep4)
        assert rep4 is not None
        self.assertEqual(rep4["threshold"], 3)
        self.assertEqual(rep4["files"][0]["path"], "src/alpha.py")
        self.assertEqual(rep4["files"][0]["recentJobs"], 3)
        self.assertEqual(rep4["files"][0]["consecutiveJobs"], 1)
        self.assertEqual(
            rep4["files"][0]["jobIds"],
            [
                "cdx-20261217-010000-000001",
                "cdx-20261217-011100-000003",
                "cdx-20261217-011900-000005",
            ],
        )

    def test_legacy_result_fallback_isolation_and_env_threshold(self) -> None:
        # Legacy manifest without changedFiles or repoCommonDir (falls back to result.json + git common dir)
        self._write_job(
            "cdx-20261217-020000-000001",
            parent_id="sess-a",
            root_id="sess-a",
            repo_root=self.repo,
            changed_files=None,
            legacy_result_files=["src/alpha.py"],
            started_at="2026-12-17T02:00:00.000Z",
            ended_at="2026-12-17T02:01:00.000Z",
            include_common_dir=False,
        )
        # Unrelated session & unrelated repo should never bleed in
        self._write_job(
            "cdx-20261217-020200-000002",
            parent_id="sess-other",
            root_id="sess-other",
            repo_root=self.repo,
            changed_files=["src/alpha.py"],
            started_at="2026-12-17T02:02:00.000Z",
            ended_at="2026-12-17T02:03:00.000Z",
        )
        self._write_job(
            "cdx-20261217-020400-000003",
            parent_id="sess-a",
            root_id="sess-a",
            repo_root=self.other_repo,
            changed_files=["src/alpha.py"],
            started_at="2026-12-17T02:04:00.000Z",
            ended_at="2026-12-17T02:05:00.000Z",
        )
        # Standalone job with no parent/root conversation ID -> always None
        m_standalone = self._write_job(
            "cdx-20261217-020530-000004",
            parent_id=None,
            root_id=None,
            repo_root=self.repo,
            changed_files=["src/alpha.py"],
            started_at="2026-12-17T02:05:30.000Z",
            ended_at="2026-12-17T02:05:45.000Z",
        )
        self.assertIsNone(dc.compute_repeated_file_edits(self.delegations, m_standalone))

        m2 = self._write_job(
            "cdx-20261217-020600-000005",
            parent_id="sess-a",
            root_id="sess-a",
            repo_root=self.worktree,
            work_dir=self.worktree,
            changed_files=["src/alpha.py"],
            started_at="2026-12-17T02:06:00.000Z",
            ended_at="2026-12-17T02:07:00.000Z",
        )
        # Count=2 is below default threshold=3
        self.assertIsNone(dc.compute_repeated_file_edits(self.delegations, m2))

        m3 = self._write_job(
            "cdx-20261217-020800-000006",
            parent_id="sess-a",
            root_id="sess-a",
            repo_root=self.worktree,
            work_dir=self.worktree,
            changed_files=["src/alpha.py"],
            started_at="2026-12-17T02:08:00.000Z",
            ended_at="2026-12-17T02:09:00.000Z",
        )
        rep = dc.compute_repeated_file_edits(self.delegations, m3)
        self.assertIsNotNone(rep)
        assert rep is not None
        self.assertEqual(rep["threshold"], 3)
        self.assertEqual(
            rep["files"][0]["jobIds"],
            [
                "cdx-20261217-020000-000001",
                "cdx-20261217-020600-000005",
                "cdx-20261217-020800-000006",
            ],
        )

        # Threshold env override: 4 suppresses count=3; 2 lowers to 2; 0 disables completely
        with mock.patch.dict(os.environ, {"AGY2CODEX_REPEATED_FILE_EDITS_THRESHOLD": "4"}):
            self.assertIsNone(dc.compute_repeated_file_edits(self.delegations, m3))
        with mock.patch.dict(os.environ, {"AGY2CODEX_REPEATED_FILE_EDITS_THRESHOLD": "2"}):
            rep_env2 = dc.compute_repeated_file_edits(self.delegations, m2)
            self.assertIsNotNone(rep_env2)
            assert rep_env2 is not None
            self.assertEqual(rep_env2["threshold"], 2)
        with mock.patch.dict(os.environ, {"AGY2CODEX_REPEATED_FILE_EDITS_THRESHOLD": "0"}):
            self.assertIsNone(dc.compute_repeated_file_edits(self.delegations, m3))

    def test_cmd_wait_and_cmd_status_surface_repeated_file_edits(self) -> None:
        self._write_job(
            "cdx-20261217-030000-000001",
            parent_id="sess-cli",
            root_id="sess-cli",
            repo_root=self.repo,
            changed_files=["src/alpha.py"],
            legacy_result_files=["src/alpha.py"],
            started_at="2026-12-17T03:00:00.000Z",
            ended_at="2026-12-17T03:01:00.000Z",
        )
        self._write_job(
            "cdx-20261217-030200-000002",
            parent_id="sess-cli",
            root_id="sess-cli",
            repo_root=self.worktree,
            work_dir=self.worktree,
            changed_files=["src/alpha.py"],
            legacy_result_files=["src/alpha.py"],
            started_at="2026-12-17T03:02:00.000Z",
            ended_at="2026-12-17T03:03:00.000Z",
        )

        # At 2 edits (below default threshold=3): repeatedFileEdits is None and stderr is empty
        with mock.patch.dict(os.environ, {"AGY2CODEX_DIR": str(self.delegations)}):
            buf_wait2 = io.StringIO()
            err_wait2 = io.StringIO()
            with contextlib.redirect_stdout(buf_wait2), contextlib.redirect_stderr(err_wait2):
                rc_w2 = dc.main(["wait", "cdx-20261217-030200-000002", "--timeout", "5"])
            self.assertEqual(rc_w2, 0)
            w2_out = json.loads(buf_wait2.getvalue())
            self.assertIsNone(w2_out.get("repeatedFileEdits"))
            self.assertEqual(err_wait2.getvalue().strip(), "")

        # Third edit triggers default threshold=3 and emits single-line notice to stderr ONLY
        self._write_job(
            "cdx-20261217-030400-000003",
            parent_id="sess-cli",
            root_id="sess-cli",
            repo_root=self.worktree,
            work_dir=self.worktree,
            changed_files=["src/alpha.py"],
            legacy_result_files=["src/alpha.py"],
            started_at="2026-12-17T03:04:00.000Z",
            ended_at="2026-12-17T03:05:00.000Z",
        )

        with mock.patch.dict(os.environ, {"AGY2CODEX_DIR": str(self.delegations)}):
            buf_status = io.StringIO()
            with contextlib.redirect_stdout(buf_status):
                rc_st = dc.main(["status", "cdx-20261217-030400-000003"])
            self.assertEqual(rc_st, 0)
            st_out = json.loads(buf_status.getvalue())
            self.assertIsNotNone(st_out.get("repeatedFileEdits"))
            self.assertEqual(st_out["repeatedFileEdits"]["threshold"], 3)
            self.assertEqual(st_out["repeatedFileEdits"]["files"][0]["path"], "src/alpha.py")
            self.assertEqual(st_out["repeatedFileEdits"]["files"][0]["consecutiveJobs"], 3)

            buf_wait = io.StringIO()
            err_wait = io.StringIO()
            with contextlib.redirect_stdout(buf_wait), contextlib.redirect_stderr(err_wait):
                rc_w = dc.main(["wait", "cdx-20261217-030400-000003", "--timeout", "5"])
            self.assertEqual(rc_w, 0)
            # stdout MUST remain a single pure JSON object
            w_out = json.loads(buf_wait.getvalue())
            self.assertIsNotNone(w_out.get("repeatedFileEdits"))
            self.assertEqual(w_out["repeatedFileEdits"]["threshold"], 3)
            self.assertEqual(w_out["repeatedFileEdits"]["files"][0]["path"], "src/alpha.py")
            self.assertEqual(w_out["repeatedFileEdits"]["files"][0]["consecutiveJobs"], 3)
            stderr_lines = [ln for ln in err_wait.getvalue().splitlines() if ln.strip()]
            self.assertEqual(len(stderr_lines), 1)
            self.assertEqual(
                stderr_lines[0],
                "[agy2codex] repeatedFileEdits: 1 file(s) modified across >=3 recent jobs (top: src/alpha.py recent=3 consecutive=3)",
            )


class TestReadonlyModeAndCleanupCLI(unittest.TestCase):
    """End-to-end CLI tests for --mode readonly and targeted/worktree-only/force cleanup."""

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
                            ],
                        },
                        {
                            "slug": "gpt-6.2-sol",
                            "display_name": "GPT-6.2-Sol",
                            "visibility": "list",
                            "priority": 2,
                            "default_reasoning_level": "low",
                            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.repo = _make_git_repo(self.root / "repo")
        self.mock_codex = _write_executable(self.root / "dual-mock-codex", DUAL_MOCK_CODEX_SCRIPT)
        self.rpc_log = self.root / "rpc.jsonl"
        self.base_env = os.environ.copy()
        for k in list(self.base_env.keys()):
            if k.startswith("AGY2CODEX_") or k.startswith("DELEGATE_CODEX_"):
                self.base_env.pop(k, None)
        self.base_env.update(
            {
                "CODEX_BIN": str(self.mock_codex),
                "CODEX_HOME": str(self.codex_home),
                "AGY2CODEX_DIR": str(self.delegations),
                "MOCK_RPC_LOG": str(self.rpc_log),
                "ANTIGRAVITY_CONVERSATION_ID": "agy-conv-ro",
                "ANTIGRAVITY_ROOT_CONVERSATION_ID": "agy-root-ro",
            }
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_cli(
        self, *args: str, env_override: Optional[dict] = None
    ) -> Tuple[int, dict]:
        env = dict(self.base_env)
        if env_override:
            env.update(env_override)
        proc = subprocess.run(
            [sys.executable, str(SRC_DIR / "agy2codex.py"), *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        data = json.loads(proc.stdout) if proc.stdout.strip() else {}
        return proc.returncode, data

    def _read_rpcs(self) -> list:
        if not self.rpc_log.is_file():
            return []
        return [
            json.loads(ln)
            for ln in self.rpc_log.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]

    def test_readonly_concurrent_lock_free_and_writer_lock_isolation(self) -> None:
        # 1. Start a live writer job holding the repo single-writer lock on self.repo
        rc_w, writer = self._run_cli(
            "start",
            "--repo",
            str(self.repo),
            "--backend",
            "app-server",
            "--mode",
            "yolo",
            "--prompt",
            "MODE:WAIT_INTERRUPT writer holding repo lock",
            "--start-wait",
            "5",
        )
        self.assertEqual(rc_w, 0, writer)
        writer_id = writer["jobId"]
        lock_path, _ = dc.repo_lock_paths(self.delegations, str(self.repo))
        self.assertTrue(lock_path.is_file())
        writer_lock_before = dc.read_json_file(lock_path)["writer"]
        assert writer_lock_before is not None
        self.assertEqual(writer_lock_before["jobId"], writer_id)

        try:
            # Verify another writer IS still blocked by repo_locked
            rc_w2, blocked_w2 = self._run_cli(
                "start",
                "--repo",
                str(self.repo),
                "--backend",
                "app-server",
                "--mode",
                "workspace",
                "--prompt",
                "second writer should fail",
            )
            self.assertEqual(rc_w2, 2, blocked_w2)
            self.assertEqual(blocked_w2["error"], "repo_locked")
            self.assertEqual(blocked_w2["blockingJobId"], writer_id)

            # 2. Start TWO concurrent --mode readonly jobs on the SAME checkout (no --worktree!)
            rc_r1, ro1 = self._run_cli(
                "start",
                "--repo",
                str(self.repo),
                "--backend",
                "app-server",
                "--mode",
                "readonly",
                "--prompt",
                "MODE:WAIT_INTERRUPT readonly audit 1",
                "--start-wait",
                "5",
            )
            self.assertEqual(rc_r1, 0, ro1)
            self.assertEqual(ro1["mode"], "readonly")
            self.assertFalse(ro1["isWorktree"])
            ro1_id = ro1["jobId"]

            rc_r2, ro2 = self._run_cli(
                "start",
                "--repo",
                str(self.repo),
                "--backend",
                "app-server",
                "--mode",
                "readonly",
                "--prompt",
                "readonly audit 2 quick",
                "--start-wait",
                "5",
            )
            self.assertEqual(rc_r2, 0, ro2)
            self.assertEqual(ro2["mode"], "readonly")
            ro2_id = ro2["jobId"]

            # Wait for ro2 to finish while ro1 and writer are STILL running
            rc_wait2, wait2 = self._run_cli("wait", ro2_id, "--timeout", "15")
            self.assertEqual(rc_wait2, 0, wait2)
            self.assertEqual(wait2["state"], "done")
            self.assertEqual(wait2["manifest"]["mode"], "readonly")

            # Verify writer's lock was NEVER touched or released by ro2's start/finalize
            lock_after_ro2 = dc.read_json_file(lock_path)["writer"]
            assert lock_after_ro2 is not None
            self.assertEqual(lock_after_ro2["jobId"], writer_id)
            self.assertEqual(lock_after_ro2["runId"], writer_lock_before["runId"])

            # Verify v2 protocol fields sent for readonly
            rpcs = self._read_rpcs()
            ro_thread_starts = [
                r
                for r in rpcs
                if r.get("method") == "thread/start"
                and r.get("params", {}).get("sandbox") == "read-only"
            ]
            ro_turn_starts = [
                r
                for r in rpcs
                if r.get("method") == "turn/start"
                and r.get("params", {}).get("sandboxPolicy") == {"type": "readOnly"}
            ]
            self.assertGreaterEqual(len(ro_thread_starts), 2)
            self.assertGreaterEqual(len(ro_turn_starts), 2)
            for req in ro_thread_starts + ro_turn_starts:
                self.assertEqual(req["params"]["approvalPolicy"], "never")

            # 3. Resume ro2 -> preserves mode='readonly' & runs lock-free while writer holds lock!
            rc_res2, res2 = self._run_cli(
                "resume",
                ro2_id,
                "--message",
                "follow-up readonly check",
                "--start-wait",
                "5",
            )
            self.assertEqual(rc_res2, 0, res2)
            self.assertEqual(res2["mode"], "readonly")
            self.assertEqual(res2["round"], 2)
            rc_w2_r2, wait2_r2 = self._run_cli("wait", ro2_id, "--timeout", "15")
            self.assertEqual(rc_w2_r2, 0, wait2_r2)
            self.assertEqual(wait2_r2["state"], "done")
            self.assertEqual(wait2_r2["manifest"]["mode"], "readonly")

            # Verify thread/resume also received sandbox="read-only"
            ro_resumes = [
                r
                for r in self._read_rpcs()
                if r.get("method") == "thread/resume"
                and r.get("params", {}).get("sandbox") == "read-only"
            ]
            self.assertGreaterEqual(len(ro_resumes), 1)

            # 4. Cancel ro1 while writer STILL holds repo lock -> writer lock MUST remain untouched!
            rc_c1, c1 = self._run_cli("cancel", ro1_id)
            self.assertEqual(rc_c1, 0, c1)
            self.assertEqual(c1["state"], "cancelled")
            lock_after_cancel = dc.read_json_file(lock_path)["writer"]
            assert lock_after_cancel is not None
            self.assertEqual(lock_after_cancel["jobId"], writer_id)

            # 5. Takeover on another active readonly job -> writer lock MUST remain untouched!
            rc_r3, ro3 = self._run_cli(
                "start",
                "--repo",
                str(self.repo),
                "--backend",
                "app-server",
                "--mode",
                "readonly",
                "--prompt",
                "MODE:WAIT_INTERRUPT readonly takeover test",
                "--start-wait",
                "5",
            )
            self.assertEqual(rc_r3, 0, ro3)
            rc_tk3, tk3 = self._run_cli("takeover", ro3["jobId"])
            self.assertEqual(rc_tk3, 2, tk3)
            self.assertEqual(tk3["error"], "repo_locked")
            lock_after_takeover = dc.read_json_file(lock_path)
            assert lock_after_takeover is not None
            self.assertEqual(lock_after_takeover["writer"]["jobId"], writer_id)

            self.assertIn(ro3["jobId"], lock_after_takeover["readers"])
            self.assertIsNone(lock_after_takeover["takeover"])
            self.assertEqual(self._run_cli("cancel", ro3["jobId"])[0], 0)

            # 6. Crashed readonly job reconciled via reconcile_manifest_liveness MUST NOT touch writer lock!
            crashed_ro = "cdx-20261220-090000-rodead"
            dc.atomic_write_json(
                dc.manifest_path_for(self.delegations, crashed_ro),
                {
                    "schemaVersion": 1,
                    "backend": "app-server",
                    "jobId": crashed_ro,
                    "repoRoot": str(self.repo),
                    "workDir": str(self.repo),
                    "isWorktree": False,
                    "mode": "readonly",
                    "round": 1,
                    "runId": "r1-rodead",
                    "state": "running",
                    "supervisorPid": 99999997,
                    "childPid": 99999998,
                    "startedAt": dc.now_iso(),
                    "lastEventAt": dc.now_iso(),
                },
            )
            with mock.patch.object(
                dc, "release_repo_lock", wraps=dc.release_repo_lock
            ) as spy_release:
                reconciled = dc.reconcile_manifest_liveness(self.delegations, crashed_ro)
                self.assertIsNotNone(reconciled)
                assert reconciled is not None
                self.assertEqual(reconciled["state"], "failed")
                spy_release.assert_not_called()
            self.assertEqual(dc.read_json_file(lock_path)["writer"]["jobId"], writer_id)

            # 7. --mode readonly on --backend exec also runs lock-free & preserves mode on resume!
            rc_ex, ex1 = self._run_cli(
                "start",
                "--repo",
                str(self.repo),
                "--backend",
                "exec",
                "--mode",
                "readonly",
                "--prompt",
                "exec readonly check",
                "--start-wait",
                "5",
            )
            self.assertEqual(rc_ex, 0, ex1)
            self.assertEqual(ex1["mode"], "readonly")
            rc_exw, exw = self._run_cli("wait", ex1["jobId"], "--timeout", "15")
            self.assertEqual(rc_exw, 0, exw)
            self.assertEqual(exw["state"], "done")
            cmd1 = dc.read_json_file(
                dc.job_dir_for(self.delegations, ex1["jobId"]) / "round-1-cmd.json"
            )
            assert cmd1 is not None
            self.assertIn("--sandbox", cmd1["argv"])
            self.assertIn("read-only", cmd1["argv"])
            self.assertIn('approval_policy="never"', cmd1["argv"])

            rc_exr, exr = self._run_cli(
                "resume", ex1["jobId"], "--message", "exec readonly round 2", "--start-wait", "5"
            )
            self.assertEqual(rc_exr, 0, exr)
            self.assertEqual(exr["mode"], "readonly")
            rc_exw2, exw2 = self._run_cli("wait", ex1["jobId"], "--timeout", "15")
            self.assertEqual(rc_exw2, 0, exw2)
            cmd2 = dc.read_json_file(
                dc.job_dir_for(self.delegations, ex1["jobId"]) / "round-2-cmd.json"
            )
            assert cmd2 is not None
            self.assertIn('sandbox_mode="read-only"', cmd2["argv"])
            self.assertEqual(dc.read_json_file(lock_path)["writer"]["jobId"], writer_id)
        finally:
            self._run_cli("cancel", writer_id)

    def _write_managed_wt_manifest(
        self,
        job_id: str,
        wt_path: Path,
        *,
        repo_root: Optional[Path] = None,
        repo_common_dir: Optional[str] = "__AUTO__",
        state: str = "done",
        supervisor_pid: Optional[int] = None,
        supervisor_start: Optional[str] = None,
        child_pid: Optional[int] = None,
        child_start: Optional[str] = None,
        changed_files: Optional[List[str]] = None,
        ended_at: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Path:
        rroot = repo_root if repo_root is not None else self.repo
        jdir = dc.job_dir_for(self.delegations, job_id)
        jdir.mkdir(parents=True, exist_ok=True)
        rpath = jdir / "round-1-result.json"
        res_payload = {
            "status": "done",
            "summary": "ok",
            "files_changed": changed_files or [],
            "verification": [],
            "question_for_parent": None,
            "options": [],
            "blocker_reason": None,
        }
        dc.atomic_write_json(rpath, res_payload)
        dc.atomic_write_json(jdir / "result.json", res_payload)
        ts = ended_at or dc.now_iso()
        manifest: Dict[str, Any] = {
            "schemaVersion": 1,
            "harness": "agy2codex",
            "backend": "app-server",
            "jobId": job_id,
            "parentConversationId": "sess-clean",
            "rootConversationId": "sess-clean",
            "repoRoot": str(rroot),
            "workDir": str(wt_path),
            "isWorktree": True,
            "managedWorktree": True,
            "round": 1,
            "runId": f"r1-{job_id[-6:]}",
            "committedResultRunId": f"r1-{job_id[-6:]}" if state == "done" else None,
            "state": state,
            "supervisorPid": supervisor_pid,
            "supervisorPidStartTime": supervisor_start,
            "childPid": child_pid,
            "childPidStartTime": child_start,
            "changedFiles": changed_files or [],
            "startedAt": ts,
            "endedAt": ts if state in dc.TERMINAL_STATES else None,
            "lastEventAt": ts,
            "jobDir": str(jdir),
            "resultPath": str(rpath),
        }
        if repo_common_dir == "__AUTO__":
            manifest["repoCommonDir"] = dc.detect_git_common_dir(str(wt_path), str(rroot))
        elif repo_common_dir is not None:
            manifest["repoCommonDir"] = repo_common_dir
        else:
            manifest["repoCommonDir"] = None
        if extra:
            manifest.update(extra)
        mpath = dc.manifest_path_for(self.delegations, job_id)
        dc.atomic_write_json(mpath, manifest)
        return mpath

    def test_cleanup_job_worktree_only_force_and_preserves_repeated_file_edits(self) -> None:
        self.delegations.mkdir(parents=True, exist_ok=True)
        # Create 3 finished jobs modifying the same file so repeatedFileEdits triggers (>=3)
        jid1 = "cdx-20261220-080001-wt0001"
        jid2 = "cdx-20261220-080002-wt0002"
        jid3 = "cdx-20261220-080003-wt0003"
        wt1 = dc.app_server_backend.create_managed_worktree(self.repo, self.delegations, jid1)
        wt2 = dc.app_server_backend.create_managed_worktree(self.repo, self.delegations, jid2)
        wt3 = dc.app_server_backend.create_managed_worktree(self.repo, self.delegations, jid3)

        # Make wt1 dirty with untracked .build cache AND an unreferenced detached commit!
        (wt1 / "feature.txt").write_text("merged already\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt1), "add", "feature.txt"], check=True)
        subprocess.run(["git", "-C", str(wt1), "commit", "-qm", "detached work"], check=True)
        build_cache = wt1 / ".build" / "debug"
        build_cache.mkdir(parents=True)
        (build_cache / "blob.o").write_text("cache\n", encoding="utf-8")

        m1_path = self._write_managed_wt_manifest(
            jid1, wt1, changed_files=["src/core.py"], ended_at="2026-12-20T08:00:01.000Z"
        )
        self._write_managed_wt_manifest(
            jid2, wt2, changed_files=["src/core.py"], ended_at="2026-12-20T08:00:02.000Z"
        )
        self._write_managed_wt_manifest(
            jid3, wt3, changed_files=["src/core.py"], ended_at="2026-12-20T08:00:03.000Z"
        )

        # 1. Invalid --job rejected cleanly
        rc_bad, bad = self._run_cli("cleanup", "--job", "../escape")
        self.assertEqual(rc_bad, 1)
        self.assertEqual(bad["error"], "invalid_job_id")

        # 2. Targeted --job without --force-worktree refuses dirty worktree (backwards-compatible safety)
        rc_nf, out_nf = self._run_cli(
            "cleanup", "--job", jid1, "--job", "cdx-does-not-exist", "--worktree-only"
        )
        self.assertEqual(rc_nf, 0, out_nf)
        self.assertEqual(out_nf["notFoundJobs"], ["cdx-does-not-exist"])
        self.assertEqual(out_nf["removedWorktrees"], [])
        self.assertTrue(
            any(p["jobId"] == jid1 and p["reason"] == "dirty_worktree" for p in out_nf["preservedWorktrees"]),
            out_nf,
        )
        self.assertTrue(wt1.is_dir())
        self.assertIsNone(dc.read_json_file(m1_path).get("worktreeCleanedAt"))

        # 3. --dry-run with --job --worktree-only --force-worktree is strictly read-only
        m1_bytes_before = m1_path.read_bytes()
        rc_dry, out_dry = self._run_cli(
            "cleanup",
            "--job",
            jid1,
            "--worktree-only",
            "--force-worktree",
            "--dry-run",
        )
        self.assertEqual(rc_dry, 0, out_dry)
        self.assertTrue(out_dry["dryRun"])
        self.assertTrue(out_dry["worktreeOnly"])
        self.assertTrue(out_dry["forceWorktree"])
        self.assertIn(str(wt1.resolve()), out_dry["removedWorktrees"])
        self.assertEqual(out_dry["removedJobs"], [])
        self.assertTrue(wt1.is_dir())
        self.assertEqual(m1_path.read_bytes(), m1_bytes_before)

        # 4. Real run: bypasses default --max-age-hours=24, removes ONLY wt1, preserves manifest/logs/repeatedFileEdits!
        rc_clean, out_clean = self._run_cli(
            "cleanup",
            "--job",
            jid1,
            "--worktree-only",
            "--force-worktree",
        )
        self.assertEqual(rc_clean, 0, out_clean)
        self.assertIn(str(wt1.resolve()), out_clean["removedWorktrees"])
        self.assertEqual(out_clean["removedJobs"], [])
        self.assertFalse(wt1.exists())
        self.assertTrue(wt2.is_dir())  # untouched sibling
        self.assertTrue(m1_path.is_file())
        self.assertTrue((dc.job_dir_for(self.delegations, jid1) / "result.json").is_file())

        m1_after = dc.read_json_file(m1_path)
        assert m1_after is not None
        self.assertIsNotNone(dc.parse_iso(m1_after.get("worktreeCleanedAt")))

        # Git worktree list no longer contains wt1
        reg_after, _ = dc.app_server_backend._list_registered_worktrees(
            self.repo.resolve(), timeout=10.0
        )
        assert reg_after is not None
        self.assertNotIn(wt1.resolve(), reg_after)

        # repeatedFileEdits telemetry across jid1, jid2, jid3 STILL works after wt1 cleanup!
        rc_st3, st3 = self._run_cli("status", jid3)
        self.assertEqual(rc_st3, 0, st3)
        self.assertIsNotNone(st3.get("repeatedFileEdits"))
        self.assertEqual(st3["repeatedFileEdits"]["files"][0]["consecutiveJobs"], 3)

        # Running --worktree-only again on jid1 reports worktree_already_cleaned cleanly
        rc_again, out_again = self._run_cli(
            "cleanup", "--job", jid1, "--worktree-only", "--force-worktree"
        )
        self.assertEqual(rc_again, 0, out_again)
        self.assertEqual(out_again["removedWorktrees"], [])
        self.assertTrue(
            any(s["jobId"] == jid1 and s["reason"] == "worktree_already_cleaned" for s in out_again["skipped"]),
            out_again,
        )

        # Later full cleanup (--max-age-hours 0) cleanly prunes jid1's manifest whose worktree was already cleaned!
        rc_full, out_full = self._run_cli("cleanup", "--job", jid1)
        self.assertEqual(rc_full, 0, out_full)
        self.assertIn(jid1, out_full["removedJobs"])
        self.assertFalse(m1_path.exists())

    def test_cleanup_safety_invariants_refuse_active_live_pid_and_unconfirmed_remote(self) -> None:
        self.delegations.mkdir(parents=True, exist_ok=True)
        my_pid = os.getpid()
        my_start = dc._get_pid_start_time(my_pid)

        # (a) Active running job with live PID
        jid_live = "cdx-20261220-081001-act001"
        wt_live = dc.app_server_backend.create_managed_worktree(
            self.repo, self.delegations, jid_live
        )
        self._write_managed_wt_manifest(
            jid_live,
            wt_live,
            state="running",
            supervisor_pid=my_pid,
            supervisor_start=my_start,
        )

        # (b) Active running job with no PIDs recorded
        jid_nopid = "cdx-20261220-081002-act002"
        wt_nopid = dc.app_server_backend.create_managed_worktree(
            self.repo, self.delegations, jid_nopid
        )
        self._write_managed_wt_manifest(jid_nopid, wt_nopid, state="running")

        # (c) Terminal state but childPid is STILL alive!
        jid_term_live = "cdx-20261220-081003-act003"
        wt_term_live = dc.app_server_backend.create_managed_worktree(
            self.repo, self.delegations, jid_term_live
        )
        self._write_managed_wt_manifest(
            jid_term_live,
            wt_term_live,
            state="cancelled",
            child_pid=my_pid,
            child_start=my_start,
        )

        # (d) Remote unix:// app-server job with unconfirmed stop (unreachable socket -> active/unknown)
        jid_remote = "cdx-20261220-081004-act004"
        wt_remote = dc.app_server_backend.create_managed_worktree(
            self.repo, self.delegations, jid_remote
        )
        self._write_managed_wt_manifest(
            jid_remote,
            wt_remote,
            state="cancelled",
            extra={
                "appServerUrl": f"unix://{self.root / 'nonexistent-daemon.sock'}",
                "childThreadId": "thr_remote_unconfirmed",
                "remoteTurnConfirmedTerminal": False,
                "stopPending": True,
                "stopPendingRunId": f"r1-{jid_remote[-6:]}",
            },
        )

        # Try BOTH dry-run and real cleanup with --job + --worktree-only + --force-worktree
        for extra_flags in (["--dry-run"], []):
            rc, out = self._run_cli(
                "cleanup",
                "--job",
                jid_live,
                "--job",
                jid_nopid,
                "--job",
                jid_term_live,
                "--job",
                jid_remote,
                "--worktree-only",
                "--force-worktree",
                *extra_flags,
            )
            self.assertEqual(rc, 0, out)
            self.assertEqual(out["removedWorktrees"], [])
            self.assertEqual(out["removedJobs"], [])
            self.assertEqual(out["keptJobs"], 4)
            # Every single worktree MUST still exist untouched!
            for wt in (wt_live, wt_nopid, wt_term_live, wt_remote):
                self.assertTrue(wt.is_dir(), f"Protected worktree was deleted: {wt}")

    def test_cleanup_deleted_repo_root_legacy_dotgit_deleted_parent_and_orphans(self) -> None:
        self.delegations.mkdir(parents=True, exist_ok=True)
        old_ts = "2026-12-16T00:00:00.000Z"

        # 1. Deleted Swarm repoRoot + legacy missing repoCommonDir (<workDir>/.git fallback)
        swarm_wt = self.root / "swarm-tmp-wt"
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "add", "--detach", str(swarm_wt), "HEAD"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        jid_legacy = "cdx-20261217-010000-leg001"
        wt_legacy = dc.app_server_backend.create_managed_worktree(
            swarm_wt, self.delegations, jid_legacy
        )
        (wt_legacy / "dirty.txt").write_text("merged\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "remove", "--force", str(swarm_wt)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._write_managed_wt_manifest(
            jid_legacy,
            wt_legacy,
            repo_root=swarm_wt,
            repo_common_dir=None,  # legacy manifest without repoCommonDir!
            ended_at=old_ts,
        )

        # 2. Deleted parent nested .git repo
        nested_repo = _make_git_repo(self.repo / "nested-sub")
        jid_nested = "cdx-20261217-010001-nst001"
        wt_nested = dc.app_server_backend.create_managed_worktree(
            nested_repo, self.delegations, jid_nested
        )
        shutil.rmtree(str(nested_repo / ".git"))
        self._write_managed_wt_manifest(
            jid_nested,
            wt_nested,
            repo_root=nested_repo,
            repo_common_dir=str(nested_repo / ".git"),
            ended_at=old_ts,
        )

        # 3. Orphan worktree directory (no manifest) + symlink orphan (must be rejected)
        orphan_id = "cdx-20261217-010002-orp001"
        wt_orphan = dc.app_server_backend.create_managed_worktree(
            self.repo, self.delegations, orphan_id
        )
        (wt_orphan / "build_junk.bin").write_text("junk\n", encoding="utf-8")

        safe_target = self.root / "outside-target"
        safe_target.mkdir()
        (safe_target / "precious.txt").write_text("keep\n", encoding="utf-8")
        sym_orphan = self.delegations.resolve() / "worktrees" / "cdx-20261217-010003-sym001"
        sym_orphan.symlink_to(safe_target)

        # Default cleanup (no --force-worktree): backwards-compatible non-destructive!
        rc_def, out_def = self._run_cli("cleanup", "--max-age-hours", "0")
        self.assertEqual(rc_def, 0, out_def)
        self.assertTrue(wt_legacy.is_dir())
        self.assertTrue(wt_nested.is_dir())
        self.assertTrue(wt_orphan.is_dir())

        # Dry-run full cleanup reports orphanWorktrees read-only without deleting anything
        rc_dry, out_dry = self._run_cli("cleanup", "--worktree-only", "--force-worktree", "--dry-run")
        self.assertEqual(rc_dry, 0, out_dry)
        self.assertIn(str(wt_orphan.resolve()), out_dry["orphanWorktrees"])
        self.assertIn(str(wt_legacy.resolve()), out_dry["removedWorktrees"])
        self.assertIn(str(wt_nested.resolve()), out_dry["removedWorktrees"])
        self.assertTrue(wt_orphan.is_dir())
        self.assertTrue(wt_legacy.is_dir())
        self.assertTrue(wt_nested.is_dir())

        # Real full cleanup with --worktree-only --force-worktree cleans all 3 safely!
        rc_real, out_real = self._run_cli("cleanup", "--worktree-only", "--force-worktree")
        self.assertEqual(rc_real, 0, out_real)
        self.assertFalse(wt_legacy.exists())
        self.assertFalse(wt_nested.exists())
        self.assertFalse(wt_orphan.exists())
        self.assertIn(str(wt_orphan.resolve()), out_real["orphanWorktrees"])
        # Manifests preserved with worktreeCleanedAt stamped!
        self.assertIsNotNone(
            dc.read_json_file(dc.manifest_path_for(self.delegations, jid_legacy)).get("worktreeCleanedAt")
        )
        self.assertIsNotNone(
            dc.read_json_file(dc.manifest_path_for(self.delegations, jid_nested)).get("worktreeCleanedAt")
        )
        # Symlink target untouched!
        self.assertTrue((safe_target / "precious.txt").is_file())
        # Main repo git worktree list is completely tidy!
        reg_final, _ = dc.app_server_backend._list_registered_worktrees(
            self.repo.resolve(), timeout=10.0
        )
        assert reg_final is not None
        self.assertNotIn(wt_legacy.resolve(), reg_final)
        self.assertNotIn(wt_orphan.resolve(), reg_final)

    def test_p0_1_non_force_worktree_only_preserves_sibling_missing_unreferenced_head(self) -> None:
        self.delegations.mkdir(parents=True, exist_ok=True)
        old_ts = "2026-12-16T00:00:00.000Z"

        # Job A: missing-on-disk worktree whose detached HEAD commit is unreferenced
        jid_a = "cdx-20261216-010001-p01a00"
        wt_a = dc.app_server_backend.create_managed_worktree(self.repo, self.delegations, jid_a)
        (wt_a / "precious_a.txt").write_text("must survive gc\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt_a), "add", "precious_a.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(wt_a), "commit", "-qm", "unreferenced detached commit A"],
            check=True,
        )
        shutil.rmtree(str(wt_a))
        self.assertFalse(wt_a.exists())
        self._write_managed_wt_manifest(jid_a, wt_a, ended_at=old_ts)

        # Job B & Job C: clean finished worktrees on the same repo
        jid_b = "cdx-20261216-010002-p01b00"
        wt_b = dc.app_server_backend.create_managed_worktree(self.repo, self.delegations, jid_b)
        self._write_managed_wt_manifest(jid_b, wt_b, ended_at=old_ts)

        jid_c = "cdx-20261216-010003-p01c00"
        wt_c = dc.app_server_backend.create_managed_worktree(self.repo, self.delegations, jid_c)
        self._write_managed_wt_manifest(jid_c, wt_c, ended_at=old_ts)

        # 1. Non-forceful untargeted cleanup --worktree-only --max-age-hours 0
        rc1, out1 = self._run_cli("cleanup", "--worktree-only", "--max-age-hours", "0")
        self.assertEqual(rc1, 0, out1)
        self.assertIn(str(wt_b.resolve()), out1["removedWorktrees"])
        self.assertIn(str(wt_c.resolve()), out1["removedWorktrees"])
        self.assertFalse(wt_b.exists())
        self.assertFalse(wt_c.exists())
        self.assertTrue(
            any(
                p["jobId"] == jid_a and p["reason"] == "unreferenced_detached_commits"
                for p in out1["preservedWorktrees"]
            ),
            out1,
        )
        # Job A's git registration & .git/worktrees/<jobA>/HEAD ref MUST survive!
        reg_after1, _ = dc.app_server_backend._list_registered_worktrees(
            self.repo.resolve(), timeout=10.0
        )
        assert reg_after1 is not None
        self.assertIn(wt_a.resolve(), reg_after1)
        self.assertNotIn(wt_b.resolve(), reg_after1)
        self.assertNotIn(wt_c.resolve(), reg_after1)
        self.assertTrue((self.repo / ".git" / "worktrees" / jid_a / "HEAD").is_file())

        # 2. Targeted non-forceful cleanup --job <jobD> --worktree-only ALSO preserves Job A's ref
        jid_d = "cdx-20261216-010004-p01d00"
        wt_d = dc.app_server_backend.create_managed_worktree(self.repo, self.delegations, jid_d)
        self._write_managed_wt_manifest(jid_d, wt_d)
        rc2, out2 = self._run_cli("cleanup", "--job", jid_d, "--worktree-only")
        self.assertEqual(rc2, 0, out2)
        self.assertIn(str(wt_d.resolve()), out2["removedWorktrees"])
        reg_after2, _ = dc.app_server_backend._list_registered_worktrees(
            self.repo.resolve(), timeout=10.0
        )
        assert reg_after2 is not None
        self.assertIn(wt_a.resolve(), reg_after2)
        self.assertNotIn(wt_d.resolve(), reg_after2)
        self.assertTrue((self.repo / ".git" / "worktrees" / jid_a / "HEAD").is_file())

    def test_p0_3_concurrent_orphan_cleanup_waits_for_start_manifest_lock(self) -> None:
        self.delegations.mkdir(parents=True, exist_ok=True)
        real_create = dc.app_server_backend.create_managed_worktree
        wt_created = threading.Event()
        cleanup_started = threading.Event()
        cleanup_result: Dict[str, Any] = {}
        created_wt_holder: List[Path] = []

        def _slow_create(*args: Any, **kwargs: Any) -> Path:
            wt = real_create(*args, **kwargs)
            created_wt_holder.append(wt)
            wt_created.set()
            # Give the concurrent orphan cleanup process time to enter its flock wait
            cleanup_started.wait(timeout=5.0)
            time.sleep(0.4)
            return wt

        def _run_concurrent_cleanup() -> None:
            wt_created.wait(timeout=10.0)
            cleanup_started.set()
            rc_c, out_c = self._run_cli("cleanup", "--worktree-only", "--force-worktree")
            cleanup_result["rc"] = rc_c
            cleanup_result["out"] = out_c

        t_clean = threading.Thread(target=_run_concurrent_cleanup, daemon=True)
        t_clean.start()

        start_emitted: List[dict] = []
        args_start = dc.build_parser().parse_args(
            [
                "start",
                "--repo",
                str(self.repo),
                "--backend",
                "app-server",
                "--worktree",
                "--prompt",
                "quick worktree job during concurrent orphan cleanup",
                "--start-wait",
                "5",
            ]
        )
        with (
            mock.patch.dict(os.environ, self.base_env, clear=False),
            mock.patch.object(
                dc.app_server_backend, "create_managed_worktree", side_effect=_slow_create
            ),
            mock.patch.object(dc, "_emit_json", side_effect=start_emitted.append),
        ):
            rc_start = dc.cmd_start(args_start)

        t_clean.join(timeout=15.0)
        self.assertFalse(t_clean.is_alive())
        self.assertEqual(rc_start, 0, start_emitted)
        self.assertEqual(cleanup_result.get("rc"), 0, cleanup_result)
        self.assertEqual(cleanup_result["out"]["orphanWorktrees"], [])
        self.assertEqual(cleanup_result["out"]["removedWorktrees"], [])
        self.assertEqual(len(created_wt_holder), 1)
        self.assertTrue(created_wt_holder[0].is_dir())

        job_id = start_emitted[-1]["jobId"]
        rc_wait, waited = self._run_cli("wait", job_id, "--timeout", "15")
        self.assertEqual(rc_wait, 0, waited)
        self.assertEqual(waited["state"], "done")
        self.assertTrue(created_wt_holder[0].is_dir())


if __name__ == "__main__":
    unittest.main(verbosity=2)
