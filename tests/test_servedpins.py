"""The rendered model pins and their comparison with the installed release."""

import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml  # type: ignore[import-untyped]
from test_backuplock import LockFake
from test_windowrecord import RENDERED, FakeHost

from gideon.host import models, report, servedpins
from gideon.host.render.engine import GENERATOR, MODEL_SERVERS, RERANK
from gideon.host.steps.command import INSTALL_HOME

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/render"
COMPOSE_PATH = f"{RENDERED}/compose.yaml"
MANIFEST_PATH = f"{RENDERED}/manifest.yaml"
LOCK_NAME = "models.lock"
MODELS_LOCK_TEXT = (ROOT / LOCK_NAME).read_text(encoding="utf-8")
EXAMPLE_RENDERED_FILES = {
    COMPOSE_PATH: (FIXTURES / "example/compose.yaml").read_text(encoding="utf-8"),
    MANIFEST_PATH: (FIXTURES / "example/manifest.yaml").read_text(encoding="utf-8"),
}
EXAMPLE_PROFILE = yaml.safe_load(EXAMPLE_RENDERED_FILES[MANIFEST_PATH])["inputs"]["hardware_profile"]
LOCK_PRIVATE_VALUE = "fictitious-lock-value-do-not-print"
INVALID_LOCK_TEXT = f"version: [{LOCK_PRIVATE_VALUE}\n"
_INSTALL_HOME = Path("/fictitious-release")
_LOCK_PATH = str(_INSTALL_HOME / LOCK_NAME)
_COMPOSE_PRIVATE_VALUE = "fictitious-compose-value-do-not-print"
_MANIFEST_PRIVATE_VALUE = "fictitious-manifest-value-do-not-print"


def altered_revision(revision: str) -> str:
    """Change one digit of the loaded revision, keeping its hex form."""

    return ("1" if revision[0] == "0" else "0") + revision[1:]


def example_compose() -> dict[str, Any]:
    """Return a fresh document so a test can change one rendered service."""

    return yaml.safe_load(EXAMPLE_RENDERED_FILES[COMPOSE_PATH])


def lock_with_altered_generator(text: str, profile: str) -> str:
    """Change the generator revision in one profile of the supplied lock."""

    document = yaml.safe_load(text)
    generator = document["profiles"][profile]["models"][GENERATOR.role]
    generator["revision"] = altered_revision(generator["revision"])
    return yaml.safe_dump(document, sort_keys=False)


class PinHost(LockFake, FakeHost):
    def __init__(self) -> None:
        LockFake.__init__(self)
        FakeHost.__init__(self)
        self.files.update(EXAMPLE_RENDERED_FILES)
        self.files[_LOCK_PATH] = MODELS_LOCK_TEXT


