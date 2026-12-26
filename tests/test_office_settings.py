"""Check office settings against the site fields, provision steps and fixed values."""

import ast
import re
import unittest
from dataclasses import astuple, replace
from pathlib import Path
from unittest.mock import patch

import yaml  # type: ignore[import-untyped]
from test_render import inputs

from gideon.host import dockerdaemon, officesettings, officesettings_page
from gideon.host.officesettings import Entry, FixedSetting
from gideon.host.provision import STEPS
from gideon.host.render.owui import owui_environment
from gideon.host.site import FIELD_REGISTRY

_ROOT = Path(__file__).parents[1]
_STEP_DIR = _ROOT / "gideon/host/steps"
_RUNBOOKS = _ROOT / "docs/runbooks"
_PATHS = {spec.path for spec in FIELD_REGISTRY}
_POLICIES = {
    "web.search", "web.engines", "web.domain_filter", "retention.chats",
    "retention.kept_turns", "prompt_logging", "auth.session_hours",
    "backup.local_days", "backup.remote_days", "backup.drill_interval",
    "https_only_cidrs", "ssh_only_cidrs",
}
_PREFLIGHT_FIRST = {
    "hardware_profile", "backup.target.host", "backup.target.path", "backup.target.user",
    "backup.target.protected_path",
}
_JARGON = re.compile(r"\b(?:M[0-9]+|kept\s+turns?|suite|harness|telemetry)\b", re.IGNORECASE)
# The disk check compares available space with the profile's minimum.
# The download helper reads the current proxy for each request.
_EXEMPTIONS = {("disk", "hardware_profile"), ("__init__", "egress_proxy")}


def _reads(source: str) -> set[str]:
    reads = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Attribute) or not isinstance(node.ctx, ast.Load):
            continue
        parts = []
        root: ast.expr = node
        while isinstance(root, ast.Attribute):
            parts.append(root.attr)
            root = root.value
        if isinstance(root, ast.Name):
            chain = [root.id, *reversed(parts)]
            if chain[:2] == ["context", "site"]:
                reads.add(".".join(chain[2:]))
            elif chain[0] == "site":
                reads.add(".".join(chain[1:]))
    return reads & _PATHS


class RegistryTests(unittest.TestCase):
    def test_one_entry_per_field_in_order(self) -> None:
        paths = [spec.path for spec in FIELD_REGISTRY]
        self.assertEqual(list(officesettings.ENTRIES), paths)
        self.assertEqual([setting.spec.path for setting in officesettings.site_settings()], paths)

    def test_complete_text_and_kinds(self) -> None:
        for path, entry in officesettings.ENTRIES.items():
            with self.subTest(path=path):
                self.assertIn(entry.kind, ("fact", "policy"))
                for value in astuple(entry):
                    if value is not None:
                        self.assertTrue(value.strip())
        for item in officesettings.fixed_settings():
            for value in astuple(item):
                self.assertTrue(value.strip(), item.label)

    def test_office_policies(self) -> None:
        self.assertEqual(
            {path for path, entry in officesettings.ENTRIES.items() if entry.kind == "policy"},
            _POLICIES,
        )

    def check_words(self, item: Entry | FixedSetting) -> None:
        self.assertNotRegex(item.label, _JARGON)
        if isinstance(item, Entry):
            self.assertNotRegex(item.description, _JARGON)
            self.assertNotRegex(item.trade_off, _JARGON)
        else:
            self.assertNotRegex(item.reason, _JARGON)

    def test_everyday_words(self) -> None:
        items: tuple[Entry | FixedSetting, ...] = (
            *officesettings.ENTRIES.values(), *officesettings.fixed_settings()
        )
        for item in items:
            with self.subTest(label=item.label):
                self.check_words(item)

    def test_seeded_words(self) -> None:
        entry = officesettings.ENTRIES["office.name"]
        fixed = officesettings.fixed_settings()[0]
        for item in (
            replace(entry, label="Example M9876"),
            replace(entry, description="KEPT turn"),
            replace(entry, trade_off="a Suite"),
            replace(fixed, label="Example HARNESS"),
            replace(fixed, reason="Telemetry."),
        ):
            with self.subTest(item=item), self.assertRaises(AssertionError):
                self.check_words(item)


