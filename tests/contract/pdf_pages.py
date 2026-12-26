"""Check PDF page anchors in the pinned parse image on the self-hosted runner.

After the built-image contract, run with the system Python from the checkout:
``python3 -m unittest tests/contract/pdf_pages.py``. For the runner's daemon use
``sudo -H -u gh-runner env DOCKER_CONTEXT=gideon-runner python3 -B -m unittest tests/contract/pdf_pages.py``.
The module has no test_ prefix so hosted pytest needs neither Docker nor the parser.
"""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from gideon.host.images import BuiltImagePin, load_image_lock, parse_registry, reference

FIXTURES = ROOT / "tests" / "fixtures" / "parse" / "pdf"
PROGRAM = Path(__file__).with_name("pdf_pages_program.py")


def program_input() -> bytes:
    """Send the program and fixture bytes together on the interpreter's stdin."""

    files = {path.name: path.read_bytes() for path in sorted(FIXTURES.iterdir())}
    return PROGRAM.read_bytes() + b"\nmain(" + repr(files).encode("ascii") + b")\n"


class PdfPages(unittest.TestCase):
    def test_reader_and_render_agree_on_each_page(self) -> None:
        result = load_image_lock(ROOT / "images.lock")
        self.assertTrue(result.ok, result.errors)
        assert result.lock is not None
        pin, = (pin for pin in result.lock.images if pin.name == "gideon-parse")
        self.assertIsInstance(pin, BuiltImagePin)
        target = parse_registry(os.environ.get("GIDEON_CONTRACT_REGISTRY", "127.0.0.1:5000"))
        self.assertIsNotNone(target)
        assert target is not None
        run = subprocess.run(
            [
                "docker", "run", "--rm", "-i", "--network", "none", "--read-only",
                "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,mode=1777",
                "--mount", f"type=bind,src={ROOT / 'gideon'},dst=/checkout/gideon,readonly",
                "--workdir", "/checkout", "--entrypoint", "python", reference(target, pin), "-B", "-",
            ],
            input=program_input(), capture_output=True, check=False,
        )
        self.assertEqual(run.returncode, 0, run.stderr.decode(errors="replace"))
        rows = [json.loads(line) for line in run.stdout.splitlines()]
        manifest = json.loads((FIXTURES / "manifest.json").read_bytes())
        self.assertTrue(manifest)
        manifest["past-ceiling.pdf"] = {"end": "pages"}
        self.assertCountEqual([row["file"] for row in rows], manifest.keys())
        for row in rows:
            with self.subTest(file=row["file"]):
                self.assertEqual(row["end"], manifest[row["file"]]["end"])
                self.assertEqual(row["failures"], [], row)


if __name__ == "__main__":
    unittest.main()
