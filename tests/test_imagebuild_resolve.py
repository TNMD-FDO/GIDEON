"""Image resolution contracts over a fictitious pip installation and wheel index."""

import io
import json
import os
import shlex
import stat
import unittest
from collections.abc import Mapping
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

import test_imagebuild
from test_imagebuild import (
    BASE_DIGEST,
    BUILT_DIGEST,
    INPUTS_DIGEST,
    REPO,
    ROOT,
    SITE_PATH,
    FakeFetcher,
    FakeHost,
    done,
    files,
    run_tool,
)
from test_pinwatch_pypi import index_reply, response

from gideon.host.cotenants import OWNERSHIP_PREFIX
from gideon.host.egress import load_egress_allowlist
from gideon.host.images import BuiltImagePin, load_image_lock
from gideon.host.sysio import RealHost
from tools.imagebuild.cli import main
from tools.imagebuild.resolve import RESOLUTIONS, WHEEL_HOSTS, render
from tools.pinwatch.fetch import Response
from tools.pinwatch.pypi import PYPI_INDEX_ROOT, normalize_project

REPORT = (ROOT / "tests/fixtures/imagebuild/pip-report.json").read_text()
LOCK = f"""version: 1
images:
  gideon-parse:
    build: images/gideon-parse
    base: docker.io/library/fictitious:99
    base_digest: {BASE_DIGEST}
    build_args:
      DOCLING_VERSION: "91.2.3"
    watch:
      DOCLING_VERSION:
        pypi_project: docling
    build_files:
      requirements.txt:
        resolved_with: DOCLING_VERSION
      requirements-torch.txt:
        resolved_with: DOCLING_VERSION
      model-files.txt:
        resolved_with: DOCLING_VERSION
      fetch-models.py:
        resolved_with: DOCLING_VERSION
    inputs_digest: {INPUTS_DIGEST}
    digest: {BUILT_DIGEST}
"""
BUILD = REPO / "images/gideon-parse"
FIRST = BUILD / "requirements.txt"
SECOND = BUILD / "requirements-torch.txt"
ARGS = ["gideon-parse", "--resolve", "--to", "registry.example/fictitious"]


class WheelIndex(FakeFetcher):
    """Serve exact wheel filenames and retain the build tool's probe history."""

    def __init__(self) -> None:
        super().__init__()
        self.replies: dict[str, Response] = {}
        for item in json.loads(REPORT)["install"]:
            metadata = item["metadata"]
            name = normalize_project(metadata["name"])
            if name in {"torch", "torchvision"}:
                continue
            download = item["download_info"]
            filename = unquote(urlsplit(download["url"]).path.split("/")[-1])
            archive = download["archive_info"]
            if name == "fictitious-render":
                digest = "2" * 64
            elif name == "fictitious-template":
                digest = "f" * 64
            elif "hash" in archive:
                digest = archive["hash"].split("=")[1]
            else:
                digest = archive["hashes"]["sha256"]
            wheel = {"filename": filename, "hashes": {"sha256": digest}}
            self.replies[f"{PYPI_INDEX_ROOT}/{name}/"] = response(
                index_reply([metadata["version"]], [wheel])
            )

    def get(
        self, url: str, *, headers: Mapping[str, str] | None = None, method: str = "GET",
    ) -> Response:
        if url in self.replies:
            self.calls.append(url)
            return self.replies[url]
        return super().get(url, headers=headers, method=method)


