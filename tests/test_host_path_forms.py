"""Host command entries render their refusals in the invoked form."""

import unittest
from pathlib import Path
from unittest.mock import patch

from forms_harness import COMMAND_PREFIXES, PLAIN_COMMAND_PREFIXES, run_entry

from gideon.host.render.services import all_service_names
from gideon.host.sysio import RealHost


class HostPathForms(unittest.TestCase):
    def test_root_fixes_follow_the_entry_form(self) -> None:
        cases = (
            ("host provision", "gideon host provision: root is required.", False),
            ("preflight", "gideon preflight: root is required.", False),
            ("users reconcile", "gideon users reconcile: root is required.", False),
            ("tls reload", "gideon tls reload: root is required.", False),
            ("alerts test", "preconditions: refuse — root privileges are required.", True),
            ("worker verify", "preconditions: refuse — root privileges are required", False),
            ("logs", "gideon logs: root is required.", False),
        )
        for installed, prefix in PLAIN_COMMAND_PREFIXES.items():
            for path, problem, on_stdout in cases:
                with (
                    self.subTest(installed=installed, path=path),
                    patch.object(RealHost, "stream", side_effect=AssertionError("unexpected box stream")) as stream,
                ):
                    argv = ["logs", all_service_names()[0]] if path == "logs" else path.split()
                    code, out, err = run_entry(self, argv, installed=installed)
                    stream.assert_not_called()
                    refusal = f"{problem} Fix: Run {prefix} {path} as root, for example with sudo.\n"
                    expected = (1, refusal, "") if on_stdout else (1, "", refusal)
                    self.assertEqual((code, out, err), expected)

    def test_registry_mirror_skopeo_refusal_follows_the_entry_form(self) -> None:
        site_path = Path("/etc/gideon/site.yaml")
        images_path = Path(__file__).resolve().parents[1] / "images.lock"
        allowed_reads: dict[Path, str | OSError] = {
            site_path: FileNotFoundError(str(site_path)),
            images_path: images_path.read_text(encoding="utf-8"),
        }
        for installed, prefix in COMMAND_PREFIXES.items():
            with self.subTest(installed=installed):
                code, out, err = run_entry(
                    self,
                    ["registry", "mirror", "--to", "127.0.0.1:5000"],
                    installed=installed,
                    allowed_reads=allowed_reads,
                    command_outcome=(["skopeo", "--version"], OSError("skopeo unavailable")),
                    geteuid_calls=0,
                )
                self.assertEqual((code, out), (1, ""))
                self.assertEqual(
                    err,
                    "gideon registry mirror: skopeo is unavailable: skopeo unavailable "
                    f"Fix: Run {prefix} host provision --only host-tools, then re-run registry mirror.\n",
                )


if __name__ == "__main__":
    unittest.main()