class FixedSettingsTests(unittest.TestCase):
    def check_homes(self, homes: dict[tuple[str, str], str]) -> None:
        settings = officesettings.fixed_settings()
        self.assertEqual([(item.home_path, item.home_name) for item in settings], list(homes))
        for item in settings:
            self.assertEqual(item.value, homes[item.home_path, item.home_name], item.label)

    def test_release_values(self) -> None:
        environment = owui_environment(inputs())
        path = "compose/open-webui/permissions.yaml"
        permissions = yaml.safe_load((Path(__file__).parents[1] / path).read_text())
        access = environment["ENABLE_ADMIN_CHAT_ACCESS"]
        self.assertIn(access, ("true", "false"))
        export = permissions["chat"]["export"]
        self.assertIsInstance(export, bool)
        homes = {
            ("gideon/host/render/owui.py", "ENABLE_ADMIN_CHAT_ACCESS"): (
                "yes" if access == "true" else "no"
            ),
            (path, "chat.export"): "yes" if export else "no",
        }
        for spec in FIELD_REGISTRY:
            if len(spec.allowed_values) == 1:
                homes["gideon/host/site.py", spec.path] = spec.allowed_values[0]
        self.assertIn(("gideon/host/site.py", "prompt_logging"), homes)
        self.check_homes(homes)
        for home in homes:
            with self.subTest(home=home), self.assertRaises(AssertionError):
                self.check_homes({**homes, home: "invented-value"})

    def test_only_adjustable_fields_appear_in_the_adjustable_list(self) -> None:
        self.assertEqual(
            [item.spec for item in officesettings.adjustable_settings()],
            [spec for spec in FIELD_REGISTRY if len(spec.allowed_values) != 1],
        )


class RunbookTests(unittest.TestCase):
    def check_page(self, page: bytes) -> None:
        self.assertEqual(
            page, officesettings_page.render().encode(),
            "Regenerate with python3 -m gideon.host.officesettings_page",
        )

    def test_generated_page(self) -> None:
        page = (_RUNBOOKS / "settings.md").read_bytes()
        self.check_page(page)
        with self.assertRaisesRegex(AssertionError, "python3 -m gideon.host.officesettings_page"):
            self.check_page(page + b"\n")

    def check_defaults(self, page: str) -> None:
        sections = page.split("\n### ")
        for spec in FIELD_REGISTRY:
            if not spec.office_value:
                continue
            matches = [part for part in sections if f"\n\n`{spec.path}` " in part]
            self.assertEqual(len(matches), 1, spec.path)
            self.assertNotRegex(matches[0], r"(?im)^(?:current )?value:")
            defaults = re.findall(r"^Default: (.+)\.$", matches[0], re.MULTILINE)
            self.assertEqual(len(defaults), 1, spec.path)
            if spec.required:
                self.assertEqual(defaults[0], "required, no default", spec.path)
            elif spec.derived:
                self.assertEqual(defaults[0], "derived from `auth.ldap.host`", spec.path)
            elif spec.default is None:
                self.assertEqual(defaults[0], "none", spec.path)
            else:
                self.assertRegex(defaults[0], r"^`[^`]+`$", spec.path)
                self.assertEqual(yaml.safe_load(defaults[0][1:-1]), spec.default, spec.path)

    def test_office_fields_show_only_release_defaults(self) -> None:
        self.check_defaults(officesettings_page.render())
        settings = officesettings.adjustable_settings()
        item = next(s for s in settings if s.spec.office_value and isinstance(s.spec.default, str))
        for seeded in (
            replace(item, spec=replace(item.spec, default="invented-office-value")),
            replace(item, entry=replace(item.entry, by_hand="Value: `invented-office-value`.")),
        ):
            with self.subTest(seed=seeded):
                page = officesettings_page.render(
                    adjustable=[seeded if other == item else other for other in settings]
                )
                self.assertIn("invented-office-value", page)
                with self.assertRaises(AssertionError):
                    self.check_defaults(page)

    def check_link(self, card: str) -> None:
        self.assertIn("[docs/runbooks/settings.md §1](settings.md)", card)

    def test_card_points_to_the_follow_ups(self) -> None:
        card = (_RUNBOOKS / "start-here.md").read_text()
        section = card.split("\n## 6. ", 1)[1].split("\n## ", 1)[0]
        self.check_link(section)
        with self.assertRaises(AssertionError):
            self.check_link(section.replace("(settings.md)", "(invented.md)"))

    def check_by_hand(self, entry: Entry) -> None:
        self.assertIn("docs/runbooks/install-upgrade.md §10", entry.by_hand or "")

    def test_shared_settings_explain_manual_changes(self) -> None:
        for path, steps in officesettings.PROVISION_STEPS.items():
            if {"docker-engine", "timezone"}.intersection(steps):
                entry = officesettings.ENTRIES[path]
                with self.subTest(path=path):
                    self.check_by_hand(entry)
                    for text in (None, "See an invented section."):
                        with self.assertRaises(AssertionError):
                            self.check_by_hand(replace(entry, by_hand=text))

    def check_daemon_key(self, section: str, path: str, name: str) -> None:
        self.assertTrue(
            any(f"`{path}`" in line and f"`{name}`" in line for line in section.splitlines()),
            f"{path} needs {name} in the removal instructions",
        )

    def test_docker_removals_name_the_daemon_entries(self) -> None:
        guide = (_RUNBOOKS / "install-upgrade.md").read_text()
        section = guide.split("\n## 10. ", 1)[1].split("\n## ", 1)[0]
        base = {need.key.name for need in dockerdaemon.needs(None, None, None)}
        for path, needs in (
            ("egress_proxy", dockerdaemon.needs("example", None, None)),
            ("registry", dockerdaemon.needs(None, "example", None)),
            ("docker_address_pool", dockerdaemon.needs(None, None, "example")),
        ):
            keys = {need.key.name for need in needs} - base
            self.assertTrue(keys, path)
            for name in keys:
                with self.subTest(path=path, name=name):
                    self.check_daemon_key(section, path, name)
                    with self.assertRaises(AssertionError):
                        self.check_daemon_key(section.replace(name, "invented-key"), path, name)


class OfficeSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.sources = {path.stem: path.read_text() for path in _STEP_DIR.rglob("*.py")}

    sources: dict[str, str]

    def check_commands(self, path: str, commands: tuple[str, ...]) -> None:
        steps = {step.name: step for step in STEPS}
        names = officesettings.PROVISION_STEPS.get(path, ())
        self.assertEqual(names, tuple(name for name in steps if name in names))
        for name in names:
            self.assertFalse(steps[name].build_box_only, name)
            self.assertFalse(steps[name].gpu_host_only, name)
        expected = [f"gideon host provision --only {name}" for name in names]
        if path in _PREFLIGHT_FIRST:
            expected.append("gideon preflight")
        expected.append("gideon apply")
        if path.startswith("alerts."):
            expected.append("gideon alerts test")
        self.assertEqual(commands, tuple(expected), path)

    def test_every_field_runs_in_provision_order_on_an_office_server(self) -> None:
        for path in _PATHS:
            with self.subTest(path=path):
                self.check_commands(path, officesettings.follow_ups(path))

    def test_seeded_wrong_sequences(self) -> None:
        for path, commands in (
            ("example", ()),
            ("alerts.example", ("gideon apply",)),
            ("example", ("gideon apply", "gideon alerts test")),
            ("hardware_profile", ("gideon apply",)),
            ("backup.target.host", ("gideon apply", "gideon preflight")),
            ("lan_cidrs", tuple(reversed(officesettings.follow_ups("lan_cidrs")))),
        ):
            with self.subTest(path=path), self.assertRaises(AssertionError):
                self.check_commands(path, commands)

    def test_seeded_invalid_steps(self) -> None:
        for names in (
            ("invented-step",),
            (next(step.name for step in STEPS if step.build_box_only),),
            (next(step.name for step in STEPS if step.gpu_host_only),),
            tuple(reversed(officesettings.PROVISION_STEPS["egress_proxy"])),
        ):
            with (
                self.subTest(names=names),
                patch.dict(officesettings.PROVISION_STEPS, example=names),
                self.assertRaises(AssertionError),
            ):
                self.check_commands("example", officesettings.follow_ups("example"))

    def check_sources(self, sources: dict[str, str]) -> None:
        reads = {(module, path) for module, source in sources.items() for path in _reads(source)}
        modules = {step.name: type(step).__module__.split(".")[-1] for step in STEPS}
        mapped = {
            (modules[name], path)
            for path, names in officesettings.PROVISION_STEPS.items()
            for name in names
        }
        self.assertEqual(reads, mapped | _EXEMPTIONS)

    def test_step_reads_match_the_mapping_and_exemptions(self) -> None:
        self.check_sources(self.sources)

    def test_seeded_reads(self) -> None:
        source = """
context.site.auth.ldap.host.lower()
site.office.timezone
context.site.lan_cidrs[0]
site.unknown
other.site.registry
site.registry = value
# context.site.egress_proxy
"""
        self.assertEqual(_reads(source), {"auth.ldap.host", "office.timezone", "lan_cidrs"})
        sources = self.sources
        for module, extra in (
            ("example", "context.site.alerts.recipients"),
            ("timezone", "site.lan_cidrs"),
            ("example", "site.hardware_profile"),
        ):
            with self.subTest(extra=extra), self.assertRaises(AssertionError):
                self.check_sources({**sources, module: sources.get(module, "") + "\n" + extra})
        for module, path in _EXEMPTIONS:
            with self.subTest(path=path), self.assertRaises(AssertionError):
                self.check_sources({**sources, module: ""})
