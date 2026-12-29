"""Image transport over byte streams, with a fresh session directory for each read."""

import base64
import hashlib
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from gideon.evaluation.turns import imageframes

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(200))
NAME = "@".join(("fictitious_row-1.test#2", "3.png"))  # a session suffix


class ImageFrames(TestCase):
    def setUp(self) -> None:
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.destination = self.root / "received"
        self.image = self.root / NAME
        self.image.write_bytes(PNG)

    def encode(self, *paths: Path, status: int = 0) -> bytes:
        stream = BytesIO()
        imageframes.write_images(paths, status, stream)
        return stream.getvalue()

    def refuse(self, data: bytes, *reasons: str) -> None:
        with self.assertRaises(imageframes.FrameError) as caught:
            imageframes.read_images(BytesIO(data), BytesIO(), self.destination)
        for reason in reasons:
            self.assertIn(reason, str(caught.exception))
        self.assertFalse(self.destination.exists())

    def test_round_trip_rows_between_frames_and_failed_producer(self) -> None:
        second = self.root / "example-board.png"
        second.write_bytes(PNG + b"another")
        first_frame = self.encode(self.image).splitlines(keepends=True)[:-1]
        frames = self.encode(self.image, second, status=19)
        rows = b"row: ok\r\n" + b"x" * 4096 + b"\xff\n"
        middle = b"requests: 12\n"
        wire = rows + b"".join(first_frame) + middle + frames[len(b"".join(first_frame)):]
        output = BytesIO()
        code = imageframes.read_images(BytesIO(wire), output, self.destination)
        self.assertEqual(code, 19)
        self.assertEqual(output.getvalue(), rows + middle)
        self.assertEqual({p.name for p in self.destination.iterdir()}, {NAME, second.name})
        for path in (self.image, second):
            self.assertEqual((self.destination / path.name).read_bytes(), path.read_bytes())
        self.assertTrue(all(len(line.strip()) == 76 for line in first_frame[1:-2]))
        self.assertEqual(base64.b64decode(b"".join(first_frame[1:-1])), PNG)
        self.assertIn(hashlib.sha256(PNG).hexdigest().encode(), first_frame[0])
        self.assertIn(str(len(PNG)).encode(), first_frame[0])

    def test_empty_run_and_status_extremes(self) -> None:
        for status in (0, 1, 2, 255):
            with self.subTest(status=status):
                directory = self.root / str(status)
                wire = b"preconditions: refuse\n" + self.encode(status=status)
                output = BytesIO()
                self.assertEqual(imageframes.read_images(BytesIO(wire), output, directory), status)
                self.assertEqual(output.getvalue(), b"preconditions: refuse\n")
                self.assertEqual(list(directory.iterdir()), [])

    def test_invalid_names_on_both_sides(self) -> None:
        wire = self.encode(self.image)
        for name in ("", ".png", "example.jpg", "extra space.png", "x\n.png", "x\\y.png",
                     "é.png", "a@1#2.png", "a#.png", "a#3@.png", "a#.1.png", "x" * 255 + ".png"):
            with self.subTest(name=name):
                self.refuse(wire.replace(NAME.encode(), name.encode()), "name" if name and not any(
                    c.isspace() for c in name) else "header")
                with self.assertRaises(imageframes.FrameError):
                    self.encode(self.root / name)
        for dangerous in (b"../escape.png", b"/escape.png", b"./nested.png", b"a/b.png", b"x\x00.png"):
            with self.subTest(path=dangerous):
                self.refuse(wire.replace(NAME.encode(), dangerous), "name")
        self.assertFalse((self.root / "escape.png").exists())

    def test_writer_checks_before_first_frame(self) -> None:
        bad = self.root / "second.png"
        bad.write_bytes(b"not a png")
        link = self.root / "link.png"
        link.symlink_to(self.image)
        directory = self.root / "directory.png"
        directory.mkdir()
        for path in (bad, link, directory, self.image, self.root / "missing.png"):
            with self.subTest(path=path):
                output = BytesIO()
                with self.assertRaises((OSError, imageframes.FrameError)):
                    imageframes.write_images([self.image, path], 0, output)
                self.assertEqual(output.getvalue(), b"")
        for invalid in (-1, 256):
            with self.assertRaisesRegex(imageframes.FrameError, "exit code"):
                self.encode(status=invalid)

    def test_refuses_existing_file_directory_and_dangling_link(self) -> None:
        wire = self.encode(self.image)
        for target in (self.root, self.image, self.destination):
            if target == self.destination:
                target.symlink_to(self.root / "missing")
            with self.subTest(target=target), self.assertRaisesRegex(imageframes.FrameError, "already exists"):
                imageframes.read_images(BytesIO(wire), BytesIO(), target)
        self.assertEqual(self.image.read_bytes(), PNG)
        self.assertTrue(self.destination.is_symlink())

    def test_count_and_both_bounds_on_declared_and_received_bytes(self) -> None:
        second = self.root / "extra.png"
        second.write_bytes(PNG)
        pair = self.encode(self.image, second)
        size = len(PNG)
        smaller = pair.replace(f" {size} ".encode(), f" {size - 1} ".encode())
        with patch.object(imageframes, "MAX_IMAGE_BYTES", size - 1):
            with self.assertRaisesRegex(imageframes.FrameError, "per-image"):
                self.encode(self.image)
            self.refuse(pair, "per-image")
            self.refuse(smaller, "per-image")
        with patch.object(imageframes, "MAX_RUN_BYTES", 2 * size - 1):
            with self.assertRaisesRegex(imageframes.FrameError, "run limit"):
                self.encode(self.image, second)
            self.refuse(pair, "run limit")
            self.refuse(smaller, "run limit")
        with patch.object(imageframes, "MAX_IMAGE_BYTES", size), patch.object(imageframes, "MAX_RUN_BYTES", size * 2):
            self.assertEqual(imageframes.read_images(BytesIO(self.encode(self.image, second)), BytesIO(),
                                                     self.destination), 0)

    def test_reports_all_findings_before_creating_any_file(self) -> None:
        second = self.root / "second.png"
        second.write_bytes(PNG)
        rows = self.encode(self.image, second).splitlines(keepends=True)
        # Damage only the second image, including its declaration and end.
        start = next(i for i, row in enumerate(rows) if second.name.encode() in row)
        rows[start] = rows[start].replace(f" {len(PNG)} ".encode(), b" 1 ")
        rows[start + 1] = base64.b64encode(b"bad") + b"\n"
        rows[-2] = rows[-2].replace(second.name.encode(), b"other.png")
        rows[-1] = rows[-1].replace(b"done 2", b"done 3")
        self.refuse(b"".join(rows), "PNG", "byte count", "SHA-256", "closing name", "frame count")

    def test_refuses_repetition_and_incomplete_or_malformed_control_lines(self) -> None:
        wire = self.encode(self.image)
        rows = wire.splitlines(keepends=True)
        frame = b"".join(rows[:-1])
        for data, reason in (
            (b"", "producer did not finish"),
            (b"wrapper refused\n", "producer did not finish"),
            (frame, "producer did not finish"),
            (b"".join(rows[:-2]), "unclosed"),
            (b"".join(rows[:-2] + rows[-1:]), "unclosed"),
            (rows[0] + wire, "unclosed"),
            (rows[-2] + wire, "unexpected"),
            (wire + rows[-1], "after producer"),
            (wire + b"later row\n", "after producer"),
            (wire[:-1], "incomplete control"),
            (rows[0] + rows[1].strip(), "incomplete base64"),
            (wire.replace(b"done 1", b"done 2"), "frame count"),
            (wire.replace(b"done 1 0", b"done 1 256"), "closing line"),
            (wire.replace(b"done 1 0", b"done 1 -1"), "closing line"),
            (wire.replace(b"done 1", b"done x"), "closing line"),
            (wire.replace(b"begin", b"unknown"), "control"),
            (wire.replace(hashlib.sha256(PNG).hexdigest().encode(), b"bad"), "header"),
            (wire.replace(f" {len(PNG)} ".encode(), b" -1 "), "header"),
            (frame + frame + rows[-1].replace(b"done 1", b"done 2"), "duplicate"),
        ):
            with self.subTest(reason=reason, length=len(data)):
                self.refuse(data, reason)

    def test_invalid_base64_width_encoding_padding_and_signature(self) -> None:
        rows = self.encode(self.image).splitlines(keepends=True)
        for line, problem in (
            (b"\n", "width"), (b"A" * 80 + b"\n", "width"), (b"***\n", "base64"),
            (b"A\n", "base64"), (b"AB==\n", "noncanonical"), (b"AA==\n", "width"),
        ):
            with self.subTest(line=line):
                self.refuse(b"".join([rows[0], line, *rows[2:]]), problem)
        split = rows[1][:4] + b"\n" + rows[1][4:]
        self.refuse(b"".join([rows[0], split, *rows[2:]]), "width")
        bad = b"fiction"
        header = b"GIDEON-IMAGE begin fake.png %d %s\n" % (len(bad), hashlib.sha256(bad).hexdigest().encode())
        self.refuse(header + base64.b64encode(bad) + b"\nGIDEON-IMAGE end fake.png\n" + rows[-1], "PNG")

    def test_session_command_keeps_codes_and_fails_a_cut_pipe(self) -> None:
        for status in (0, 17, None):
            with self.subTest(status=status):
                wire = self.encode(self.image, status=status or 0) if status is not None else b""
                target = self.root / f"out-{status}"
                result = subprocess.run(
                    [sys.executable, "-m", "tools.imageframes", str(target)],
                    input=b"example row\n" + wire, capture_output=True, check=False,
                )
                self.assertEqual(result.stdout, b"example row\n")
                if status is None:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(b"producer did not finish", result.stderr)
                    self.assertFalse(target.exists())
                else:
                    self.assertEqual(result.returncode, status, result.stderr)
                    self.assertEqual((target / NAME).read_bytes(), PNG)
