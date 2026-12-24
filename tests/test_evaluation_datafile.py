"""The bounded data reader over real files and standard input."""

import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from gideon.evaluation import datafile


class DataFile(unittest.TestCase):
    def test_exact_bound_and_one_past_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fictional-private-file"
            data = b"x" * datafile.MAX_BYTES
            path.write_bytes(data)
            self.assertEqual(datafile.read(path), data)
            self.assertEqual(datafile.read("-", stdin=io.BytesIO(data)), data)
            too_much = data + b"x"
            path.write_bytes(too_much)
            stream = io.BytesIO(too_much + b"unread tail")
            for result in (datafile.read(path), datafile.read(Path("-"), stdin=stream)):
                self.assertEqual(result, f"file exceeds the {datafile.MAX_BYTES}-byte bound")
                self.assertNotIn(str(path), str(result))
            self.assertEqual(stream.tell(), datafile.MAX_BYTES + 1)

    def test_missing_file_and_custom_finding(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fictional-private-file"
            self.assertEqual(datafile.read(path), "file cannot be read")
            self.assertEqual(datafile.read(path, missing="is missing."), "is missing.")

    def test_fifo_and_device_refuse_without_waiting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fictional-fifo"
            os.mkfifo(path)
            for source in (path, Path(os.devnull)):
                with self.subTest(source=source):
                    child = subprocess.run(
                        [sys.executable, "-c",
                         "from gideon.evaluation.datafile import read; import sys; print(read(sys.argv[1]))",
                         str(source)], capture_output=True, text=True, timeout=3, check=False,
                    )
                    self.assertEqual((child.returncode, child.stdout, child.stderr), (0, "file cannot be read\n", ""))
