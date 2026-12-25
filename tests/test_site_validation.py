"""Contract tests for the site-file loader and validator."""

import copy
import ipaddress
import os
import tempfile
import unittest
from pathlib import Path
from typing import cast

import yaml  # type: ignore[import-untyped]

from gideon.host.site import (
    _EXAMPLE_LINES,
    FIELD_REGISTRY,
    HTTPS_ONLY_MAX_ADDRESSES,
    LAN_MAX_ADDRESSES,
    SSH_ONLY_MAX_ADDRESSES,
    derive_search_base,
    load_site,
    load_site_text,
    read_site_file,
    render_errors,
)

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config/site.example.yaml"
FIXTURES = Path(__file__).resolve().parent / "fixtures/site"
GENERAL_FIX = "Fix: Edit /etc/gideon/site.yaml; consult config/site.example.yaml."

REQUIRED_PATHS = {
    "office.name",
    "office.short_name",
    "office.timezone",
    "hostname",
    "lan_cidrs",
    "jurisdiction.circuit",
    "jurisdiction.districts",
    "jurisdiction.states",
    "auth.ldap.host",
    "backup.target.host",
    "backup.target.path",
    "alerts.smtp.host",
    "alerts.smtp.from",
    "alerts.recipients",
}

HTTPS_ADDRESS_FIX = (
    "Fix: Set https_address in /etc/gideon/site.yaml to the server's own address "
    "in dotted IPv4 form, such as 192.0.2.10, or remove the line to leave it unset."
)

DEFAULTS = {
    "https_address": "",
    "https_only_cidrs": [],
    "ssh_only_cidrs": [],
    "auth.ldap.port": 636,
    "auth.ldap.search_base": "DC=example,DC=org",
    "auth.ldap.bind_user": "svc-gideon-ldap",
    "auth.ldap.users_group": "GIDEON-Users",
    "auth.ldap.admins_group": "GIDEON-Admins",
    "auth.ldap.mirror_groups": [],
    "auth.session_hours": 12,
    "backup.target.protected_path": None,
    "backup.local_days": 7,
    "backup.remote_days": 30,
    "backup.drill_interval": "1m",
    "alerts.smtp.port": 25,
    "hardware_profile": "2x96v-256d",
    "registry": "ghcr.io/tnmd-fdo",
    "egress_proxy": "",
    "docker_address_pool": "",
    "web.search": "on",
    "web.engines": ["bing", "wikipedia", "mojeek"],
    "web.domain_filter": [],
    "retention.chats": "90d",
    "retention.kept_turns": "off",
    "prompt_logging": "metadata_only",
}


def leaf_paths(value: object, prefix: str = "") -> set[str]:
    if not isinstance(value, dict):
        return {prefix}
    paths: set[str] = set()
    for key, child in value.items():
        child_path = f"{prefix}.{key}" if prefix else key
        paths.update(leaf_paths(child, child_path))
    return paths


def config_value(config: object, path: str) -> object:
    current = config
    for part in path.split("."):
        if part == "from":
            part = "from_"
        current = getattr(current, part)
    return current


