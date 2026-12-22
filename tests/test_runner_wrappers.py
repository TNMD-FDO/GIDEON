"""Check the provision-owned smoke wrapper under the isolated interpreter."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from gideon.host import siblingtree
from gideon.host.steps.services import (
    SMOKE_CHECKOUT,
    SMOKE_WRAPPER_PATH,
    smoke_wrapper_text,
)


class SmokeWrapperTests(unittest.TestCase):
    def test_release_text_embeds_the_sibling_program_and_binds_the_checkout(self) -> None:
        program = Path(siblingtree.__file__).read_text(encoding="utf-8").rstrip()
        self.assertEqual(str(SMOKE_CHECKOUT), "/opt/gh-runner/_work/GIDEON-dev/GIDEON-dev")
        self.assertEqual(smoke_wrapper_text(), (
            "#!/usr/bin/python3 -I\n"
            "# Owned by gideon host provision, which rewrites it at every run: an edit does not survive.\n"
            f"{program}\n"
            f'raise SystemExit(main("smoke", sys.argv[1:], push_checkout=Path({str(SMOKE_CHECKOUT)!r})))\n'
        ))

    @unittest.skipIf(os.geteuid() == 0, "the wrapper must run as a non-root caller")
    def test_arguments_and_non_root_caller_refuse_by_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wrapper = root / SMOKE_WRAPPER_PATH.name
            wrapper.write_text(smoke_wrapper_text(root / "runner's checkout"), encoding="utf-8")
            for words, problem in ((["example"], "arguments are outside the permitted grammar."),
                                   ([], "caller is not root.")):
                with self.subTest(words=words):
                    result = subprocess.run(
                        ["/usr/bin/python3", "-I", str(wrapper), *words], cwd=root,
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertEqual(result.stderr, (
                        f"{SMOKE_WRAPPER_PATH.name}: {problem} Fix: Run sudo {SMOKE_WRAPPER_PATH} without arguments.\n"
                    ))


if __name__ == "__main__":
    unittest.main()