class ResolveContracts(unittest.TestCase):
    def test_resolves_both_files_and_reports_the_second_run_unchanged(self) -> None:
        carried = {
            str(BUILD / name): f"fictitious {name} original\n"
            for name in RESOLUTIONS["gideon-parse"].carried
        }
        host = FakeHost(files={**files(lock_text=LOCK), **carried})
        index = WheelIndex()
        with patch.object(host, "run", return_value=done([], stdout=REPORT)) as docker:
            for state in ("changed", "unchanged"):
                with self.subTest(state=state):
                    code, out, err = run_tool(host, index, ARGS)
                    self.assertEqual((code, err), (0, ""))
                    self.assertEqual(out.count("gideon-parse: note"), 2)
                    self.assertIn("note — fictitious-render", out)
                    self.assertIn("note — If the RapidOCR pin moved, re-read model-files.txt, fetch-models.py", out)
                    for path, original in carried.items():
                        self.assertEqual(host.files[path], original)
                        self.assertNotIn(path, host.writes)
                    self.assertIn(f"requirements.txt: 5 packages, {state}", out)
                    self.assertIn(f"requirements-torch.txt: 2 packages, {state}", out)
                    self.assertIn("2 ordinary packages from the CPU index", out)
                    self.assertIn("python3 -m tools.imagebuild gideon-parse --to registry.example/fictitious", out)
                    self.assertCountEqual(
                        [url for url in index.calls if url.startswith(f"{PYPI_INDEX_ROOT}/")],
                        index.replies.keys(),
                    )
                    index.calls.clear()
            self.assertEqual(docker.call_count, 2)
        self.assertEqual(
            host.files[str(BUILD / "requirements.txt")],
            "# A build input that images.lock names and hashes.\n"
            "# Regenerate this file whole. Never edit individual lines.\n"
            "# Installs from PyPI.\n"
            "--index-url https://pypi.org/simple\n"
            "--only-binary=:all:\n"
            "--require-hashes\n"
            f"docling==91.2.3 --hash=sha256:{'a' * 64}\n"
            f"fictitious-legacy==95.0 --hash=sha256:{'e' * 64}\n"
            f"fictitious-parser-core==94.0 --hash=sha256:{'d' * 64}\n"
            f"fictitious-render==97.0 --hash=sha256:{'2' * 64}\n"
            f"fictitious-template==96.0 --hash=sha256:{'f' * 64}\n",
        )
        self.assertEqual(
            host.files[str(BUILD / "requirements-torch.txt")],
            "# A build input that images.lock names and hashes.\n"
            "# Regenerate this file whole. Never edit individual lines.\n"
            "# Installs from PyTorch's CPU index.\n"
            "--index-url https://download.pytorch.org/whl/cpu\n"
            "--only-binary=:all:\n"
            "--require-hashes\n"
            f"torch==92.1+cpu --hash=sha256:{'b' * 64}\n"
            f"torchvision==93.0+cpu --hash=sha256:{'c' * 64}\n",
        )

    def assert_refused(
        self, problem: str, fix: str, *, stdout: str = REPORT, rc: int = 0, stderr: str = "",
        index: FakeFetcher | None = None, args: list[str] = ARGS, lock: str = LOCK,
        before_container: bool = False,
    ) -> str:
        original = files(lock_text=lock)
        original[str(FIRST)] = "fictitious first original"
        original[str(SECOND)] = "fictitious second original"
        host = FakeHost(files=original)
        with patch.object(host, "run", return_value=done([], rc, stdout, stderr)) as docker:
            code, out, err = run_tool(host, index or WheelIndex(), args)
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err.startswith("tools.imagebuild: "), err)
        detail, separator, remedy = err.partition(". Fix: ")
        self.assertIn(problem, detail)
        self.assertTrue(separator, err)
        self.assertIn(fix, remedy)
        self.assertEqual(docker.call_count, 0 if before_container else 1)
        self.assertEqual(host.writes, [])
        self.assertEqual(host.chowns, [])
        self.assertEqual(host.files, original)
        return err

    def test_report_refusals(self) -> None:
        self.assert_refused("unreadable pip", "installation report", stdout="not JSON")
        self.assert_refused("no install list", "installation report", stdout="{}")
        cases = (
            ("docling", "name", ".bad", "invalid package name", "developer"),
            ("docling", "version", "bad", "invalid version", "developer"),
            ("docling", "version", "91.2.4", "expected docling==91.2.3", "images.lock"),
            ("docling", "provides_extra", ["rapidocr"], "extra onnxruntime", "developer"),
            ("torch", "version", "92.1", "torch 92.1 lacks +cpu", "developer"),
            ("fictitious-legacy", "version", "95.0+local", "local segment", "developer"),
            ("fictitious-render", "name", "Fictitious_parser.core", "repeated normalized", "developer"),
        )
        for project, field, value, problem, fix in cases:
            with self.subTest(project=project, field=field, value=value):
                document = json.loads(REPORT)
                packages = {normalize_project(item["metadata"]["name"]): item for item in document["install"]}
                packages[project]["metadata"][field] = value
                self.assert_refused(problem, fix, stdout=json.dumps(document))

    def test_each_required_package_must_be_present(self) -> None:
        for name in ("torch", "torchvision"):
            with self.subTest(name=name):
                document = json.loads(REPORT)
                document["install"] = [
                    item for item in document["install"] if item["metadata"]["name"] != name
                ]
                self.assert_refused(f"missing required package {name}", "developer", stdout=json.dumps(document))

    def test_download_refusals(self) -> None:
        for change, problem in (
            ({"archive_info": {}}, "torch has no SHA-256"),
            ({"url": "https://unknown.example/fictitious.whl"}, "unknown wheel host"),
            ({"url": "https://download.pytorch.org/fictitious.zip"}, "wheel download"),
        ):
            with self.subTest(problem=problem):
                document = json.loads(REPORT)
                torch = next(item for item in document["install"] if item["metadata"]["name"] == "torch")
                torch["download_info"].update(change)
                self.assert_refused(problem, "developer", stdout=json.dumps(document))
        document = json.loads(REPORT)
        document["install"][0]["is_direct"] = True
        self.assert_refused("direct", "developer", stdout=json.dumps(document))

    def test_index_refusals(self) -> None:
        url = f"{PYPI_INDEX_ROOT}/docling/"
        for change, problem in (
            ({"filename": "another.whl"}, "does not serve"),
            ({"yanked": "fictitious reason"}, "yanked"),
            ({"hashes": {}}, "no SHA-256"),
            ({"hashes": {"sha256": "0" * 64}}, "differs from PyPI"),
        ):
            with self.subTest(problem=problem):
                index = WheelIndex()
                reply = json.loads(index.replies[url].body)
                reply["files"][0].update(change)
                index.replies[url] = response(reply)
                err = self.assert_refused(problem, "developer", index=index)
                self.assertIn("docling", err)
                self.assertIn("docling-91.2.3-py3-none-any.whl", err)
                self.assertNotRegex(err, "[a-f0-9]{64}")
        index = WheelIndex()
        del index.replies[url]
        index.unreachable.add(url)
        self.assert_refused("PyPI's index for docling", "egress to PyPI", index=index)

    def test_install_log_prefers_all_error_lines_and_falls_back_to_command_detail(self) -> None:
        err = self.assert_refused(
            "pip resolution failed: ERROR: missing wheel ERROR: no candidate", "both indexes",
            rc=10, stdout="", stderr="Collecting fictitious\nERROR: missing wheel\nprogress\nERROR: no candidate\n",
        )
        self.assertNotIn("Collecting", err)
        self.assertNotIn("progress", err)
        self.assert_refused(
            "pip resolution failed: fictitious interpreter error | fictitious output", "both indexes",
            rc=10, stdout="fictitious output", stderr="fictitious interpreter error",
        )

    def test_failed_check_reports_its_own_output(self) -> None:
        err = self.assert_refused(
            "pip check failed: fictitious dependency missing", "developer",
            rc=11, stdout="", stderr="fictitious dependency missing\n",
        )
        self.assertEqual(err.partition(". Fix: ")[0], "tools.imagebuild: pip check failed: fictitious dependency missing")

    def test_docker_failures(self) -> None:
        for rc, message, problem, fix in (
            (127, "missing", "Docker run is not available", "host provision --only docker-engine"),
            (1, "permission denied", "Docker refused run", "Docker access"),
            (125, "manifest unknown", "manifest unknown",
             "registry mirror --to registry.example/fictitious from this checkout"),
        ):
            with self.subTest(message=message):
                self.assert_refused(problem, fix, rc=rc, stderr=message, stdout="")

    def test_unreachable_egress_and_unregistered_pin_stop_before_docker(self) -> None:
        self.assert_refused(
            "unreachable egress hosts", "egress_proxy", index=FakeFetcher({"pypi.org"}),
            before_container=True,
        )
        self.assert_refused(
            "postgres has no registered resolution", "gideon-parse",
            lock=test_imagebuild.LOCK_TEXT, args=["postgres", "--resolve"], before_container=True,
        )

    def test_missing_carried_file_refuses_before_docker(self) -> None:
        """The lock must carry every model input alongside the generated files."""
        for name in RESOLUTIONS["gideon-parse"].carried:
            with self.subTest(name=name):
                self.assert_refused(
                    "no registered resolution matching", "registered build files",
                    lock=LOCK.replace(f"      {name}:\n        resolved_with: DOCLING_VERSION\n", ""),
                    before_container=True,
                )

    def test_check_and_resolve_are_mutually_exclusive(self) -> None:
        host = FakeHost(files=files(lock_text=LOCK))
        index = WheelIndex()
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit) as caught:
            main([*ARGS, "--check"], host=host, fetcher=index)
        self.assertEqual(caught.exception.code, 2)
        for fragment in ("usage:", "--check", "--resolve"):
            self.assertIn(fragment, errors.getvalue())
        self.assertEqual((host.calls, host.writes, index.calls), ([], [], []))

    def test_proxy_only_reaches_the_child_environment_and_dry_run_prints_the_command(self) -> None:
        checkout = files(lock_text=LOCK)
        proxy = "http://proxy.example:3128"
        checkout[SITE_PATH] += f'\negress_proxy: "{proxy}"\n'
        checkout["/etc/gideon/secrets/proxy_auth"] = "user:fictitious-password"
        host = FakeHost(files=checkout)
        index = WheelIndex()
        script = (
            "pip --isolated install --ignore-installed --only-binary=:all: --no-cache-dir "
            "--index-url https://pypi.org/simple --extra-index-url https://download.pytorch.org/whl/cpu "
            '--report /tmp/report.json "$1" >/tmp/install.log 2>&1 '
            "|| { cat /tmp/install.log >&2; exit 10; }; "
            "pip check >&2 || exit 11; cat /tmp/report.json"
        )
        expected = (
            "docker", "run", "--rm", "--name", f"{OWNERSHIP_PREFIX}-resolve-gideon-parse",
            "--env", "HTTP_PROXY", "--env", "HTTPS_PROXY", "--env", "NO_PROXY",
            "--entrypoint", "/bin/sh", f"registry.example/fictitious/gideon-parse@{BASE_DIGEST}",
            "-c", script, "resolve", "docling[rapidocr,onnxruntime]==91.2.3",
        )
        code, dry, err = run_tool(host, index, [*ARGS, "--dry-run"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(dry, f"gideon-parse: would resolve — {shlex.join(expected)}\n")
        self.assertEqual((host.calls, host.writes, index.calls), ([], [], []))
        host.commands[expected] = done(expected, stdout=REPORT)
        code, out, err = run_tool(host, index, ARGS)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(len(host.calls), 1)
        command, env, _ = host.calls[0]
        self.assertEqual(command, expected)
        assert env is not None
        for key in ("HTTP_PROXY", "HTTPS_PROXY"):
            self.assertEqual(env[key], "http://user:fictitious-password@proxy.example:3128")
        for fragment in ("proxy.example", "fictitious-password"):
            self.assertNotIn(fragment, dry + out + err + " ".join(command))

    def test_a_file_changed_during_the_run_is_left_as_found(self) -> None:
        checkout = files(lock_text=LOCK)
        checkout[str(FIRST)] = "fictitious first original"
        checkout[str(SECOND)] = "fictitious second original"
        host = FakeHost(files=checkout)

        def another_run_writes(*_: object, **__: object) -> object:
            host.files[str(SECOND)] = "fictitious second run output"
            return done([], stdout=REPORT)

        with patch.object(host, "run", side_effect=another_run_writes):
            code, out, err = run_tool(host, WheelIndex(), ARGS)
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"{SECOND} changed while the set was resolved", err)
        self.assertIn("Fix: Run the command again once no other resolution", err)
        self.assertEqual(host.writes, [])
        self.assertEqual(host.files[str(FIRST)], "fictitious first original")
        self.assertEqual(host.files[str(SECOND)], "fictitious second run output")

    def test_missing_and_malformed_files_are_replaced_and_handed_back(self) -> None:
        checkout = files(lock_text=LOCK)
        checkout[str(FIRST)] = "a fictitious ungrammatical requirement\n"
        host = FakeHost(files=checkout)
        with patch.object(host, "run", return_value=done([], stdout=REPORT)):
            code, out, err = run_tool(
                host, WheelIndex(), ARGS, environ={"SUDO_UID": "123", "SUDO_GID": "456"},
            )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.count("packages, changed"), 2)
        self.assertCountEqual(host.chowns, [(str(path), 123, 456) for path in (FIRST, SECOND)])
        for path in (FIRST, SECOND):
            self.assertTrue(host.files[str(path)].startswith("# A build input"))


