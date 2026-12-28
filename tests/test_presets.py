"""Tests for saved council presets, built-in starters, validation, and safe storage."""

from __future__ import annotations

import copy
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ai_council.config import DEFAULT_GENERAL_MODELS, ConfigurationError, validate_configuration
from ai_council.presets import (
    BUILTIN_PRESETS,
    MAX_CALL_TIMEOUT,
    MAX_DESCRIPTION_CHARS,
    MAX_TOTAL_TIMEOUT,
    apply_preset,
    delete_preset,
    duplicate_preset,
    get_presets_dir,
    list_presets,
    load_preset,
    save_preset,
    validate_preset,
    validate_preset_name,
)

MODEL = "synthetic/test-model"


def _custom_role_preset(name: str = "custom-trio") -> dict:
    return {
        "name": name,
        "description": "Custom specialist trio for synthetic comparison.",
        "models": {
            "researcher": MODEL,
            "skeptic": "synthetic/skeptic-model",
            "builder": "synthetic/builder-model",
            "coordinator": "synthetic/coordinator-model",
        },
        "roles": {
            "researcher": "Compare options with explicit evidence.",
            "skeptic": "Challenge assumptions and edge cases.",
            "builder": "Assess implementation steps and verification.",
        },
        "reasoning": "medium",
        "intake": True,
        "advocate": True,
        "explainer": {"model": MODEL},
        "max_iterations": 2,
        "call_timeout": 120,
        "total_timeout": 600,
    }


class PresetsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="council-presets-test-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)

    def test_get_presets_dir_uses_explicit_home_or_workspace_home(self):
        self.assertEqual(get_presets_dir(self.home), self.home / "presets")
        with patch.dict(os.environ, {"AI_COUNCIL_HOME": str(self.home)}, clear=False):
            self.assertEqual(get_presets_dir(), self.home / "presets")
        with self.assertRaisesRegex(ConfigurationError, "parent traversal"):
            get_presets_dir(Path("../escape"))

    def test_builtin_presets_are_complete_valid_and_flagged(self):
        expected = {
            "architecture-review",
            "security-review",
            "code-review",
            "product-decision",
            "accessibility-review",
            "privacy-review",
        }
        self.assertEqual(set(BUILTIN_PRESETS), expected)
        for name, spec in BUILTIN_PRESETS.items():
            with self.subTest(name=name):
                validated = validate_preset(spec)
                self.assertEqual(validated["name"], name)
                applied = apply_preset(name, prompt="Evaluate this synthetic system.", home=self.home)
                self.assertEqual(applied["preset"], name)
                self.assertEqual(applied["configuration"]["models"], DEFAULT_GENERAL_MODELS)
                self.assertEqual(validate_configuration(applied["configuration"]), applied["configuration"])

        listed = list_presets(self.home)
        self.assertEqual({item["name"] for item in listed}, expected)
        self.assertTrue(all(item["builtin"] is True for item in listed))

    def test_create_load_edit_duplicate_delete_lifecycle_and_builtin_override(self):
        created = {
            "name": "fast-triage",
            "description": "Quick single-round triage.",
            "models": {"analyst": MODEL},
            "roles": {"analyst": "Summarize root cause candidates concisely."},
            "reasoning": "low",
            "transport": "api",
            "base_url": "https://openrouter.ai/api/v1/",
            "context_files": ["README.md"],
            "intake": False,
            "advocate": False,
            "explainer": False,
            "max_iterations": 1,
            "call_timeout": 45.5,
            "total_timeout": 180,
        }
        saved_path = save_preset(created, home=self.home, overwrite=False)
        self.assertEqual(saved_path, self.home / "presets" / "fast-triage.json")
        self.assertTrue(saved_path.is_file())
        self.assertFalse(saved_path.with_suffix(".json.tmp").exists())

        loaded = load_preset("fast-triage", home=self.home)
        self.assertEqual(loaded["base_url"], "https://openrouter.ai/api/v1")
        self.assertEqual(loaded["call_timeout"], 45.5)
        self.assertEqual(loaded["max_iterations"], 1)

        with self.assertRaisesRegex(ConfigurationError, "already exists"):
            save_preset(created, home=self.home, overwrite=False)

        edited = {**loaded, "description": "Updated triage preset.", "max_iterations": 2}
        save_preset(edited, home=self.home, overwrite=True)
        self.assertEqual(load_preset("fast-triage", home=self.home)["description"], "Updated triage preset.")
        self.assertEqual(load_preset("fast-triage", home=self.home)["max_iterations"], 2)

        dup_path = duplicate_preset("fast-triage", "fast-triage-v2", home=self.home)
        self.assertEqual(dup_path.name, "fast-triage-v2.json")
        self.assertEqual(load_preset("fast-triage-v2", home=self.home)["description"], "Updated triage preset.")

        listed = {item["name"]: item for item in list_presets(self.home)}
        self.assertFalse(listed["fast-triage"]["builtin"])
        self.assertFalse(listed["fast-triage-v2"]["builtin"])
        self.assertTrue(listed["security-review"]["builtin"])

        # Built-in presets cannot be deleted unless overridden by a saved file.
        with self.assertRaisesRegex(ConfigurationError, "Built-in presets cannot be deleted"):
            delete_preset("security-review", home=self.home)

        with self.assertRaisesRegex(ConfigurationError, "built-in preset"):
            duplicate_preset("fast-triage", "security-review", home=self.home)

        duplicate_preset("fast-triage", "security-review", home=self.home, overwrite=True)
        listed_after_override = {item["name"]: item for item in list_presets(self.home)}
        self.assertFalse(listed_after_override["security-review"]["builtin"])
        self.assertEqual(load_preset("security-review", home=self.home)["description"], "Updated triage preset.")

        # Deleting the user override restores the built-in preset.
        delete_preset("security-review", home=self.home)
        listed_restored = {item["name"]: item for item in list_presets(self.home)}
        self.assertTrue(listed_restored["security-review"]["builtin"])
        self.assertEqual(
            load_preset("security-review", home=self.home)["description"],
            BUILTIN_PRESETS["security-review"]["description"],
        )

        delete_preset("fast-triage", home=self.home)
        delete_preset("fast-triage-v2", home=self.home)
        with self.assertRaisesRegex(ConfigurationError, "not found"):
            load_preset("fast-triage", home=self.home)
        with self.assertRaisesRegex(ConfigurationError, "not found"):
            delete_preset("fast-triage", home=self.home)

    def test_invalid_preset_names_including_traversal_and_windows_devices(self):
        invalid_names = (
            "",
            "UpperCase",
            "-leading-dash",
            "_leading_underscore",
            "has space",
            "has.dot",
            "a" * 65,
            "../evil",
            "..\\evil",
            "dir/preset",
            "dir\\preset",
            "é",
            "con",
            "prn",
            "aux",
            "nul",
            "com1",
            "lpt9",
            123,
            None,
        )
        for name in invalid_names:
            with self.subTest(name=name), self.assertRaises(ConfigurationError):
                validate_preset_name(name)
            with self.subTest(save_name=name), self.assertRaises(ConfigurationError):
                validate_preset({"name": name})

        self.assertEqual(validate_preset_name("a" * 64), "a" * 64)
        self.assertEqual(validate_preset_name("0-valid_slug"), "0-valid_slug")

    def test_unknown_keys_and_credential_like_fields_or_models_are_rejected(self):
        marker = "SYNTHETIC_SECRET_VALUE"
        for bad in (
            {"name": "bad-unknown", "unknown_field": "x"},
            {"name": "bad-key", "api_key": marker},
            {"name": "bad-token", "access_token": marker},
            {"name": "bad-secret", "secret": marker},
            {"name": "bad-camel", "apiKey": marker},
            {"name": "bad-nested", "intake": {"model": MODEL, "token": marker}},
            {"name": "bad-model-cred", "models": {"analyst": "openai/sk-synthetic"}},
            {"name": "bad-model-key", "models": {"analyst": "openai/api_key-123"}},
            {"name": "bad-url-cred", "base_url": f"https://user:{marker}@example.com/v1"},
            {"name": "bad-url-query", "base_url": f"https://example.com/v1?api_key={marker}"},
            {"name": "bad-context-secret", "context_files": [".env"]},
            {"name": "bad-context-key", "context_files": ["keys/server.key"]},
        ):
            with self.subTest(name=bad["name"]):
                with self.assertRaises(ConfigurationError) as raised:
                    validate_preset(bad)
                self.assertNotIn(marker, str(raised.exception))

    def test_bad_descriptions_timeouts_iterations_and_cross_field_rules(self):
        invalid_presets = (
            [],
            "text",
            None,
            {"name": "bad-desc-empty", "description": "   "},
            {"name": "bad-desc-long", "description": "x" * (MAX_DESCRIPTION_CHARS + 1)},
            {"name": "bad-desc-ctrl", "description": "hello\x00world"},
            {"name": "bad-desc-del", "description": "hello\x7fworld"},
            {"name": "bad-iter-zero", "max_iterations": 0},
            {"name": "bad-iter-four", "max_iterations": 4},
            {"name": "bad-iter-bool", "max_iterations": True},
            {"name": "bad-iter-float", "max_iterations": 2.0},
            {"name": "bad-call-zero", "call_timeout": 0},
            {"name": "bad-call-neg", "call_timeout": -5},
            {"name": "bad-call-nan", "call_timeout": float("nan")},
            {"name": "bad-call-inf", "call_timeout": float("inf")},
            {"name": "bad-call-bool", "call_timeout": True},
            {"name": "bad-call-max", "call_timeout": MAX_CALL_TIMEOUT + 1},
            {"name": "bad-total-zero", "total_timeout": 0},
            {"name": "bad-total-max", "total_timeout": MAX_TOTAL_TIMEOUT + 1},
            {"name": "bad-auto-no-intake", "reasoning": "auto"},
            {"name": "bad-advocate-no-level", "advocate": True},
            {"name": "bad-explainer-no-level", "explainer": True},
            {"name": "bad-high-one-iter", "reasoning": "high", "max_iterations": 1},
            {"name": "bad-transport", "transport": "grpc"},
            {"name": "bad-models-type", "models": ["analyst"]},
            {"name": "bad-roles-type", "roles": "analyst"},
            {"name": "bad-custom-incomplete", "models": {"researcher": MODEL, "coordinator": MODEL}},
        )
        for bad in invalid_presets:
            with self.subTest(bad=bad), self.assertRaises(ConfigurationError):
                validate_preset(bad)

    def test_custom_role_preset_validates_saves_and_applies_into_validate_configuration(self):
        preset = _custom_role_preset()
        untouched = copy.deepcopy(preset)
        path = save_preset(preset, home=self.home)
        self.assertEqual(preset, untouched)
        self.assertTrue(path.exists())

        applied = apply_preset(
            "custom-trio",
            prompt="Compare two cache invalidation strategies.",
            home=self.home,
            model_overrides=["builder=synthetic/override-builder", "explainer=synthetic/override-explainer"],
            context_files=["docs/design.md"],
            reasoning="high",
            max_iterations=3,
            call_timeout=180,
            total_timeout=900,
        )
        config = applied["configuration"]
        self.assertEqual(applied["preset"], "custom-trio")
        self.assertEqual(applied["max_iterations"], 3)
        self.assertEqual(applied["call_timeout"], 180.0)
        self.assertEqual(applied["total_timeout"], 900.0)
        self.assertEqual(config["mode"], "general")
        self.assertEqual(config["prompt"], "Compare two cache invalidation strategies.")
        self.assertEqual(config["reasoning"], "high")
        self.assertEqual(config["context_files"], ["docs/design.md"])
        self.assertEqual(config["models"]["builder"], "synthetic/override-builder")
        self.assertEqual(config["explainer"]["model"], "synthetic/override-explainer")
        self.assertEqual(list(config["models"]), ["researcher", "skeptic", "builder", "coordinator"])
        self.assertEqual(validate_configuration(config), config)

    def test_apply_preset_rejects_incompatible_runtime_iteration_override(self):
        with self.assertRaisesRegex(ConfigurationError, "more than max_iterations"):
            apply_preset("security-review", prompt="Audit auth.", home=self.home, max_iterations=1)

    def test_atomic_write_cleans_up_temp_file_on_replace_failure(self):
        preset = {"name": "atomic-check", "description": "Check atomic cleanup."}
        with (
            patch.object(Path, "replace", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            save_preset(preset, home=self.home)
        presets_dir = get_presets_dir(self.home)
        self.assertFalse((presets_dir / "atomic-check.json").exists())
        self.assertFalse((presets_dir / "atomic-check.json.tmp").exists())

    def test_tampered_preset_files_and_symlinks_are_rejected(self):
        presets_dir = get_presets_dir(self.home)
        presets_dir.mkdir(parents=True)

        # Mismatched internal name vs filename.
        (presets_dir / "alpha.json").write_text(
            json.dumps({"name": "beta", "description": "Mismatched."}),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ConfigurationError, "must match preset filename"):
            load_preset("alpha", home=self.home)
        with self.assertRaisesRegex(ConfigurationError, "must match preset filename"):
            list_presets(self.home)
        (presets_dir / "alpha.json").unlink()

        # Duplicate JSON keys and invalid syntax.
        (presets_dir / "dup.json").write_text(
            '{"name":"dup","name":"dup"}',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ConfigurationError, "duplicate JSON keys"):
            load_preset("dup", home=self.home)
        (presets_dir / "dup.json").unlink()

        # Symlinked preset file and symlinked presets directory.
        real_file = self.home / "outside.json"
        real_file.write_text(json.dumps({"name": "linked", "description": "Target."}), encoding="utf-8")
        linked_file = presets_dir / "linked.json"
        try:
            linked_file.symlink_to(real_file)
        except OSError as exc:
            if os.name == "nt":
                self.skipTest(f"OS symlink creation unavailable on this Windows host: {exc}")
            raise
        with self.assertRaisesRegex(ConfigurationError, "symbolic links or reparse points"):
            load_preset("linked", home=self.home)
        with self.assertRaisesRegex(ConfigurationError, "symbolic links or reparse points"):
            list_presets(self.home)
        linked_file.unlink()

        # Simulated Windows reparse point on preset file.
        fake_reparse = SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0x400)
        with (
            patch.object(Path, "lstat", return_value=fake_reparse),
            self.assertRaisesRegex(ConfigurationError, "symbolic links or reparse points"),
        ):
            load_preset("reparse-check", home=self.home)

        # Symlinked presets directory.
        presets_dir.rmdir()
        real_dir = self.home / "real-presets"
        real_dir.mkdir()
        presets_dir.symlink_to(real_dir, target_is_directory=True)
        with self.assertRaisesRegex(ConfigurationError, "symbolic links or reparse points"):
            save_preset({"name": "in-linked-dir"}, home=self.home)


if __name__ == "__main__":
    unittest.main()
