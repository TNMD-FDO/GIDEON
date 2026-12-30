"""Contracts for the committed egress allowlist and its loader."""

import runpy
import unittest
from pathlib import Path

import yaml  # type: ignore[import-untyped]
from test_improvement_triggers import DictHost

from gideon.host.egress import (
    ALLOWLIST_FIX,
    default_egress_path,
    load_egress_allowlist,
    render_errors,
    validate_egress_allowlist,
)
from gideon.host.steps import docker as docker_step

ARTIFACT = Path("config/egress.yaml")
FAKE_PATH = "/fictitious/egress.yaml"


class CommittedArtifact(unittest.TestCase):
    def test_committed_artifact_loads_with_all_groups(self) -> None:
        result = load_egress_allowlist(ARTIFACT)

        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.allowlist is not None
        self.assertEqual(result.allowlist.version, 11)
        self.assertEqual(
            [group.name for group in result.allowlist.groups],
            ["host-provisioning", "install-upgrade", "corpus", "image-build", "archive", "browser-tools"],
        )

    def test_archive_group_has_the_box_endpoints_without_status_overrides(self) -> None:
        result = load_egress_allowlist(ARTIFACT)
        assert result.allowlist is not None
        group = result.allowlist.group("archive")
        assert group is not None
        self.assertEqual(
            [(entry.host, entry.probe_url, entry.expect) for entry in group.hosts],
            [
                ("api.box.com", "https://api.box.com/2.0/", ()),
                ("upload.box.com", "https://upload.box.com/api/2.0/", ()),
            ],
        )

    def test_install_upgrade_group_pins_live_hf_hosts(self) -> None:
        """cdn-lfs.huggingface.co is retired (NXDOMAIN, verified 2026-09-01)."""

        result = load_egress_allowlist(ARTIFACT)
        assert result.allowlist is not None
        group = result.allowlist.group("install-upgrade")
        assert group is not None
        entries = {entry.host: entry for entry in group.hosts}
        self.assertNotIn("cdn-lfs.huggingface.co", entries)
        for host in ("cdn-lfs.hf.co", "cdn-lfs-us-1.hf.co", "cas-bridge.xethub.hf.co"):
            self.assertIn(host, entries)
            self.assertEqual(entries[host].expect, (403,))
        self.assertEqual(entries["ghcr.io"].probe_url, "https://ghcr.io/v2/")
        self.assertEqual(entries["ghcr.io"].expect, ())
        self.assertEqual(
            entries["pkg-containers.githubusercontent.com"].expect,
            (400,),
        )

    def test_host_provisioning_group_has_the_image_hosts(self) -> None:
        """The provisioning group holds the registry image host and the VM image host."""

        result = load_egress_allowlist(ARTIFACT)
        assert result.allowlist is not None
        group = result.allowlist.group("host-provisioning")
        assert group is not None
        hosts = {entry.host for entry in group.hosts}
        self.assertIn("registry-1.docker.io", hosts)
        self.assertIn("auth.docker.io", hosts)
        self.assertIn("production.cloudfront.docker.com", hosts)
        self.assertIn("cloud-images.ubuntu.com", hosts)
        self.assertIn("objects.githubusercontent.com", hosts)

    def test_ubuntu_probes_read_the_pinned_suite_index(self) -> None:
        """Canonical's mirrors answer 403 to a directory, 200 to a suite index."""

        result = load_egress_allowlist(ARTIFACT)
        assert result.allowlist is not None
        group = result.allowlist.group("host-provisioning")
        assert group is not None
        entries = {entry.host: entry for entry in group.hosts}
        self.assertEqual(
            (
                entries["archive.ubuntu.com"].probe_url,
                entries["security.ubuntu.com"].probe_url,
            ),
            (
                f"https://archive.ubuntu.com/ubuntu/dists/{docker_step._SUITE}/InRelease",
                f"https://security.ubuntu.com/ubuntu/dists/{docker_step._SUITE}-security/InRelease",
            ),
        )
        self.assertEqual(entries["archive.ubuntu.com"].expect, ())
        self.assertEqual(entries["security.ubuntu.com"].expect, ())

    def test_image_build_group_holds_the_build_hosts(self) -> None:
        """Builds fetch packages, the OpenSearch plugin zip, CPU wheels and OCR models."""

        result = load_egress_allowlist(ARTIFACT)
        assert result.allowlist is not None
        group = result.allowlist.group("image-build")
        assert group is not None
        self.assertEqual(
            [entry.host for entry in group.hosts],
            [
                "apt.postgresql.org",
                "deb.debian.org",
                "pypi.org",
                "files.pythonhosted.org",
                "github.com",
                "release-assets.githubusercontent.com",
                "download.pytorch.org",
                "download-r2.pytorch.org",
                "www.modelscope.cn",
                "cdn-lfs-cn-1.modelscope.cn",
            ],
        )
        for entry in group.hosts:
            self.assertTrue(entry.probe_url.startswith("https://"))
        for host in ("github.com", "release-assets.githubusercontent.com"):
            entry = next(entry for entry in group.hosts if entry.host == host)
            self.assertEqual(entry.probe_url, f"https://{host}/")

    def test_ocr_hosts_are_for_image_builds_alone(self) -> None:
        """ModelScope's two hosts serve builds alone, and cover every host the fetch may reach."""

        result = load_egress_allowlist(ARTIFACT)
        assert result.allowlist is not None
        group = result.allowlist.group("image-build")
        assert group is not None
        entries = {entry.host: entry for entry in group.hosts}
        for host, expected in (("www.modelscope.cn", ()), ("cdn-lfs-cn-1.modelscope.cn", (403,))):
            with self.subTest(host=host):
                self.assertEqual(entries[host].probe_url, f"https://{host}/")
                self.assertEqual(entries[host].expect, expected)
                self.assertEqual(
                    [g.name for g in result.allowlist.groups if any(e.host == host for e in g.hosts)],
                    ["image-build"],
                )

        image = Path("images/gideon-parse")
        # Load the script without writing bytecode into the image's build directory.
        read_pins = runpy.run_path(str(image / "fetch-models.py"))["read_pins"]
        hosts, _ = read_pins(image / "model-files.txt")
        self.assertLessEqual(hosts, entries.keys())

    def test_default_path_points_at_the_committed_artifact(self) -> None:
        self.assertEqual(default_egress_path().resolve(), ARTIFACT.resolve())


