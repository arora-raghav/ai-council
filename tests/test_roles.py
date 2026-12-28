"""Tests for custom specialist council roles and composition."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_council.config import ConfigurationError
from ai_council.roles import (
    BUILTIN_ROLES,
    compose_council_roles,
    delete_role,
    get_roles_dir,
    list_roles,
    load_role,
    save_role,
    validate_role_definition,
)


def _sample_role(role_id: str = "custom_sec") -> dict:
    return {
        "id": role_id,
        "name": "Custom Security",
        "description": "Review threat boundaries and auth checks.",
        "model": "anthropic/claude-opus-4-6",
        "instructions": "Inspect auth checks and cite exact evidence.",
    }


class CustomRolesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="ai-council-roles-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "home"
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, {"AI_COUNCIL_HOME": str(self.home)}))

    def test_builtin_roles_and_crud_lifecycle(self) -> None:
        self.assertIn("security_reviewer", BUILTIN_ROLES)
        self.assertIn("accessibility_reviewer", BUILTIN_ROLES)
        self.assertEqual(self.home / "roles", get_roles_dir())

        role = _sample_role()
        saved = save_role(role)
        self.assertTrue(saved.is_file())

        loaded = load_role("custom_sec")
        self.assertEqual("read_only", loaded["interaction_permissions"])
        self.assertEqual("required_when_context", loaded["evidence_policy"])
        self.assertEqual("all", loaded["iteration_participation"])

        roles = list_roles()
        by_id = {item["id"]: item for item in roles}
        self.assertFalse(by_id["custom_sec"]["builtin"])
        self.assertTrue(by_id["security_reviewer"]["builtin"])

        delete_role("custom_sec")
        with self.assertRaises(ConfigurationError):
            load_role("custom_sec")

        with self.assertRaises(ConfigurationError):
            delete_role("security_reviewer")

    def test_rejects_invalid_duplicate_incomplete_and_secret_roles(self) -> None:
        with self.assertRaises(ConfigurationError):
            validate_role_definition({"id": "custom_sec"})

        with self.assertRaises(ConfigurationError):
            validate_role_definition({**_sample_role(), "id": "coordinator"})

        with self.assertRaises(ConfigurationError):
            validate_role_definition({**_sample_role(), "id": "Bad-Name"})

        with self.assertRaises(ConfigurationError):
            validate_role_definition({**_sample_role(), "interaction_permissions": "write"})

        with self.assertRaises(ConfigurationError):
            validate_role_definition({**_sample_role(), "api_key": "secret"})

        with self.assertRaises(ConfigurationError):
            compose_council_roles(["security_reviewer", "security_reviewer", "privacy_reviewer"])

        with self.assertRaises(ConfigurationError):
            compose_council_roles(["security_reviewer", "privacy_reviewer"])

    def test_compose_council_roles_builds_valid_three_specialist_plus_coordinator_maps(self) -> None:
        save_role(_sample_role("custom_sec"))
        composed = compose_council_roles(
            ["custom_sec", "privacy_reviewer", "performance_reviewer"],
            coordinator_model="openai/gpt-5",
        )
        self.assertEqual(
            ["custom_sec", "privacy_reviewer", "performance_reviewer", "coordinator"],
            list(composed["models"].keys()),
        )
        self.assertEqual("openai/gpt-5", composed["models"]["coordinator"])
        self.assertIn("custom_sec", composed["roles"])


if __name__ == "__main__":
    unittest.main()