class PairWriteContracts(unittest.TestCase):
    """Exercise the CLI against real file metadata and a simulated container."""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"SUDO_UID": "", "SUDO_GID": ""}))
        self.host = RealHost()
        self.docker = self.enterContext(patch.object(self.host, "run", return_value=done([], stdout=REPORT)))
        self.site = self.root / "site.yaml"
        checkout = files(lock_text=LOCK)
        self.site.write_text(checkout[SITE_PATH])
        for name in ("images.lock", "config/egress.yaml"):
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(checkout[str(REPO / name)])
        self.first = self.root / FIRST.relative_to(REPO)
        self.second = self.root / SECOND.relative_to(REPO)
        self.first.parent.mkdir(parents=True)
        self.first.write_bytes(b"\xffnot UTF-8\r\n")
        self.first.chmod(0o600)
        self.second.write_bytes(b"fictitious second input\r\n")
        self.second.chmod(0o640)
        self.originals = self.snapshot()

    def snapshot(self) -> dict[Path, tuple[bytes, int, int, int]]:
        saved = {}
        for path in (self.first, self.second):
            info = path.stat()
            saved[path] = (path.read_bytes(), stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid)
        return saved

    def invoke(self) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(ARGS, root=self.root, site_path=self.site, host=self.host, fetcher=WheelIndex())
        return code, out.getvalue(), err.getvalue()

    def test_non_utf8_file_is_replaced(self) -> None:
        code, out, err = self.invoke()
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"{self.first.name}: 5 packages, changed", out)
        self.assertIn("docling==91.2.3", self.first.read_text())

    def test_cannot_keep_an_existing_file_stops_before_the_download(self) -> None:
        for operation in ("read_bytes", "stat"):
            with self.subTest(operation=operation):
                self.check_unreadable(operation)

    def check_unreadable(self, operation: str) -> None:
        original = getattr(self.host, operation)

        def refuse_second(path: Path) -> object:
            if path == self.second:
                raise PermissionError("fictitious read refusal")
            return original(path)

        with (
            patch.object(self.host, operation, side_effect=refuse_second),
            patch.object(self.host, "write_text") as write,
        ):
            code, out, err = self.invoke()
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"cannot save {self.second}", err)
        self.assertIn(f"Fix: Make {self.second} readable or remove it", err)
        self.docker.assert_not_called()
        write.assert_not_called()
        self.assertEqual(self.snapshot(), self.originals)

    def test_failed_second_replacement_restores_the_first_or_removes_a_new_file(self) -> None:
        write = self.host.write_text

        def refuse_second(path: Path, text: str) -> None:
            if path == self.second:
                raise PermissionError("fictitious second replacement failure")
            write(path, text)

        for absent in (False, True):
            with self.subTest(absent=absent):
                if absent:
                    self.first.unlink()
                with patch.object(self.host, "write_text", side_effect=refuse_second):
                    code, out, err = self.invoke()
                self.assertEqual((code, out), (1, ""))
                self.assertIn(f"cannot replace or hand back {self.second.name}", err)
                self.assertIn("both files are as the run found them", err)
                self.assertIn("Fix: Check write", err)
                if absent:
                    self.assertFalse(self.first.exists())
                    self.assertEqual(self.second.read_bytes(), self.originals[self.second][0])
                else:
                    self.assertEqual(self.snapshot(), self.originals)

    def test_each_failed_hand_back_restores_content_mode_and_ids(self) -> None:
        for failing in (self.first, self.second):
            with self.subTest(failing=failing):
                self.check_hand_back(failing)

    def check_hand_back(self, failing: Path) -> None:
        # Only simulate sudo's hand-backs. Rollback uses the real owner.
        chown = self.host.chown
        restored: list[Path] = []

        def hand_back(path: Path, uid: int, gid: int) -> None:
            if (uid, gid) == (12345, 23456):
                if path == failing:
                    raise PermissionError("fictitious hand-back failure")
                return
            restored.append(path)
            chown(path, uid, gid)

        with (
            patch.dict(os.environ, {"SUDO_UID": "12345", "SUDO_GID": "23456"}),
            patch.object(self.host, "chown", side_effect=hand_back),
        ):
            code, out, err = self.invoke()
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"cannot replace or hand back {failing.name}", err)
        self.assertIn("both files are as the run found them", err)
        self.assertIn("Fix: Check write", err)
        self.assertCountEqual(restored, [self.first] if failing == self.first else list(self.originals))
        self.assertEqual(self.snapshot(), self.originals)

    def test_failed_restoration_names_only_the_file_still_different(self) -> None:
        restore = self.host.write_bytes

        def refuse_first(path: Path, data: bytes, *, mode: int) -> None:
            if path == self.first:
                raise PermissionError("fictitious restoration failure")
            restore(path, data, mode=mode)

        with (
            patch.dict(os.environ, {"SUDO_UID": "12345", "SUDO_GID": "23456"}),
            patch.object(self.host, "chown", side_effect=[None, PermissionError(), None]),
            patch.object(self.host, "write_bytes", side_effect=refuse_first),
        ):
            code, out, err = self.invoke()
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"restoration failed for {self.first}. Fix: Restore {self.first} ", err)
        self.assertNotIn(str(self.second), err)
        self.assertNotIn(str(self.first.parent), err.replace(str(self.first), ""))
        self.assertNotIn("Dockerfile", err)
        current = self.snapshot()
        self.assertEqual(current[self.second], self.originals[self.second])
        self.assertNotEqual(current[self.first], self.originals[self.first])