class SiteValidation(unittest.TestCase):
    def test_load_site_text_constructs_and_collects_errors(self) -> None:
        """The normal site pipeline loads rendered text."""

        fixture = (FIXTURES / "redact-office.yaml").read_text(encoding="utf-8")
        loaded = load_site_text(fixture)
        self.assertTrue(loaded.ok, render_errors(loaded.errors))
        self.assertIsNotNone(loaded.config)
        assert loaded.config is not None
        self.assertEqual(
            loaded.config.auth.ldap.search_base,
            derive_search_base(loaded.config.auth.ldap.host),
        )

        invalid = load_site_text("office:\n  name: [\n")
        self.assertFalse(invalid.ok)
        self.assertIn("YAML parse error", render_errors(invalid.errors))

    def test_example_loads_and_has_exact_required_leaf_set(self) -> None:
        result = load_site(EXAMPLE)
        self.assertTrue(result.ok)
        self.assertIsNotNone(result.config)

        document = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
        self.assertEqual(leaf_paths(document), REQUIRED_PATHS)
        self.assertEqual(len(REQUIRED_PATHS), 14)

    def test_example_resolves_pinned_defaults(self) -> None:
        result = load_site(EXAMPLE)
        self.assertIsNotNone(result.config)
        assert result.config is not None

        self.assertEqual(len(DEFAULTS), 25)
        for path, expected in DEFAULTS.items():
            with self.subTest(path=path):
                self.assertEqual(config_value(result.config, path), expected)

    def test_unknown_key_fixture_has_nearest_hint_and_fix(self) -> None:
        rendered = self._render_fixture("unknown-key.yaml")
        self.assertEqual(
            rendered,
            "Unknown key 'office.short_nam'; nearest valid key is "
            f"'office.short_name'. {GENERAL_FIX}",
        )

    def test_missing_required_fixture_points_to_example_and_has_fix(self) -> None:
        rendered = self._render_fixture("missing-required.yaml")
        self.assertEqual(
            rendered,
            f"Missing required key 'office.name'; see "
            f"config/site.example.yaml:14. {GENERAL_FIX}",
        )

    def test_missing_required_key_after_allow_lists_points_to_example(self) -> None:
        document = self._example_document()
        auth = cast(dict[str, object], document["auth"])
        ldap = cast(dict[str, object], auth["ldap"])
        del ldap["host"]
        result = self._load_document(document)
        self.assertEqual(
            render_errors(result.errors),
            "Missing required key 'auth.ldap.host'; see "
            f"config/site.example.yaml:32. {GENERAL_FIX}",
        )

    def test_bad_enum_fixtures_list_all_allowed_values(self) -> None:
        expected = {
            "bad-drill-interval.yaml": (
                "backup.drill_interval",
                "1w, 2w, 1m, 3m, 6m, 1y",
                "bad",
            ),
            "bad-prompt-logging.yaml": (
                "prompt_logging",
                "metadata_only",
                "bad",
            ),
            "bad-retention.yaml": (
                "retention.chats",
                "1d, 7d, 30d, 60d, 90d, 180d, 1y",
                "bad",
            ),
            "bad-search.yaml": ("web.search", "on, off", "bad"),
        }
        for filename, (path, allowed, value) in expected.items():
            with self.subTest(filename=filename):
                rendered = self._render_fixture(filename)
                self.assertEqual(
                    rendered,
                    f"Invalid value for '{path}': expected one of: {allowed} "
                    f"(got '{value}'). {GENERAL_FIX}",
                )

    def test_full_prompt_logging_has_a_specific_refusal_and_fix(self) -> None:
        contents = (FIXTURES / "bad-prompt-logging.yaml").read_text(encoding="utf-8")
        fixture_value = yaml.safe_load(contents)["prompt_logging"]
        result = load_site_text(contents.replace(
            f"prompt_logging: {fixture_value}", "prompt_logging: full"
        ))
        self.assertEqual([error.key_path for error in result.errors], ["prompt_logging"])
        self.assertEqual(
            render_errors(result.errors),
            "Invalid value for 'prompt_logging': expected 'metadata_only' because the "
            "full-text prompt log is not built in this release (got 'full'). "
            "Fix: Remove prompt_logging from /etc/gideon/site.yaml or set it to "
            "'metadata_only'; consult config/site.example.yaml.",
        )

    def test_prompt_logging_accepts_explicit_metadata_only(self) -> None:
        contents = EXAMPLE.read_text(encoding="utf-8")
        value = "metadata_only"
        result = load_site_text(contents + f"\nprompt_logging: {value}\n")
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.config is not None
        self.assertEqual(result.config.prompt_logging, value)

    def test_unbuilt_values_are_only_on_enum_leaves_and_are_disallowed(self) -> None:
        self.assertTrue(any(spec.enum_unbuilt for spec in FIELD_REGISTRY))
        for spec in FIELD_REGISTRY:
            for value, _ in spec.enum_unbuilt:
                with self.subTest(path=spec.path, value=value):
                    self.assertEqual(spec.kind, "enum")
                    self.assertNotIn(value, spec.allowed_values)

    def test_kept_turns_enum_accepts_off_and_the_allowed_intervals(self) -> None:
        contents = EXAMPLE.read_text(encoding="utf-8")
        allowed = ("off", "60d", "90d", "180d", "1y")
        for value in allowed:
            with self.subTest(value=value):
                result = load_site_text(contents + f"\nretention: {{kept_turns: {value}}}\n")
                self.assertTrue(result.ok, render_errors(result.errors))
                assert result.config is not None
                self.assertEqual(result.config.retention.kept_turns, value)

        invalid = load_site_text(contents + "\nretention: {kept_turns: bad}\n")
        self.assertEqual([error.key_path for error in invalid.errors], ["retention.kept_turns"])
        self.assertEqual(
            render_errors(invalid.errors),
            f"Invalid value for 'retention.kept_turns': expected one of: {', '.join(allowed)} "
            f"(got 'bad'). {GENERAL_FIX}",
        )

    def test_kept_turns_below_the_floor_has_a_specific_refusal_and_fix(self) -> None:
        contents = (FIXTURES / "bad-kept-turns.yaml").read_text(encoding="utf-8")
        fixture_value = yaml.safe_load(contents)["retention"]["kept_turns"]
        for value in ("1d", "7d", fixture_value):
            with self.subTest(value=value):
                result = load_site_text(contents.replace(
                    f"kept_turns: {fixture_value}", f"kept_turns: {value}"
                ))
                self.assertEqual([error.key_path for error in result.errors], ["retention.kept_turns"])
                self.assertEqual(
                    render_errors(result.errors),
                    "Invalid value for 'retention.kept_turns': expected 'off' or an interval "
                    f"of at least 60d (got {value!r}). "
                    "Fix: Set retention.kept_turns to 'off' or an interval of at least 60d in "
                    "/etc/gideon/site.yaml; consult config/site.example.yaml.",
                )

    def test_shape_refusals(self) -> None:
        cases = {
            "invalid timezone": ("office.timezone", "Not/AZone"),
            "invalid CIDR": ("lan_cidrs", ["not-a-cidr"]),
            "wrong scalar type": ("hostname", 42),
            "wrong list type": ("web.engines", "duckduckgo"),
        }
        for label, (path, value) in cases.items():
            with self.subTest(case=label):
                document = self._example_document()
                self._set_path(document, path, value)
                result = self._load_document(document)
                self.assertFalse(result.ok)
                self.assertIn(path, {error.key_path for error in result.errors})

        for path in ("lan_cidrs", "jurisdiction.districts", "alerts.recipients"):
            with self.subTest(empty_list=path):
                document = self._example_document()
                self._set_path(document, path, [])
                result = self._load_document(document)
                self.assertIn(path, {error.key_path for error in result.errors})

    def test_https_address_loads_empty_and_canonical_ipv4_addresses(self) -> None:
        for address in ("", "192.0.2.7", "198.51.100.7", "203.0.113.7"):
            with self.subTest(address=address):
                document = self._example_document()
                document["lan_cidrs"] = ["192.0.2.0/24"]
                document["https_only_cidrs"] = ["198.51.100.0/24"]
                document["https_address"] = address
                result = self._load_document(document)
                self.assertTrue(result.ok, render_errors(result.errors))
                assert result.config is not None
                self.assertEqual(result.config.https_address, address)
        spec = next(spec for spec in FIELD_REGISTRY if spec.path == "https_address")
        self.assertTrue(spec.office_value)

    def test_bad_https_address_fixture_has_a_specific_refusal_and_fix(self) -> None:
        self.assertEqual(
            self._render_fixture("bad-https-address.yaml"),
            "Invalid value for 'https_address': expected one address, not a range "
            f"with a prefix length. {HTTPS_ADDRESS_FIX}",
        )

    def test_https_address_refuses_invalid_forms_without_echoing_value(self) -> None:
        not_string = "expected a string"
        a_range = "expected one address, not a range with a prefix length"
        not_address = "expected an IPv4 address in canonical dotted form, never a name"
        cases = (
            ("integer", 42, not_string),
            ("boolean", False, not_address),
            ("null", None, not_string),
            ("list", ["192.0.2.7"], not_string),
            ("range", "192.0.2.0/24", a_range),
            ("host prefix", "192.0.2.7/32", a_range),
            ("hostname", "gideon.example.org", not_address),
            ("IPv6", "2001:db8::1", "expected an IPv4 address, not an IPv6 address"),
            (
                "IPv4-mapped IPv6",
                "::ffff:192.0.2.7",
                "expected an IPv4 address, not an IPv6 address",
            ),
            ("leading zero", "192.0.2.007", not_address),
            ("short form", "192.0.7", not_address),
            ("whitespace", "192.0.2.7 ", not_address),
            ("out of range", "192.0.2.256", not_address),
            ("URL", "https://192.0.2.7", not_address),
            ("port", "192.0.2.7:443", not_address),
            (
                "loopback",
                "127.0.0.1",
                "a loopback address cannot be reached from another device",
            ),
            (
                "other loopback",
                "127.0.0.2",
                "a loopback address cannot be reached from another device",
            ),
            ("unspecified", "0.0.0.0", "the unspecified address names no server"),
        )
        for label, value, detail in cases:
            with self.subTest(case=label):
                document = self._example_document()
                document["https_address"] = value
                result = self._load_document(document)
                self.assertFalse(result.ok)
                self.assertIsNone(result.config)
                self.assertEqual([error.key_path for error in result.errors], ["https_address"])
                rendered = render_errors(result.errors)
                self.assertEqual(
                    rendered,
                    f"Invalid value for 'https_address': {detail}. {HTTPS_ADDRESS_FIX}",
                )
                self.assertNotIn(str(value), rendered)

    def test_https_address_error_is_collected_with_other_errors(self) -> None:
        document = self._example_document()
        document["https_address"] = "192.0.2.7/32"
        del document["hostname"]
        result = self._load_document(document)
        self.assertFalse(result.ok)
        self.assertEqual([error.key_path for error in result.errors], ["hostname", "https_address"])
        self.assertEqual(
            render_errors(result.errors).splitlines()[-1],
            self._render_fixture("bad-https-address.yaml"),
        )

    def test_https_only_cidrs_loads_empty_and_canonical_ipv4_networks(self) -> None:
        for ranges in ([], ["198.51.100.0/24", "203.0.113.7/32"]):
            with self.subTest(ranges=ranges):
                document = self._example_document()
                document["https_only_cidrs"] = ranges
                result = self._load_document(document)
                self.assertTrue(result.ok, render_errors(result.errors))
                assert result.config is not None
                self.assertEqual(result.config.https_only_cidrs, ranges)
        spec = next(spec for spec in FIELD_REGISTRY if spec.path == "https_only_cidrs")
        self.assertTrue(spec.office_value)

    def test_optional_cidr_list_refusals_do_not_echo_office_values(self) -> None:
        first = "198.51.100.0/24"
        cases = (
            ("malformed", "not-a-cidr"),
            ("non-string", 98765),
            ("IPv6", "2001:db8::/32"),
            ("IPv6 zero prefix", "::/0"),
            ("host bits", "203.0.113.7/24"),
            ("bare host", "203.0.113.7"),
            ("dotted netmask", "203.0.113.0/255.255.255.0"),
            ("zero prefix", "0.0.0.0/0"),
            ("repeat", first),
        )
        for key in ("lan_cidrs", "https_only_cidrs", "ssh_only_cidrs"):
            for label, item in cases:
                with self.subTest(key=key, case=label):
                    document = self._example_document()
                    document[key] = [first, item]
                    result = self._load_document(document)
                    self.assertFalse(result.ok)
                    self.assertEqual([error.key_path for error in result.errors], [key])
                    error = result.errors[0]
                    self.assertIn(f"{key}[1]", error.problem)
                    rendered = render_errors(result.errors)
                    self.assertNotIn(first, rendered)
                    self.assertNotIn(str(item), rendered)
                    if label == "repeat":
                        self.assertIn(f"{key}[0]", error.problem)
                    if label == "zero prefix":
                        self.assertIn("prefix length of 0", error.problem)
                        self.assertIn("Name the networks", error.fix)
                        self.assertIn(key, error.fix)
                        self.assertNotIn("HTTPS", error.fix)
                        self.assertNotIn("SSH", error.fix)
                    else:
                        self.assertEqual(error.fix, GENERAL_FIX.removeprefix("Fix: "))

    def test_optional_cidr_lists_require_a_list(self) -> None:
        for key in ("lan_cidrs", "https_only_cidrs", "ssh_only_cidrs"):
            with self.subTest(key=key):
                document = self._example_document()
                document[key] = "198.51.100.0/24"
                result = self._load_document(document)
                self.assertEqual([error.key_path for error in result.errors], [key])
                self.assertIn("expected a list", result.errors[0].problem)
                self.assertNotIn("198.51.100.0/24", render_errors(result.errors))
                self.assertEqual(result.errors[0].fix, GENERAL_FIX.removeprefix("Fix: "))

    def test_lan_cidrs_requires_a_non_empty_list(self) -> None:
        document = self._example_document()
        document["lan_cidrs"] = []
        result = self._load_document(document)
        self.assertEqual([error.key_path for error in result.errors], ["lan_cidrs"])
        self.assertEqual(
            result.errors[0].problem,
            "Invalid value for 'lan_cidrs': expected a non-empty list of IPv4 CIDRs.",
        )
        self.assertEqual(result.errors[0].fix, GENERAL_FIX.removeprefix("Fix: "))
        self.assertNotIn("[]", render_errors(result.errors))

    def test_https_only_cidrs_counts_split_and_nested_ranges_once(self) -> None:
        for ranges in (
            ["198.51.100.0/24", "203.0.113.0/24"],
            ["198.51.100.0/25", "198.51.100.128/25", "203.0.113.0/24"],
            ["198.51.100.0/25", "198.51.100.0/24", "203.0.113.0/24"],
            ["198.51.100.0/24", "203.0.113.0/24", "198.51.100.0/25"],
        ):
            with self.subTest(ranges=ranges):
                document = self._example_document()
                document["https_only_cidrs"] = ranges
                result = self._load_document(document)
                self.assertTrue(result.ok, render_errors(result.errors))
                assert result.config is not None
                self.assertEqual(result.config.https_only_cidrs, ranges)

    def test_https_only_cidrs_refuses_split_address_space(self) -> None:
        for ranges in (
            ["0.0.0.0/1", "128.0.0.0/1"],
            ["0.0.0.0/2", "64.0.0.0/2", "128.0.0.0/2", "192.0.0.0/2"],
        ):
            with self.subTest(ranges=ranges):
                document = self._example_document()
                document["https_only_cidrs"] = ranges
                result = self._load_document(document)
                self.assertEqual([error.problem for error in result.errors], [
                    f"https_only_cidrs[0] brings the total above {HTTPS_ONLY_MAX_ADDRESSES} distinct addresses.",
                ])
                for value in ranges:
                    self.assertNotIn(value.split("/")[0], render_errors(result.errors))

    def test_address_limits_refuse_the_first_excess_address(self) -> None:
        for key, limit, scope in (
            ("lan_cidrs", LAN_MAX_ADDRESSES, "own networks"),
            ("https_only_cidrs", HTTPS_ONLY_MAX_ADDRESSES, "VPN pools"),
            ("ssh_only_cidrs", SSH_ONLY_MAX_ADDRESSES, "VPN pools"),
        ):
            prefix = 32 - (limit - 1).bit_length()
            network = ipaddress.IPv4Network(("198.18.0.0", prefix))
            ranges = [str(network)] if key == "lan_cidrs" else [
                str(subnet) for subnet in network.subnets()
            ]
            document = self._example_document()
            document[key] = ranges
            result = self._load_document(document)
            self.assertTrue(result.ok, render_errors(result.errors))
            for entries, index in (
                ([str(network.supernet())], 0),
                ([*ranges, "203.0.113.7/32"], len(ranges)),
            ):
                with self.subTest(key=key, entries=entries):
                    document[key] = entries
                    result = self._load_document(document)
                    self.assertEqual([error.key_path for error in result.errors], [key])
                    error = result.errors[0]
                    self.assertEqual(
                        error.problem,
                        f"{key}[{index}] brings the total above {limit} distinct addresses.",
                    )
                    self.assertEqual(
                        error.fix,
                        f"Name the office's {scope} alone in {key} in /etc/gideon/site.yaml.",
                    )
                    rendered = render_errors(result.errors)
                    for value in entries:
                        self.assertNotIn(value.split("/")[0], rendered)

    def test_address_limits_follow_overlap_errors_in_registry_order(self) -> None:
        document = self._example_document()
        document["lan_cidrs"] = ["198.18.0.0/15"]
        document["https_only_cidrs"] = ["198.18.0.0/15"]
        result = self._load_document(document)
        self.assertEqual([error.problem for error in result.errors], [
            "https_only_cidrs[0] repeats lan_cidrs[0].",
            f"lan_cidrs[0] brings the total above {LAN_MAX_ADDRESSES} distinct addresses.",
            f"https_only_cidrs[0] brings the total above {HTTPS_ONLY_MAX_ADDRESSES} distinct addresses.",
        ])

    def test_https_only_cidrs_refuses_every_pair_of_equal_networks(self) -> None:
        document = self._example_document()
        document["lan_cidrs"] = ["192.0.2.0/24", "203.0.113.7/32"]
        document["https_only_cidrs"] = ["203.0.113.7/32", "192.0.2.0/24"]
        result = self._load_document(document)
        self.assertFalse(result.ok)
        self.assertEqual([error.key_path for error in result.errors], ["https_only_cidrs"] * 2)
        self.assertEqual([error.problem for error in result.errors], [
            "https_only_cidrs[0] repeats lan_cidrs[1].",
            "https_only_cidrs[1] repeats lan_cidrs[0].",
        ])
        for error in result.errors:
            self.assertEqual(
                error.fix,
                "Keep the range in lan_cidrs to open HTTPS and SSH or "
                "in https_only_cidrs to open HTTPS alone in /etc/gideon/site.yaml.",
            )
        rendered = render_errors(result.errors)
        for address in ("192.0.2.0", "203.0.113.7"):
            self.assertNotIn(address, rendered)

    def test_https_only_cidrs_allows_overlapping_unequal_networks(self) -> None:
        document = self._example_document()
        document["lan_cidrs"] = ["192.0.2.0/24", "198.51.100.0/25"]
        document["https_only_cidrs"] = ["192.0.2.0/25", "198.51.100.0/24"]
        result = self._load_document(document)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.config is not None
        self.assertEqual(result.config.https_only_cidrs, ["192.0.2.0/25", "198.51.100.0/24"])

    def test_identical_entry_rule_requires_two_valid_lists(self) -> None:
        for invalid_key in ("lan_cidrs", "https_only_cidrs"):
            with self.subTest(key=invalid_key):
                document = self._example_document()
                document["lan_cidrs"] = ["192.0.2.0/24"]
                document["https_only_cidrs"] = ["192.0.2.0/24"]
                document[invalid_key] = ["192.0.2.0/24", "not-a-cidr"]
                result = self._load_document(document)
                self.assertEqual([error.key_path for error in result.errors], [invalid_key])
                self.assertNotIn("repeats", render_errors(result.errors))
        document = self._example_document()
        del document["lan_cidrs"]
        document["https_only_cidrs"] = ["192.0.2.0/24"]
        result = self._load_document(document)
        self.assertEqual([error.key_path for error in result.errors], ["lan_cidrs"])
        self.assertEqual(
            result.errors[0].problem,
            "Missing required key 'lan_cidrs'; see config/site.example.yaml:20.",
        )

    def test_ssh_only_cidrs_loads_empty_and_canonical_ipv4_networks(self) -> None:
        """The optional list accepts the office VPN pools."""

        for ranges in ([], ["198.51.100.0/25", "203.0.113.7/32"]):
            with self.subTest(ranges=ranges):
                document = self._example_document()
                document["ssh_only_cidrs"] = ranges
                result = self._load_document(document)
                self.assertTrue(result.ok, render_errors(result.errors))
                assert result.config is not None
                self.assertEqual(result.config.ssh_only_cidrs, ranges)
        spec = next(spec for spec in FIELD_REGISTRY if spec.path == "ssh_only_cidrs")
        self.assertTrue(spec.office_value)

    def test_ssh_only_cidrs_may_also_gain_https(self) -> None:
        document = self._example_document()
        document["lan_cidrs"] = ["192.0.2.0/24", "203.0.113.0/24"]
        document["https_only_cidrs"] = ["198.51.100.0/24"]
        document["ssh_only_cidrs"] = ["198.51.100.0/24"]
        result = self._load_document(document)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.config is not None
        self.assertEqual(result.config.ssh_only_cidrs, result.config.https_only_cidrs)

    def test_ssh_only_cidrs_refuses_lan_overlap_in_either_direction(self) -> None:
        for lan, ssh in (
            ("192.0.2.0/24", "192.0.2.0/24"),
            ("192.0.2.0/24", "192.0.2.128/25"),
            ("192.0.2.128/25", "192.0.2.0/24"),
        ):
            with self.subTest(lan=lan, ssh=ssh):
                document = self._example_document()
                document["lan_cidrs"] = ["203.0.113.0/24", lan]
                document["ssh_only_cidrs"] = [ssh]
                result = self._load_document(document)
                self.assertFalse(result.ok)
                self.assertEqual([error.key_path for error in result.errors], ["ssh_only_cidrs"])
                error = result.errors[0]
                self.assertEqual(error.problem, "ssh_only_cidrs[0] overlaps lan_cidrs[1].")
                self.assertIn("already has SSH access through lan_cidrs", error.fix)
                self.assertIn("keep it in one list", error.fix)
                rendered = render_errors(result.errors)
                for value in (lan, ssh):
                    self.assertNotIn(value.split("/")[0], rendered)

    def test_ssh_only_cidrs_counts_distinct_addresses_at_the_bound(self) -> None:
        for ranges in (
            ["198.51.100.0/24", "203.0.113.0/24"],
            ["198.51.100.0/25", "198.51.100.128/25", "203.0.113.0/25", "203.0.113.128/25"],
            ["198.51.100.128/25", "198.51.100.0/24", "203.0.113.0/24"],
            ["198.51.100.0/24", "203.0.113.0/24", "198.51.100.128/25"],
        ):
            with self.subTest(ranges=ranges):
                document = self._example_document()
                document["ssh_only_cidrs"] = ranges
                result = self._load_document(document)
                self.assertTrue(result.ok, render_errors(result.errors))
                assert result.config is not None
                self.assertEqual(result.config.ssh_only_cidrs, ranges)

    def test_ssh_only_cidrs_refuses_first_entry_exceeding_address_bound(self) -> None:
        cases = (
            # A single network wider than the bound.
            (["198.18.0.0/20"], 0),
            # Exactly one extra distinct address at the refused index.
            (["198.51.100.0/24", "203.0.113.0/24", "198.18.0.7/32"], 2),
            (["198.51.100.0/25", "198.51.100.128/25", "203.0.113.0/25", "203.0.113.128/25", "198.18.0.7/32"], 4),
            (["198.51.100.128/25", "198.51.100.0/24", "203.0.113.0/24", "198.18.0.7/32"], 3),
            (["198.51.100.0/24", "203.0.113.0/24", "198.51.100.128/25", "198.18.0.7/32", "198.18.0.8/32"], 3),
        )
        for ranges, index in cases:
            with self.subTest(ranges=ranges):
                document = self._example_document()
                document["ssh_only_cidrs"] = ranges
                result = self._load_document(document)
                self.assertFalse(result.ok)
                self.assertEqual([error.key_path for error in result.errors], ["ssh_only_cidrs"])
                error = result.errors[0]
                self.assertEqual(
                    error.problem,
                    f"ssh_only_cidrs[{index}] brings the total above "
                    f"{SSH_ONLY_MAX_ADDRESSES} distinct addresses.",
                )
                self.assertEqual(
                    error.fix,
                    "Name the office's VPN pools alone in ssh_only_cidrs in /etc/gideon/site.yaml.",
                )
                rendered = render_errors(result.errors)
                for value in ranges:
                    self.assertNotIn(value.split("/")[0], rendered)

    def test_docker_address_pool_refuses_overlap_with_ssh_only_cidr(self) -> None:
        document = self._example_document()
        document["docker_address_pool"] = "198.18.0.0/16"
        document["ssh_only_cidrs"] = ["203.0.113.7/32", "198.18.1.0/25"]
        result = self._load_document(document)
        self.assertFalse(result.ok)
        self.assertEqual([error.key_path for error in result.errors], ["docker_address_pool"])
        self.assertEqual(result.errors[0].problem, "docker_address_pool overlaps ssh_only_cidrs[1].")
        self.assertEqual(
            result.errors[0].fix,
            "State a Docker address pool outside the office's networks in "
            "/etc/gideon/site.yaml; consult config/site.example.yaml.",
        )
        for address in ("198.18.0.0", "198.18.1.0", "203.0.113.7"):
            self.assertNotIn(address, render_errors(result.errors))

    def test_docker_address_pool_refuses_invalid_cidrs_with_fixes(self) -> None:
        """The address pool must be a canonical, sufficiently wide IPv4 network."""

        fixture = load_site(FIXTURES / "bad-docker-address-pool.yaml")
        self.assertEqual([error.key_path for error in fixture.errors], ["docker_address_pool"])
        self.assertIn("expected an IPv4 network in address/prefix-length form", fixture.errors[0].problem)
        self.assertEqual(fixture.errors[0].fix, GENERAL_FIX.removeprefix("Fix: "))

        cases: dict[str, tuple[object, str]] = {
            "non-string": (42, "expected an IPv4 network in address/prefix-length form"),
            "non-CIDR": ("not-a-cidr", "expected an IPv4 network in address/prefix-length form"),
            "IPv6": ("2001:db8::/32", "expected an IPv4 network in address/prefix-length form"),
            "dotted netmask": ("198.18.0.0/255.255.0.0", "expected an IPv4 network in address/prefix-length form"),
            "leading zero": ("198.018.0.0/16", "expected an IPv4 network in address/prefix-length form"),
            "too narrow": ("198.18.0.0/21", "a /21 pool holds fewer than 16 networks of /24; state /20 or wider"),
        }
        for label, (value, reason) in cases.items():
            with self.subTest(case=label):
                document = self._example_document()
                document["docker_address_pool"] = value
                result = self._load_document(document)
                self.assertEqual([error.key_path for error in result.errors], ["docker_address_pool"])
                self.assertIn(reason, result.errors[0].problem)
                self.assertEqual(result.errors[0].fix, GENERAL_FIX.removeprefix("Fix: "))

    def test_docker_address_pool_refuses_overlap_with_lan_cidr(self) -> None:
        """An office LAN inside the pool is refused at site load."""

        document = self._example_document()
        document["docker_address_pool"] = "198.18.0.0/16"
        document["lan_cidrs"] = ["192.0.2.0/24", "198.18.0.0/24"]
        result = self._load_document(document)
        self.assertEqual([error.key_path for error in result.errors], ["docker_address_pool"])
        self.assertEqual(result.errors[0].problem, "docker_address_pool overlaps lan_cidrs[1].")
        self.assertIn("outside the office's networks", result.errors[0].fix)
        self.assertIn("config/site.example.yaml", result.errors[0].fix)

    def test_docker_address_pool_refuses_overlaps_in_both_lists_without_addresses(self) -> None:
        document = self._example_document()
        document["docker_address_pool"] = "198.18.0.0/16"
        document["lan_cidrs"] = ["192.0.2.0/24", "198.18.0.0/24"]
        document["https_only_cidrs"] = ["203.0.113.0/24", "198.18.1.0/25", "198.18.2.0/25"]
        result = self._load_document(document)
        self.assertFalse(result.ok)
        self.assertEqual([error.key_path for error in result.errors], ["docker_address_pool"] * 3)
        self.assertEqual([error.problem for error in result.errors], [
            "docker_address_pool overlaps lan_cidrs[1].",
            "docker_address_pool overlaps https_only_cidrs[1].",
            "docker_address_pool overlaps https_only_cidrs[2].",
        ])
        for error in result.errors:
            self.assertEqual(
                error.fix,
                "State a Docker address pool outside the office's networks in "
                "/etc/gideon/site.yaml; consult config/site.example.yaml.",
            )
        rendered = render_errors(result.errors)
        for address in ("198.18.0.0", "198.18.1.0", "198.18.2.0", "192.0.2.0", "203.0.113.0"):
            self.assertNotIn(address, rendered)

    def test_pool_still_judges_a_valid_list_when_the_other_is_invalid(self) -> None:
        for valid_key, invalid_key in (
            ("lan_cidrs", "https_only_cidrs"),
            ("https_only_cidrs", "lan_cidrs"),
        ):
            with self.subTest(valid_key=valid_key):
                document = self._example_document()
                document["docker_address_pool"] = "198.18.0.0/16"
                document[valid_key] = ["198.18.0.0/24"]
                document[invalid_key] = ["not-a-cidr"]
                result = self._load_document(document)
                self.assertEqual(
                    [error.key_path for error in result.errors],
                    [invalid_key, "docker_address_pool"],
                )
                self.assertEqual(result.errors[1].problem, f"docker_address_pool overlaps {valid_key}[0].")
                self.assertNotIn("198.18.0.0", render_errors(result.errors))

    def test_docker_address_pool_loads_empty_and_wide_networks(self) -> None:
        """An unset pool and pools with at least sixteen /24s reach SiteConfig."""

        for pool in ("", "198.18.0.0/20", "198.18.0.0/16"):
            with self.subTest(pool=pool):
                document = self._example_document()
                document["docker_address_pool"] = pool
                result = self._load_document(document)
                self.assertTrue(result.ok, render_errors(result.errors))
                self.assertIsNotNone(result.config)
                assert result.config is not None
                self.assertEqual(result.config.docker_address_pool, pool)

    def test_web_engines_and_domain_filter_refusals(self) -> None:
        """The three web keys accept seven engine names and bare domains."""

        allowed = "duckduckgo, brave, bing, startpage, wikipedia, google, mojeek"
        self.assertEqual(
            self._render_fixture("bad-engines.yaml"),
            f"Invalid value for 'web.engines': expected each entry to be one of: {allowed} "
            f"(got ['duckduckgo', 'nope', 'duckduckgo']). {GENERAL_FIX}",
        )
        rendered = self._render_fixture("bad-domain-filter.yaml")
        self.assertIn("Invalid value for 'web.domain_filter': expected a bare domain name such as law.cornell.edu", rendered)
        self.assertTrue(rendered.endswith(GENERAL_FIX))

        document = self._example_document()
        self._set_path(document, "web.engines", ["duckduckgo", "duckduckgo"])
        result = self._load_document(document)
        self.assertIn("expected no repeated entry", render_errors(result.errors))

        document = self._example_document()
        self._set_path(document, "web.engines", [])
        result = self._load_document(document)
        self.assertFalse(result.ok)
        error = next(error for error in result.errors if error.key_path == "web.engines")
        self.assertIn("at least one engine while web.search is on", error.problem)
        self.assertIn("web.search: off", error.fix)
        self._set_path(document, "web.search", "off")
        self.assertTrue(self._load_document(document).ok)

        document = self._example_document()
        self._set_path(document, "web.engines", ["google", "wikipedia"])
        self._set_path(document, "web.domain_filter", ["law.cornell.edu", "uscourts.gov", "a-b.c1.example"])
        result = self._load_document(document)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.config is not None
        self.assertEqual(result.config.web.engines, ["google", "wikipedia"])
        self.assertEqual(result.config.web.domain_filter, ["law.cornell.edu", "uscourts.gov", "a-b.c1.example"])
        for bad in ("Law.Cornell.edu", "localhost", "-a.example", "a..example", "a.example/path", "127.0.0.1", "192.0.2.0/24"):
            with self.subTest(domain=bad):
                document = self._example_document()
                self._set_path(document, "web.domain_filter", [bad])
                self.assertFalse(self._load_document(document).ok)

    def test_backup_retention_days_have_a_positive_lower_bound(self) -> None:
        for path in ("backup.local_days", "backup.remote_days"):
            for value in (0, -1):
                with self.subTest(path=path, value=value):
                    document = self._example_document()
                    self._set_path(document, path, value)
                    result = self._load_document(document)
                    self.assertFalse(result.ok)
                    self.assertEqual([error.key_path for error in result.errors], [path])
                    rendered = render_errors(result.errors)
                    self.assertIn(path, rendered)
                    self.assertIn("at least 1", rendered)
                    self.assertIn(f"Set {path} to at least 1", rendered)

    def test_scalar_section_reports_mapping_error_without_missing_cascade(self) -> None:
        document = self._example_document()
        document["auth"] = "not a mapping"
        result = self._load_document(document)

        self.assertEqual([error.key_path for error in result.errors], ["auth"])
        self.assertIn("expected a mapping", render_errors(result.errors))
        self.assertNotIn("auth.ldap.host", render_errors(result.errors))

    def test_multiple_errors_are_collected_from_one_fixture(self) -> None:
        result = load_site(FIXTURES / "multiple-errors.yaml")
        paths = {error.key_path for error in result.errors}
        self.assertFalse(result.ok)
        self.assertTrue(
            {
                "office.short_nam",
                "office.short_name",
                "office.timezone",
                "lan_cidrs",
                "web.search",
            }.issubset(paths)
        )
        rendered = render_errors(result.errors)
        self.assertGreaterEqual(len(rendered.splitlines()), 5)
        for line, error in zip(rendered.splitlines(), result.errors, strict=True):
            self.assertTrue(line.endswith(error.fix))

    def test_search_base_derivation_and_string_search_enum(self) -> None:
        self.assertEqual(
            derive_search_base("example.org"), "DC=example,DC=org"
        )
        for value in ("on", "off"):
            with self.subTest(value=value):
                document = self._example_document()
                document["web"] = {"search": value}
                result = self._load_document(document)
                self.assertTrue(result.ok)
                self.assertIsNotNone(result.config)
                assert result.config is not None
                self.assertEqual(result.config.web.search, value)

        for value in ("true", "yes"):
            with self.subTest(value=value):
                contents = (
                    (FIXTURES / "unknown-key.yaml").read_text(encoding="utf-8")
                    + f"\nweb:\n  search: {value}\n"
                )
                result = self._load_text(contents)
                self.assertFalse(result.ok)
                self.assertEqual(result.errors[0].key_path, "office.short_nam")
                self.assertIn("web.search", {error.key_path for error in result.errors})

    def test_yaml_safe_loader_resolver_isolation(self) -> None:
        self.assertIs(yaml.safe_load("value: true")["value"], True)

    def test_example_line_table_points_at_each_key(self) -> None:
        lines = EXAMPLE.read_text(encoding="utf-8").splitlines()
        self.assertEqual(_EXAMPLE_LINES["https_address"], _EXAMPLE_LINES["hostname"] + 1)
        self.assertTrue(lines[_EXAMPLE_LINES["https_address"] - 1].startswith('# https_address: ""'))
        self.assertEqual(_EXAMPLE_LINES["https_only_cidrs"], 21)
        self.assertTrue(lines[20].startswith("# https_only_cidrs: []"))
        self.assertEqual(_EXAMPLE_LINES["ssh_only_cidrs"], 22)
        self.assertTrue(lines[21].startswith("# ssh_only_cidrs: []"))
        self.assertTrue(lines[_EXAMPLE_LINES["backup.target.protected_path"] - 1].lstrip().startswith("# protected_path:"))
        for path, line_number in _EXAMPLE_LINES.items():
            with self.subTest(path=path):
                key = path.rsplit(".", 1)[-1]
                self.assertGreaterEqual(line_number, 1)
                self.assertLessEqual(line_number, len(lines))
                self.assertIn(f"{key}:", lines[line_number - 1])

    def test_protected_path_accepts_an_absolute_path_inside_the_live_directory(self) -> None:
        document = self._example_document()
        backup = cast(dict[str, object], document["backup"])
        target = cast(dict[str, object], backup["target"])
        value = str(target["path"]) + "/#snapshot"
        target["protected_path"] = value
        loaded = self._load_document(document)
        self.assertTrue(loaded.ok, render_errors(loaded.errors))
        assert loaded.config is not None
        self.assertEqual(loaded.config.backup.target.protected_path, value)

    def test_invalid_protected_paths_refuse_alongside_other_errors(self) -> None:
        for form in ("relative", "", "/fictitious\npath", "equal", "trailing-slash"):
            with self.subTest(form=form):
                document = self._example_document()
                backup = cast(dict[str, object], document["backup"])
                target = cast(dict[str, object], backup["target"])
                target["protected_path"] = (
                    str(target["path"]) if form == "equal"
                    else str(target["path"]) + "/" if form == "trailing-slash"
                    else form
                )
                del document["hostname"]
                loaded = self._load_document(document)
                self.assertIsNone(loaded.config)
                self.assertEqual({error.key_path for error in loaded.errors}, {"hostname", "backup.target.protected_path"})
                error = next(error for error in loaded.errors if error.key_path == "backup.target.protected_path")
                self.assertEqual(error.fix, GENERAL_FIX.removeprefix("Fix: "))
                self.assertNotIn(str(target["path"]), error.problem)

    def test_loader_refusals_have_problem_specific_fixes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            duplicate = root / "duplicate.yaml"
            duplicate.write_text("key: one\nkey: two\n", encoding="utf-8")
            result = read_site_file(duplicate)
            self.assertIn("duplicate mapping key", result.errors[0].problem)
            self.assertEqual(result.errors[0].fix, GENERAL_FIX.removeprefix("Fix: "))

            empty = root / "empty.yaml"
            empty.write_bytes(b"")
            result = read_site_file(empty)
            self.assertIn("site file is empty", render_errors(result.errors))
            self.assertTrue(render_errors(result.errors).endswith(GENERAL_FIX))

            non_mapping = root / "sequence.yaml"
            non_mapping.write_text("- one\n- two\n", encoding="utf-8")
            result = read_site_file(non_mapping)
            self.assertIn("root must be a mapping", render_errors(result.errors))
            self.assertTrue(render_errors(result.errors).endswith(GENERAL_FIX))

            parse_error = root / "parse.yaml"
            parse_error.write_text("office:\n  name: [\n", encoding="utf-8")
            result = read_site_file(parse_error)
            rendered = render_errors(result.errors)
            self.assertIn("YAML parse error", rendered)
            self.assertIn("line 3", rendered)
            self.assertTrue(rendered.endswith(GENERAL_FIX))

            undecodable = root / "undecodable.yaml"
            undecodable.write_bytes(b"office: \xff\n")
            result = read_site_file(undecodable)
            rendered = render_errors(result.errors)
            self.assertIn("not valid UTF-8", rendered)
            self.assertIn(f"Re-save {undecodable} as UTF-8.", rendered)

            missing = root / "missing.yaml"
            result = read_site_file(missing)
            rendered = render_errors(result.errors)
            self.assertIn(f"Create {missing} from config/site.example.yaml.", rendered)

            unreadable = root / "unreadable.yaml"
            unreadable.write_text("key: value\n", encoding="utf-8")
            if os.geteuid() == 0:
                self.skipTest("root can read chmod 000 files")
            unreadable.chmod(0)
            try:
                result = read_site_file(unreadable)
                rendered = render_errors(result.errors)
                self.assertIn("unreadable", rendered)
                self.assertIn(
                    f"Correct ownership and mode so the process can read {unreadable}.",
                    rendered,
                )
            finally:
                unreadable.chmod(0o600)

    def _render_fixture(self, filename: str) -> str:
        result = load_site(FIXTURES / filename)
        self.assertFalse(result.ok)
        return render_errors(result.errors)

    @staticmethod
    def _example_document() -> dict[str, object]:
        return copy.deepcopy(yaml.safe_load(EXAMPLE.read_text(encoding="utf-8")))

    def _load_document(self, document: dict[str, object]):
        return self._load_text(yaml.safe_dump(document, sort_keys=False))

    @staticmethod
    def _load_text(contents: str):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as handle:
            handle.write(contents)
            handle.flush()
            return load_site(handle.name)

    @staticmethod
    def _set_path(document: dict[str, object], path: str, value: object) -> None:
        parts = path.split(".")
        current: dict[str, object] = document
        for part in parts[:-1]:
            child = current.get(part)
            if not isinstance(child, dict):
                child = {}
                current[part] = child
            current = cast(dict[str, object], child)
        current[parts[-1]] = value
