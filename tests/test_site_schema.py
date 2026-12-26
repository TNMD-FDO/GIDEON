"""Contract tests for the generated site-file JSON Schema."""

import ast
import json
import unittest
from pathlib import Path

from gideon.host import site
from gideon.host.site import FIELD_REGISTRY
from gideon.host.site_schema import render_schema

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_FILE = ROOT / "config/site.schema.json"


def schema_at(schema: dict, path: str) -> dict:
    current = schema
    for part in path.split("."):
        current = current["properties"][part]
    return current


class SiteSchema(unittest.TestCase):
    def test_kept_turns_default_and_intervals(self) -> None:
        field = next(spec for spec in FIELD_REGISTRY if spec.path == "retention.kept_turns")
        self.assertEqual(field.default, site.KEPT_TURNS_OFF)
        self.assertEqual(field.allowed_values[0], site.KEPT_TURNS_OFF)
        self.assertTrue(site.kept_turns_off(site.KEPT_TURNS_OFF))
        for interval in field.allowed_values[1:]:
            with self.subTest(interval=interval):
                self.assertFalse(site.kept_turns_off(interval))

    def test_only_site_compares_kept_turns_with_the_off_literal(self) -> None:
        for path in (ROOT / "gideon").rglob("*.py"):
            if path == ROOT / "gideon/host/site.py":
                continue
            source = path.read_text(encoding="utf-8")
            if "kept_turns" not in source:
                continue
            for node in ast.walk(ast.parse(source, filename=str(path))):
                if isinstance(node, ast.Compare):
                    for operand in (node.left, *node.comparators):
                        if isinstance(operand, ast.Constant):
                            self.assertNotEqual(operand.value, "off", f"{path.relative_to(ROOT)}:{node.lineno}")

    def test_rendering_matches_committed_artifact(self) -> None:
        self.assertEqual(render_schema(), SCHEMA_FILE.read_text(encoding="utf-8"))

    def test_registry_types_defaults_enums_and_required_arrays_match(self) -> None:
        schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
        expected_required: dict[str, list[str]] = {}
        for spec in FIELD_REGISTRY:
            if spec.required:
                parts = spec.path.split(".")
                for depth, child in enumerate(parts):
                    parent = ".".join(parts[:depth])
                    required = expected_required.setdefault(parent, [])
                    if child not in required:
                        required.append(child)

            leaf = schema_at(schema, spec.path)
            self.assertEqual(leaf["description"], spec.description)
            kind = spec.kind
            if kind in ("string", "non-empty string", "timezone", "CIDR"):
                self.assertEqual(leaf["type"], "string")
            elif kind == "IPv4 address or empty":
                self.assertEqual(leaf["type"], "string")
                self.assertEqual(leaf["anyOf"], [{"const": ""}, {"format": "ipv4"}])
            elif kind == "int":
                self.assertEqual(leaf["type"], "integer")
            elif kind == "enum":
                self.assertEqual(leaf["type"], "string")
            elif (
                kind == "string list"
                or kind == "non-empty string list"
                or kind == "IPv4 CIDR list"
                or kind == "IPv4 CIDR list or empty"
            ):
                self.assertEqual(leaf["type"], "array")
                self.assertEqual(leaf["items"]["type"], "string")
            else:
                self.fail(f"unhandled field kind: {kind}")

            if spec.allowed_values:
                if kind in (
                    "string list", "non-empty string list", "IPv4 CIDR list",
                    "IPv4 CIDR list or empty",
                ):
                    self.assertEqual(leaf["items"]["enum"], list(spec.allowed_values))
                else:
                    self.assertEqual(leaf["enum"], list(spec.allowed_values))
            else:
                self.assertNotIn("enum", leaf)

            if spec.pattern is not None:
                self.assertEqual(leaf["items"]["pattern"], spec.pattern)

            if spec.required or spec.derived:
                self.assertNotIn("default", leaf)
            else:
                self.assertEqual(leaf["default"], spec.default)

            if spec.minimum is None:
                self.assertNotIn("minimum", leaf)
            else:
                self.assertEqual(leaf["minimum"], spec.minimum)

        self.assertEqual(
            schema_at(schema, "web.search")["enum"], ["on", "off"]
        )
        self.assertNotIn(
            "default", schema_at(schema, "auth.ldap.search_base")
        )

        self._assert_required_arrays(schema, expected_required)

    def test_https_address_is_an_optional_ipv4_address_allowing_empty(self) -> None:
        schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
        leaf = schema_at(schema, "https_address")
        self.assertEqual(leaf["type"], "string")
        self.assertEqual(leaf["anyOf"], [{"const": ""}, {"format": "ipv4"}])
        self.assertEqual(leaf["default"], "")
        self.assertNotIn("https_address", schema["required"])

    def test_https_only_cidrs_is_an_optional_array_allowing_empty(self) -> None:
        schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
        self.assertEqual(schema_at(schema, "https_only_cidrs"), {
            "description": "CIDRs that gain HTTPS access alone; SSH stays with lan_cidrs and ssh_only_cidrs.",
            "type": "array",
            "items": {"type": "string"},
            "default": [],
        })
        self.assertNotIn("https_only_cidrs", schema["required"])
        self.assertEqual(
            schema_at(schema, "lan_cidrs")["description"],
            "CIDRs allowed to reach HTTPS and SSH.",
        )

    def test_ssh_only_cidrs_is_an_optional_array_allowing_empty(self) -> None:
        schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
        self.assertEqual(schema_at(schema, "ssh_only_cidrs"), {
            "description": "CIDRs that gain SSH access alone under the administrator login limits.",
            "type": "array",
            "items": {"type": "string"},
            "default": [],
        })
        self.assertNotIn("ssh_only_cidrs", schema["required"])

    def test_additional_properties_is_false_at_every_object_level(self) -> None:
        schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
        self._assert_closed_objects(schema)

    def test_protected_path_is_optional_non_empty_string(self) -> None:
        schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
        target = schema_at(schema, "backup.target")
        path = schema_at(schema, "backup.target.protected_path")
        self.assertEqual(path["type"], "string")
        self.assertEqual(path["minLength"], 1)
        self.assertIsNone(path["default"])
        self.assertNotIn("protected_path", target["required"])

    def _assert_required_arrays(
        self, node: dict, expected: dict[str, list[str]], path: str = ""
    ) -> None:
        required = expected.get(path)
        if required:
            self.assertEqual(node.get("required"), required, path)
        else:
            self.assertNotIn("required", node, path)
        for name, child in node["properties"].items():
            if child.get("type") == "object":
                child_path = f"{path}.{name}" if path else name
                self._assert_required_arrays(child, expected, child_path)

    def _assert_closed_objects(self, node: dict) -> None:
        if node.get("type") != "object":
            return
        self.assertIs(node.get("additionalProperties"), False)
        for child in node["properties"].values():
            self._assert_closed_objects(child)