class ResolutionArtifacts(unittest.TestCase):
    def test_registered_file_sets_and_arguments_match_the_committed_lock(self) -> None:
        result = load_image_lock(ROOT / "images.lock")
        assert result.lock is not None, result.errors
        pins = {
            pin.name: pin for pin in result.lock.images if isinstance(pin, BuiltImagePin) and pin.build_files
        }
        self.assertEqual(RESOLUTIONS.keys(), pins.keys())
        for name, pin in pins.items():
            with self.subTest(name=name):
                resolution = RESOLUTIONS[name]
                self.assertEqual(pin.build_files, dict.fromkeys(
                    (resolution.ordinary.filename, resolution.named.filename, *resolution.carried),
                    resolution.argument,
                ))
                self.assertIn(resolution.argument, pin.build_args)

    def test_committed_build_files_round_trip_as_bytes(self) -> None:
        pin = test_imagebuild.committed_parse_pin()
        resolution = RESOLUTIONS[pin.name]
        for rule in (resolution.ordinary, resolution.named):
            with self.subTest(filename=rule.filename):
                original = (ROOT / pin.build / rule.filename).read_bytes()
                pins = {
                    line.partition("==")[0]: line
                    for line in original.decode().splitlines() if not line.startswith(("#", "--"))
                }
                self.assertTrue(pins)
                self.assertEqual(render(rule, pins).encode(), original)

    def test_indexes_and_wheel_hosts_belong_to_image_build(self) -> None:
        result = load_egress_allowlist(ROOT / "config/egress.yaml")
        assert result.allowlist is not None, result.errors
        group = result.allowlist.group("image-build")
        assert group is not None
        allowed = {entry.host for entry in group.hosts}
        self.assertLessEqual(WHEEL_HOSTS, allowed)
        for resolution in RESOLUTIONS.values():
            for rule in (resolution.ordinary, resolution.named):
                self.assertIn(urlsplit(rule.index).hostname, allowed)

    def test_parse_smoke_accepts_rendered_requirements_with_matching_distributions(self) -> None:
        smoke = test_imagebuild.ParseSmoke()
        self.addCleanup(smoke.doCleanups)
        smoke.setUp()
        resolution = RESOLUTIONS["gideon-parse"]
        for rule in (resolution.ordinary, resolution.named):
            pins = {
                name: f"{name}=={version} --hash=sha256:{'a' * 64}"
                for name, version in smoke.pins.items()
                if (name in resolution.named.packages) == (rule == resolution.named)
            }
            (smoke.directory / rule.filename).write_text(render(rule, pins))
        with smoke.smoke_environment() as output:
            exec(smoke.script, {})
        for name, version in smoke.pins.items():
            self.assertIn(f"{name} {version}", output.getvalue().splitlines())
