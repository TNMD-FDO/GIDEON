"""Build-time verification of the parse image's OCR files."""

import hashlib
import os
import runpy
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
from urllib.parse import urlsplit

IMAGE = Path(__file__).resolve().parents[1] / "images" / "gideon-parse"
# run_path writes no bytecode, so the build directory keeps only the lock's inputs.
fetch = SimpleNamespace(**runpy.run_path(str(IMAGE / "fetch-models.py")))

SOURCE = "https://origin.example"
HOSTS = "host origin.example\nhost storage.example\n"
DATA = b"imaginary model"


def pin(name: str, data: bytes = DATA) -> str:
    return f"file {hashlib.sha256(data).hexdigest()} {len(data)} {name} {SOURCE}/{name}\n"


class Response(BytesIO):
    def __init__(self, data: bytes = b"", location: str = "") -> None:
        super().__init__(data)
        self.status = 302 if location else 200
        self.headers = {"Location": location} if location else {}


class ModelFetch(TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.pins = root / "pins"
        self.destination = root / "models"
        self.opener = Mock()

    def run_fetch(self, pins: str, *responses: Response) -> tuple[int, str]:
        self.pins.write_text(pins, encoding="utf-8")
        self.opener.open.side_effect = responses
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            status = fetch.main([str(self.pins), str(self.destination)], opener=self.opener)
        return status, output.getvalue()

    def test_committed_pins(self) -> None:
        hosts, models = fetch.read_pins(IMAGE / "model-files.txt")
        self.assertEqual(len(hosts), 2)
        self.assertEqual(len(models), 3)
        for model in models:
            with self.subTest(name=model.name):
                url = urlsplit(model.url)
                self.assertEqual(url.scheme, "https")
                self.assertIn(url.hostname, hosts)
                self.assertEqual(url.path.split("/")[-1], model.name)

    def test_verified_files_are_readable_under_restrictive_umask(self) -> None:
        files = {"one.onnx": DATA, "two.onnx": b"second", "three.onnx": b"third"}
        pins = HOSTS + "".join(pin(name, data) for name, data in files.items())
        target = "https://storage.example/blob?token=private"
        previous = os.umask(0o077)
        try:
            status, output = self.run_fetch(
                pins, Response(location=target), *(Response(data) for data in files.values())
            )
        finally:
            os.umask(previous)
        self.assertEqual(status, 0, output)
        self.assertEqual(self.opener.open.call_args_list[1].args[0], target)
        self.assertNotIn("private", output)
        self.assertEqual(len(output.splitlines()), len(files))
        self.assertIn("origin.example -> storage.example", output)
        self.assertEqual(self.destination.stat().st_mode & 0o7777, 0o755)
        self.assertCountEqual((p.name for p in self.destination.iterdir()), files)
        for name, data in files.items():
            with self.subTest(name=name):
                path = self.destination / name
                self.assertEqual(path.read_bytes(), data)
                self.assertEqual(path.stat().st_mode & 0o7777, 0o644)

    def test_invalid_pins_refuse_before_first_request(self) -> None:
        line = pin("sample.onnx")
        for invalid in (
            "file incomplete",
            line.replace("https:", "http:"),
            line.replace("origin.example", "outside.example"),
            line.replace("sample.onnx", "other.onnx", 1),
            line.replace(hashlib.sha256(DATA).hexdigest(), "bad"),
            line.replace(f" {len(DATA)} ", " -1 "),
            pin("../escape"),
            pin("/absolute"),
            pin("sub/file"),
            pin(".."),
            pin("first.onnx"),
        ):
            with self.subTest(invalid=invalid):
                status, _ = self.run_fetch(HOSTS + pin("first.onnx") + invalid)
                self.assertNotEqual(status, 0)
        for incomplete in (HOSTS, line):
            with self.subTest(incomplete=incomplete):
                status, _ = self.run_fetch(incomplete)
                self.assertNotEqual(status, 0)
        self.opener.open.assert_not_called()
        self.assertFalse(self.destination.exists())

    def test_redirect_checked_before_next_request(self) -> None:
        for location in ("https://outside.example/file", "http://storage.example/file"):
            with self.subTest(location=location):
                self.opener.open.reset_mock()
                status, output = self.run_fetch(HOSTS + pin("a"), Response(location=location))
                self.assertNotEqual(status, 0)
                if "outside.example" in location:
                    self.assertIn("outside.example", output)
                self.opener.open.assert_called_once()
                self.assertEqual(list(self.destination.iterdir()), [])

    def test_mismatch_reports_both_values_and_removes_temporary_file(self) -> None:
        for data in (DATA.upper(), DATA[:-1], DATA + b"excess"):
            with self.subTest(data=data):
                response = Response(data)
                status, output = self.run_fetch(HOSTS + pin("sample.onnx"), response)
                self.assertNotEqual(status, 0)
                self.assertIn("sample.onnx", output)
                if len(data) == len(DATA):
                    self.assertIn(hashlib.sha256(DATA).hexdigest(), output)
                    self.assertIn(hashlib.sha256(data).hexdigest(), output)
                else:
                    self.assertIn(str(len(DATA)), output)
                    self.assertIn(str(min(len(data), len(DATA) + 1)), output)
                self.assertEqual(list(self.destination.iterdir()), [])

    def test_proxy_error_keeps_credentials_out_of_output(self) -> None:
        self.opener.open.side_effect = OSError("https://user:private@proxy.example")
        output = StringIO()
        self.pins.write_text(HOSTS + pin("sample.onnx"))
        with redirect_stdout(output), redirect_stderr(output):
            status = fetch.main([str(self.pins), str(self.destination)], opener=self.opener)
        self.assertNotEqual(status, 0)
        self.assertNotIn("private", output.getvalue())