def _document(**overrides: object) -> dict[str, object]:
    document: dict[str, object] = {
        "version": 1,
        "groups": {
            "host-provisioning": [{"host": "a.example", "probe_url": "https://a.example/"}],
            "install-upgrade": [{"host": "b.example", "probe_url": "https://b.example/"}],
            "corpus": [{"host": "c.example", "probe_url": "https://c.example/"}],
            "image-build": [{"host": "d.example", "probe_url": "https://d.example/"}],
            "archive": [{"host": "archive.example", "probe_url": "https://archive.example/"}],
            "browser-tools": [{"host": "e.example", "probe_url": "https://e.example/"}],
        },
    }
    document.update(overrides)
    return document


class Validation(unittest.TestCase):
    def assert_refuses(self, document: dict[str, object], fragment: str) -> None:
        host = DictHost(files={FAKE_PATH: yaml.safe_dump(document)})
        result = load_egress_allowlist(FAKE_PATH, host=host)
        self.assertFalse(result.ok)
        self.assertIsNone(result.allowlist)
        errors = result.errors
        rendered = render_errors(errors)
        self.assertTrue(errors, "expected a refusal")
        self.assertIn(fragment, rendered)
        for line, error in zip(rendered.splitlines(), errors, strict=True):
            self.assertEqual(error.fix, ALLOWLIST_FIX)
            self.assertTrue(line.endswith(f"Fix: {error.fix}"))

    def test_valid_document_has_no_errors(self) -> None:
        self.assertEqual(validate_egress_allowlist(_document()), [])

    def test_missing_version_refuses(self) -> None:
        document = _document()
        del document["version"]
        self.assert_refuses(document, "version")

    def test_non_positive_version_refuses(self) -> None:
        self.assert_refuses(_document(version=0), "version")

    def test_unknown_root_key_refuses(self) -> None:
        self.assert_refuses(_document(verison=1), "verison")

    def test_unknown_group_refuses(self) -> None:
        document = _document()
        groups = document["groups"]
        assert isinstance(groups, dict)
        groups["staging"] = []
        self.assert_refuses(document, "staging")

    def test_missing_group_refuses(self) -> None:
        document = _document()
        groups = document["groups"]
        assert isinstance(groups, dict)
        del groups["corpus"]
        self.assert_refuses(document, "corpus")

    def test_duplicate_host_within_group_refuses(self) -> None:
        document = _document()
        groups = document["groups"]
        assert isinstance(groups, dict)
        groups["corpus"] = [
            {"host": "c.example", "probe_url": "https://c.example/"},
            {"host": "c.example", "probe_url": "https://c.example/again"},
        ]
        self.assert_refuses(document, "unique")

    def test_non_url_probe_refuses(self) -> None:
        document = _document()
        groups = document["groups"]
        assert isinstance(groups, dict)
        groups["corpus"] = [{"host": "c.example", "probe_url": "ftp://c.example/"}]
        self.assert_refuses(document, "probe_url")

    def test_expect_must_be_a_non_empty_status_list(self) -> None:
        document = _document()
        groups = document["groups"]
        assert isinstance(groups, dict)
        for bad in ([], [200, True], ["403"], [42], 403):
            groups["corpus"] = [
                {"host": "c.example", "probe_url": "https://c.example/", "expect": bad}
            ]
            with self.subTest(bad=bad):
                self.assert_refuses(document, "expect")

    def test_valid_expect_list_is_accepted(self) -> None:
        document = _document()
        groups = document["groups"]
        assert isinstance(groups, dict)
        groups["corpus"] = [
            {"host": "c.example", "probe_url": "https://c.example/", "expect": [403]}
        ]
        self.assertEqual(validate_egress_allowlist(document), [])

    def test_entry_unknown_key_refuses(self) -> None:
        document = _document()
        groups = document["groups"]
        assert isinstance(groups, dict)
        groups["corpus"] = [
            {"host": "c.example", "probe_url": "https://c.example/", "port": 443}
        ]
        self.assert_refuses(document, "port")