class ServedPins(unittest.TestCase):
    def setUp(self) -> None:
        self.host = PinHost()

    def differing(self) -> tuple[servedpins.ServedPin, ...] | report.Problem:
        return servedpins.differing_pins(self.host, RENDERED, install_home=_INSTALL_HOME)

    def test_install_home_agrees_with_the_installed_command(self) -> None:
        self.assertEqual(servedpins.INSTALL_HOME, INSTALL_HOME)

    def test_example_pins_match_the_installed_profile_in_registry_order(self) -> None:
        loaded = models.load_models_lock(ROOT / LOCK_NAME)
        assert loaded.lock is not None
        profile = loaded.lock.profile(EXAMPLE_PROFILE)
        assert profile is not None
        expected = []
        for member in MODEL_SERVERS:
            model = profile.model(member.role)
            assert model is not None
            expected.append(servedpins.ServedPin(member.role, member.service_name, model.repo, model.revision))
        self.assertEqual(servedpins.served_pins(self.host, RENDERED), tuple(expected))
        self.assertEqual(self.differing(), ())
        for pin in expected:
            self.assertIn(pin.role, repr(pin))
            self.assertIn(pin.service_name, repr(pin))
            self.assertNotIn(pin.repo, repr(pin))
            self.assertNotIn(pin.revision, repr(pin))

    def test_a_repo_or_final_revision_change_is_a_difference_for_each_role(self) -> None:
        for member in MODEL_SERVERS:
            for field in ("repo", "revision"):
                with self.subTest(role=member.role, field=field):
                    compose = example_compose()
                    command = compose["services"][member.service_name]["command"]
                    repo, revision = command[0], command[command.index("--revision") + 1]
                    if field == "repo":
                        repo = f"example/{member.role}-under-test"
                        command[0] = repo
                    else:
                        revision = altered_revision(revision)
                        command.extend(("--revision", revision))
                    self.host.files[COMPOSE_PATH] = yaml.safe_dump(compose)
                    self.assertEqual(self.differing(), (
                        servedpins.ServedPin(member.role, member.service_name, repo, revision),
                    ))

    def test_a_served_role_missing_from_the_installed_profile_differs(self) -> None:
        document = yaml.safe_load(MODELS_LOCK_TEXT)
        profile = document["profiles"][EXAMPLE_PROFILE]
        del profile["models"][RERANK.role]
        del profile["memory"][RERANK.service_name]
        self.host.files[_LOCK_PATH] = yaml.safe_dump(document)
        command = example_compose()["services"][RERANK.service_name]["command"]
        self.assertEqual(self.differing(), (servedpins.ServedPin(
            RERANK.role, RERANK.service_name, command[0], command[command.index("--revision") + 1],
        ),))

    def test_an_installed_role_that_is_not_served_does_not_differ(self) -> None:
        compose = example_compose()
        del compose["services"][RERANK.service_name]
        self.host.files[COMPOSE_PATH] = yaml.safe_dump(compose)
        self.assertEqual(self.differing(), ())

    def test_all_served_roles_differ_when_the_installed_profile_is_missing(self) -> None:
        self.host.files[MANIFEST_PATH] = "inputs:\n  hardware_profile: fictitious-profile\n"
        pins = servedpins.served_pins(self.host, RENDERED)
        assert isinstance(pins, tuple)
        self.assertEqual([pin.role for pin in pins], [member.role for member in MODEL_SERVERS])
        self.assertEqual(self.differing(), pins)

    def test_no_gpu_reads_only_the_compose_file(self) -> None:
        self.host.files = {COMPOSE_PATH: (FIXTURES / "no-gpu/compose.yaml").read_text(encoding="utf-8")}
        with patch.object(self.host, "read_text", wraps=self.host.read_text) as read:
            self.assertEqual(self.differing(), ())
        read.assert_called_once_with(Path(COMPOSE_PATH))

    def test_bad_rendered_files_name_the_problem_and_apply_fix(self) -> None:
        recoveries = (
            (COMPOSE_PATH, "rendered Compose file", "has no services map", _COMPOSE_PRIVATE_VALUE),
            (MANIFEST_PATH, "rendered manifest", "has no hardware profile name", _MANIFEST_PRIVATE_VALUE),
        )
        for path, description, shape_problem, private in recoveries:
            for content, detail in (
                (FileNotFoundError(private), "is unavailable"),
                (PermissionError(private), "is unavailable"),
                (f"broken: [{private}\n", "is invalid"),
                (f"- {private}\n", shape_problem),
                (f"other: {private}\n", shape_problem),
                ("services: []\ninputs: []\n", shape_problem),
            ):
                with self.subTest(path=path, detail=detail, content=content):
                    self.host = PinHost()
                    self.host.files[path] = content
                    self.assert_rendered_problem(f"{description} {detail}", path)
        for profile in ("false", "''", "null"):
            with self.subTest(profile=profile):
                self.host = PinHost()
                self.host.files[MANIFEST_PATH] = f"inputs:\n  hardware_profile: {profile}\n"
                self.assert_rendered_problem("rendered manifest has no hardware profile name", MANIFEST_PATH)

    def test_bad_server_commands_name_the_service_and_apply_fix(self) -> None:
        service = GENERATOR.service_name
        for command, detail in (
            (_COMPOSE_PRIVATE_VALUE, "is invalid"),
            (None, "is invalid"),
            ([], "is invalid"),
            ([_COMPOSE_PRIVATE_VALUE, "--revision", 42], "is invalid"),
            ([_COMPOSE_PRIVATE_VALUE], "has no revision value"),
            ([_COMPOSE_PRIVATE_VALUE, "--revision"], "has no revision value"),
            ([_COMPOSE_PRIVATE_VALUE, "--revision", ""], "has no revision value"),
            ([_COMPOSE_PRIVATE_VALUE, "--revision", "--fictitious-flag"], "has no revision value"),
        ):
            with self.subTest(command=command):
                self.host.files[COMPOSE_PATH] = yaml.safe_dump({"services": {service: {"command": command}}})
                self.assert_rendered_problem(f"rendered {service} command {detail}", COMPOSE_PATH)

    def test_unreadable_or_invalid_lock_has_one_checkout_fix_with_no_lock_text(self) -> None:
        invalid_locks = (INVALID_LOCK_TEXT, f"version: {LOCK_PRIVATE_VALUE}\n")
        for text in invalid_locks:
            self.assertTrue(any(LOCK_PRIVATE_VALUE in error.problem for error in models.load_models_lock_text(text).errors))
        for content in (FileNotFoundError(LOCK_PRIVATE_VALUE), PermissionError(LOCK_PRIVATE_VALUE), *invalid_locks):
            with self.subTest(content=content):
                self.host.files[_LOCK_PATH] = content
                result = self.differing()
                assert isinstance(result, report.Problem)
                self.assertEqual(result.problem, f"the installed models lock could not be loaded from {_LOCK_PATH}")
                self.assertEqual(result.fix, f"Restore {LOCK_NAME} from the installed release checkout in {_INSTALL_HOME}, then retry.")
                self.assertNotIn(LOCK_PRIVATE_VALUE, repr(result))

    def assert_rendered_problem(self, detail: str, path: str) -> None:
        result = self.differing()
        assert isinstance(result, report.Problem)
        self.assertEqual(result.problem, detail)
        self.assertEqual(result.fix, f"Run {report.command('apply')} to regenerate {path}, then retry.")
