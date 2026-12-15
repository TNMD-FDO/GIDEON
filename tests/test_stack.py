"""Compose command shapes, rendered service image references, and log fixes."""

import shlex
import unittest
from pathlib import Path
from unittest.mock import patch

from forms_harness import assert_logs_fix
from test_images_lock import FakeHost

from gideon.host import report
from gideon.host.render.api import (
    API_MOUNT_TARGET,
    API_SERVICE_NAME,
    API_WORKING_DIRECTORY,
)
from gideon.host.render.ci import CI_ROOT, CI_STACK, PRODUCTION_STACK
from gideon.host.render.engine import ENGINE_SERVICE_NAME
from gideon.host.render.services.postgres import PostgresService
from gideon.host.render.stackroots import DRILL_ROOT, DRILL_STACK
from gideon.host.report import Problem
from gideon.host.stack import (
    compose_project_argv,
    container_remove_argv,
    image_present_argv,
    image_run_argv,
    logs_fix,
    production_logs_fix,
    service_image,
    stack_for_root,
)


class ImageCommands(unittest.TestCase):
    def test_compose_project_without_rendered_file(self) -> None:
        self.assertEqual(
            compose_project_argv("gideon-drill", "down", "--volumes", "--remove-orphans"),
            ["docker", "compose", "-p", "gideon-drill", "down", "--volumes", "--remove-orphans"],
        )

    def test_run_mounts_checkout_package_read_only_without_network_or_daemon_logs(self) -> None:
        reference = "registry.example/gideon@sha256:" + "a" * 64
        checkout = Path("/fictitious-checkout")
        self.assertEqual(
            image_run_argv(
                reference, checkout, "python", "-m", "gideon.casecite", name="gideon-casecite-1"
            ),
            [
                "docker", "run", "--rm", "-i", "--name", "gideon-casecite-1", "--network", "none",
                "--log-driver", "none", "-v",
                f"{checkout / 'gideon'}:{API_MOUNT_TARGET}:ro",
                "-w", API_WORKING_DIRECTORY, reference,
                "python", "-m", "gideon.casecite",
            ],
        )

    def test_present_probe_uses_the_same_reference(self) -> None:
        reference = "registry.example/gideon@sha256:" + "b" * 64
        self.assertEqual(image_present_argv(reference), ["docker", "image", "inspect", reference])

    def test_remove_forces_the_named_container(self) -> None:
        self.assertEqual(
            container_remove_argv("gideon-casecite-1"),
            ["docker", "rm", "-f", "gideon-casecite-1"],
        )


class ServiceImage(unittest.TestCase):
    def test_present_image(self) -> None:
        image = "registry.example/postgres@sha256:" + "c" * 64
        host = FakeHost(files={
            "/rendered/compose.yaml": f"services:\n  postgres:\n    image: {image}\n",
        })
        self.assertEqual(service_image(host, "/rendered", "postgres"), image)

    def test_missing_service(self) -> None:
        host = FakeHost(files={"/rendered/compose.yaml": "services: {}\n"})
        result = service_image(host, "/rendered", "postgres")
        self.assertIsInstance(result, Problem)
        assert isinstance(result, Problem)
        self.assertEqual(result.problem, "rendered Compose file names no postgres service.")
        self.assertEqual(result.fix, f"Run {report.command('apply')}, then retry.")

    def test_missing_image(self) -> None:
        for definition in ("{}", "{image: 42}"):
            with self.subTest(definition=definition):
                host = FakeHost(files={
                    "/rendered/compose.yaml": f"services:\n  postgres: {definition}\n",
                })
                result = service_image(host, "/rendered", "postgres")
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                self.assertEqual(result.problem, "rendered Compose file names no image for postgres.")
                self.assertEqual(result.fix, f"Run {report.command('apply')}, then retry.")

    def test_unreadable_file(self) -> None:
        host = FakeHost(denied=frozenset(("/rendered/compose.yaml",)))
        result = service_image(host, "/rendered", "postgres")
        self.assertIsInstance(result, Problem)
        assert isinstance(result, Problem)
        self.assertIn("rendered Compose file is unavailable:", result.problem)
        self.assertEqual(result.fix, f"Run {report.command('apply')}, then retry.")


class LogsFix(unittest.TestCase):
    def test_renders_ordered_names_in_both_forms_for_each_stack(self) -> None:
        names = (PostgresService.name, API_SERVICE_NAME)
        for root, expected_stack in (
            (f"{CI_ROOT}/.", CI_STACK),
            (Path(DRILL_ROOT), DRILL_STACK),
            (Path("/fictitious-rendered"), PRODUCTION_STACK),
        ):
            self.assertEqual(stack_for_root(root), expected_stack)
            for installed in (False, True):
                with (
                    self.subTest(root=root, installed=installed),
                    patch.object(report, "_installed_form", installed),
                ):
                    assert_logs_fix(self, logs_fix(root, *names), names, expected_stack)

    def test_production_fix_in_both_forms(self) -> None:
        names = (ENGINE_SERVICE_NAME, API_SERVICE_NAME)
        for installed in (False, True):
            with self.subTest(installed=installed), patch.object(report, "_installed_form", installed):
                assert_logs_fix(self, production_logs_fix(*names), names, PRODUCTION_STACK)

    def test_backslash_in_a_full_unit_name_round_trips_in_both_forms(self) -> None:
        unit = r"gideon-fictitious\x2djob.timer"
        names = (PostgresService.name, unit)
        for installed in (False, True):
            with self.subTest(installed=installed), patch.object(report, "_installed_form", installed):
                fix = production_logs_fix(*names)
                assert_logs_fix(self, fix, names, PRODUCTION_STACK)
                self.assertEqual(shlex.split(fix)[-3:], ["logs", *names])

    def test_fix_requires_a_name(self) -> None:
        with self.assertRaisesRegex(ValueError, "At least one log source name"):
            logs_fix(CI_ROOT)
        with self.assertRaisesRegex(ValueError, "At least one log source name"):
            production_logs_fix()

    def test_root_selection_and_rendering_do_not_read_the_filesystem(self) -> None:
        forbidden = AssertionError("unexpected filesystem access")
        with (
            patch("os.stat", side_effect=forbidden),
            patch("os.lstat", side_effect=forbidden),
            patch("builtins.open", side_effect=forbidden),
            patch("io.open", side_effect=forbidden),
        ):
            selected_stack = stack_for_root(CI_ROOT)
            fix = logs_fix(CI_ROOT, API_SERVICE_NAME)
        self.assertEqual(selected_stack, CI_STACK)
        assert_logs_fix(self, fix, (API_SERVICE_NAME,), CI_STACK)