class Loading(unittest.TestCase):
    def test_the_fix_restores_from_the_tag_and_points_at_the_allowlist_section(self) -> None:
        self.assertEqual(
            ALLOWLIST_FIX,
            "Restore config/egress.yaml from the installed release tag; "
            "a change to it is a pull request; consult docs/runbooks/release-files.md §5.",
        )
        self.assertNotIn("Edit", ALLOWLIST_FIX)
        runbook = Path("docs/runbooks/release-files.md").read_text(encoding="utf-8")
        self.assertIn("\n## 5. `config/egress.yaml`\n", runbook)

    def test_read_failures_are_each_reported_once_with_the_fix(self) -> None:
        cases: tuple[tuple[str | None, BaseException | None, str], ...] = (
            (None, None, "missing"),
            (None, PermissionError(FAKE_PATH), "permissions"),
            (None, IsADirectoryError(FAKE_PATH), "unreadable"),
            (None, OSError("read failure"), "unreadable"),
            (None, UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"), "UTF-8"),
            ("", None, "empty"),
            ("[]", None, "mapping"),
            ("version: [", None, "YAML parse error"),
            ("version: 1\nversion: 1\n", None, "duplicate mapping key"),
        )
        for text, error, reason in cases:
            with self.subTest(text=text, error=error):
                host = DictHost(
                    files={} if text is None else {FAKE_PATH: text},
                    errors={} if error is None else {FAKE_PATH: error},
                )
                result = load_egress_allowlist(FAKE_PATH, host=host)
                self.assertFalse(result.ok)
                self.assertIsNone(result.allowlist)
                finding, = result.errors
                self.assertIsNone(finding.key_path)
                self.assertIn(reason, finding.problem)
                self.assertEqual(finding.fix, ALLOWLIST_FIX)
                self.assertTrue(render_errors(result.errors).endswith(f"Fix: {finding.fix}"))
