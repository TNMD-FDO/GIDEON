"""The install path's entry commands read the invocation form before refusing."""

import unittest
from pathlib import Path

from forms_harness import PLAIN_COMMAND_PREFIXES, run_entry

from gideon.host import uninstall


class InstallPathForms(unittest.TestCase):
    def test_entry_fixes_follow_the_run_form(self) -> None:
        checkout = Path(uninstall.__file__).resolve().parents[2]
        cases = (
            ("apply", "apply"),
            ("render", "render"),
            ("secrets rotate engine_api_key", "secrets rotate"),
            ("models pull", "models pull"),
            ("install", "install"),
            ("upgrade v1.2.3", "upgrade"),
            ("uninstall", "uninstall"),
        )
        for installed, prefix in PLAIN_COMMAND_PREFIXES.items():
            for path, command in cases:
                with self.subTest(installed=installed, path=path):
                    code, out, err = run_entry(self, path.split(), installed=installed)
                    self.assertEqual((code, out), (1, ""))
                    problem = "root is required" if path == "render" else "root is required."
                    if path == "uninstall":
                        fix = f"Run sudo python3 -m gideon uninstall from {checkout}."
                    else:
                        fix = f"Run {prefix} {path} as root, for example with sudo."
                    self.assertEqual(err, f"gideon {command}: {problem} Fix: {fix}\n")


if __name__ == "__main__":
    unittest.main()
