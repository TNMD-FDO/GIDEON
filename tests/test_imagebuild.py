"""Contracts for the box-side built-image tool over fake Host/Fetcher seams."""

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import unittest
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from unittest.mock import patch as mock_patch

from forms_harness import COMMAND_PREFIXES

from gideon.host import report
from gideon.host.images import (
    BuiltImagePin,
    RegistryTarget,
    compute_inputs_digest,
    load_image_lock,
    load_image_lock_text,
)
from gideon.host.render.parse import OCR_MODEL_DIRECTORY
from gideon.host.sysio import Command, PathLike, RealHost
from tools.imagebuild.build import (
    _PARSE_FETCH_SCRIPT,
    _PARSE_MODEL_PINS,
    _PARSE_REQUIREMENTS_DIR,
    SMOKE,
    BuildPlan,
    CacheRecord,
    Smoke,
    _smoke_argv,
    build,
    build_file_digests,
    build_plan,
    check,
    image_labels,
    owned_records,
    parse_usage,
    prune_filter,
    read_build_files,
)
from tools.imagebuild.cli import main
from tools.pinwatch.fetch import FetchError, Response

ROOT = Path(__file__).resolve().parent.parent
REPO = Path("/repo")
SITE_PATH = "/tmp/site.yaml"
LOCK_PATH = "/repo/images.lock"
DOCKERFILE_PATH = "/repo/images/postgres/Dockerfile"
BASE_DIGEST = "sha256:" + "a" * 64
INPUTS_DIGEST = "sha256:" + "b" * 64
BUILT_DIGEST = "sha256:" + "c" * 64
PUSHED_DIGEST = "sha256:" + "d" * 64
VERSION = "1000.0.0-1.example"
DOCKERFILE = "ARG BASE\nFROM ${BASE}\nARG PGBACKREST_VERSION\nRUN echo built\n"
LOCK_TEXT = (
    "# fictitious built lock\n"
    "version: 1\n"
    "images:\n"
    "  postgres:\n"
    "    build: images/postgres\n"
    "    base: docker.io/library/example:18\n"
    f"    base_digest: {BASE_DIGEST}\n"
    "    build_args:\n"
    f"      PGBACKREST_VERSION: {VERSION}\n"
    "    watch:\n"
    "      PGBACKREST_VERSION:\n"
    "        apt_index: https://apt.example/dists/fictitious/Packages\n"
    "        package: pgbackrest\n"
    f"    inputs_digest: {INPUTS_DIGEST}\n"
    f"    digest: {BUILT_DIGEST}\n"
)
BUILD_FILE = "example-pins.txt"
BUILD_FILE_PATH = f"/repo/images/postgres/{BUILD_FILE}"
BUILD_FILE_TEXT = "fictitious package pins\r\nUTF-8 text: caf\u00e9\r\n"
LOCK_WITH_FILE = LOCK_TEXT.replace(
    "    inputs_digest:",
    f"    build_files:\n      {BUILD_FILE}:\n        resolved_with: PGBACKREST_VERSION\n    inputs_digest:",
)
TARGET = RegistryTarget("http", "127.0.0.1:5000", "")


MIRRORED_LOCK_TEXT = (
    "version: 1\n"
    "images:\n"
    "  postgres:\n"
    "    source: docker.io/library/example:18\n"
    f"    digest: {BUILT_DIGEST}\n"
)


# Fictitious cache records, with descendants listed before their registry pulls.
USAGE_TEXT = "\n".join(
    json.dumps({
        "CreatedAt": "2001-01-01T00:00:00Z",
        "Description": description,
        "ID": letter * 25,
        "LastUsedAt": "2001-01-02T00:00:00Z",
        "Mutable": False,
        "Parents": [parent * 25 for parent in parents] if parents else None,
        "Reclaimable": True,
        "Shared": True,
        "Size": size,
        "Type": "regular",
        "UsageCount": 2,
    })
    for letter, description, parents, size in (
        ("g", "COPY fictitious wheel", "f", "7MB"),
        ("f", "mount / from exec fictitious install", "e", "6MB"),
        ("e", "mount / from exec fictitious compile", "d", "5MB"),
        ("d", f"pulled from 127.0.0.1:5000/python@{BASE_DIGEST}", "", "4MB"),
        ("c", "COPY fictitious configuration", "b", "3MB"),
        ("b", "mount / from exec fictitious packages", "a", "2MB"),
        ("a", f"pulled from 127.0.0.1:5000/postgres@{BASE_DIGEST}", "", "1MB"),
        ("h", f"pulled from docker.io/library/python@{BASE_DIGEST}", "", "8MB"),
        ("i", "mount / from exec fictitious foreign packages", "h", "10.4GB"),
        ("j", "local source for context", "", "9kB"),
        ("k", "", "", "10MB"),
        ("l", "", "k", "11MB"),
        ("m", "mount / from exec fictitious image-store base", "l", "12MB"),
        ("n", "COPY fictitious mixed parents", "ci", "13MB"),
        ("o", "local source for dockerfile", "", "14kB"),
    )
) + "\n"
OWNED_IDS = tuple(letter * 25 for letter in "gfedcba")
USAGE_ARGV = ("docker", "buildx", "du", "--builder", "default", "--format", "json")
PRUNE_ARGV = (
    "docker", "buildx", "prune", "--builder", "default", "--all", "--force",
    "--filter", f"id=^({'|'.join(OWNED_IDS)})$",
)
RECLAIMED = "71.25MB"
PRUNE_OUTPUT = (
    "ID\tRECLAIMABLE\tSIZE\tLAST ACCESSED\n"
    + "".join(f"{record_id}\ttrue\t1.5MB\t3 minutes ago\n" for record_id in OWNED_IDS)
    + f"Total:\t{RECLAIMED}\n"
)


def done(
    argv: Sequence[str],
    rc: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(argv), rc, stdout, stderr)


class FakeFetcher:
    """Return HTTP answers for every URL, or raise FetchError for named hosts."""

    def __init__(self, unreachable: set[str] | None = None) -> None:
        self.unreachable = unreachable or set()
        self.calls: list[str] = []

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        method: str = "GET",
    ) -> Response:
        del headers, method
        self.calls.append(url)
        if any(host in url for host in self.unreachable):
            raise FetchError(url, "unreachable")
        return Response(503, {}, b"still an HTTP answer")


class FakeHost:
    """A dict-backed Host recording every command, write, and ownership change."""

    def __init__(
        self,
        commands: Mapping[tuple[str, ...], subprocess.CompletedProcess[str] | list[subprocess.CompletedProcess[str]]] | None = None,
        *,
        files: Mapping[str, str] | None = None,
        directories: set[str] | None = None,
    ) -> None:
        self.commands = dict(commands or {})
        self.files = dict(files or {})
        self.directories = set(directories or set())
        self.calls: list[tuple[tuple[str, ...], Mapping[str, str] | None, PathLike | None]] = []
        self.writes: list[str] = []
        self.chowns: list[tuple[str, int, int]] = []

    def run(
        self,
        argv: Command,
        *,
        check: bool = False,
        input: str | None = None,
        cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del check, input, timeout
        command = tuple(argv)
        self.calls.append((command, env, cwd))
        outcome = self.commands.get(command)
        if isinstance(outcome, list):
            return outcome.pop(0) if len(outcome) > 1 else outcome[0]
        if outcome is not None:
            return outcome
        if command == (sys.executable, "tests/regenerate_render_fixtures.py"):
            return done(command)
        return done(command, 127, stderr="docker: command not found")

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def write_text(
        self,
        path: PathLike,
        text: str,
        *,
        encoding: str = "utf-8",
        mode: int = 0o644,
    ) -> None:
        del encoding, mode
        key = os.fspath(path)
        self.files[key] = text
        self.writes.append(key)

    def exists(self, path: PathLike) -> bool:
        key = os.fspath(path)
        return key in self.files or key in self.directories

    def listdir(self, path: PathLike) -> list[str]:
        parent = os.fspath(path).rstrip("/")
        names: set[str] = set()
        for candidate in (*self.files, *self.directories):
            if not candidate.startswith(parent + "/"):
                continue
            remainder = candidate[len(parent) + 1 :]
            names.add(remainder.split("/", 1)[0])
        return sorted(names)

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        del missing_ok
        self.files.pop(os.fspath(path), None)

    def stat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key in self.directories:
            return os.stat_result((stat.S_IFDIR | 0o755, 0, 0, 0, 0, 0, 0, 0, 0, 0))
        if key in self.files:
            return os.stat_result((stat.S_IFREG | 0o644, 0, 0, 0, 0, 0, 0, 0, 0, 0))
        raise FileNotFoundError(key)

    def chmod(self, path: PathLike, mode: int) -> None:
        del path, mode

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        self.chowns.append((os.fspath(path), uid, gid))

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        del mode, parents, exist_ok
        self.directories.add(os.fspath(path))

    def geteuid(self) -> int:
        return 1000


def files(*, lock_text: str = LOCK_TEXT) -> dict[str, str]:
    return {
        LOCK_PATH: lock_text,
        SITE_PATH: (ROOT / "config/site.example.yaml").read_text(),
        "/repo/config/egress.yaml": (ROOT / "config/egress.yaml").read_text(),
        DOCKERFILE_PATH: DOCKERFILE,
    }


def fictitious_pin(lock_text: str = LOCK_WITH_FILE) -> BuiltImagePin:
    result = load_image_lock_text(lock_text)
    assert result.ok and result.lock is not None, result.errors
    pin = result.lock.images[0]
    assert isinstance(pin, BuiltImagePin)
    return pin


def committed_parse_pin() -> BuiltImagePin:
    result = load_image_lock(ROOT / "images.lock")
    assert result.ok and result.lock is not None, result.errors
    pin = next(pin for pin in result.lock.images if pin.name == "gideon-parse")
    assert isinstance(pin, BuiltImagePin)
    return pin


def postgres_labels(file_digest: str | None = None) -> dict[str, str]:
    labels = {
        "org.opencontainers.image.base.name": "docker.io/library/example:18",
        "org.opencontainers.image.base.digest": BASE_DIGEST,
        "gideon.build-arg.PGBACKREST_VERSION": VERSION,
    }
    if file_digest is not None:
        labels[f"gideon.build-file.{BUILD_FILE}"] = file_digest
    return labels


def build_commands(
    *,
    target: str = "127.0.0.1:5000",
    digest: str = PUSHED_DIGEST,
    smoke: subprocess.CompletedProcess[str] | None = None,
    file_digest: str | None = None,
) -> dict[tuple[str, ...], subprocess.CompletedProcess[str]]:
    repository = f"{target}/postgres"
    tag = f"{repository}:18-gideon"
    smoke_argv = ("docker", "run", "--rm", "--entrypoint", "pgbackrest", tag, "version")
    return {
        ("docker", "build", "--builder", "default", "--provenance=false", "--sbom=false", "--build-arg", f"BASE={repository}@{BASE_DIGEST}", "--build-arg", f"PGBACKREST_VERSION={VERSION}",
         *(item for name, value in postgres_labels(file_digest).items() for item in ("--label", f"{name}={value}")),
         "--tag", tag, "/repo/images/postgres"): done(("docker", "build")),
        smoke_argv: smoke or done(smoke_argv, stdout=f"pgBackRest {VERSION.split('-', 1)[0]}\n"),
        ("docker", "push", tag): done(("docker", "push", tag)),
        ("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", tag): done(("docker", "image", "inspect"), stdout=json.dumps([f"{repository}@{digest}"])),
        USAGE_ARGV: done(USAGE_ARGV, stdout=USAGE_TEXT),
        PRUNE_ARGV: done(PRUNE_ARGV, stdout=PRUNE_OUTPUT),
    }


def run_tool(
    host: FakeHost,
    fetcher: FakeFetcher | None = None,
    argv: list[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with (
        contextlib.redirect_stdout(output),
        contextlib.redirect_stderr(errors),
        mock_patch.dict(os.environ, dict(environ or {}), clear=False),
    ):
        code = main(
            argv or ["postgres", "--to", "127.0.0.1:5000"],
            host=host,
            fetcher=fetcher or FakeFetcher(),
            root=REPO,
            site_path=SITE_PATH,
        )
    return code, output.getvalue(), errors.getvalue()


class BuildFiles(unittest.TestCase):
    def test_real_host_preserves_utf8_bytes_and_crlf(self) -> None:
        pin = fictitious_pin()
        contents = BUILD_FILE_TEXT.encode("utf-8")
        with TemporaryDirectory() as directory:
            checkout = Path(directory)
            build_directory = checkout / pin.build
            build_directory.mkdir(parents=True)
            (build_directory / BUILD_FILE).write_bytes(contents)
            loaded = read_build_files(RealHost(), checkout, pin)
        self.assertEqual(loaded, {BUILD_FILE: contents})
        assert isinstance(loaded, dict)
        self.assertEqual(build_file_digests(loaded), {BUILD_FILE: hashlib.sha256(contents).hexdigest()})

    def assert_file_refusal(self, answer: dict[str, bytes] | report.Problem, path: Path, problem: str) -> None:
        self.assertIsInstance(answer, report.Problem)
        assert isinstance(answer, report.Problem)
        self.assertIn(problem, answer.problem)
        self.assertIn(str(path), answer.problem)
        self.assertIn(str(path), answer.fix)

    def test_missing_unreadable_and_non_utf8_build_files_refuse(self) -> None:
        pin = fictitious_pin()
        host = RealHost()
        with TemporaryDirectory() as directory:
            checkout = Path(directory)
            path = checkout / pin.build / BUILD_FILE
            path.parent.mkdir(parents=True)
            self.assert_file_refusal(read_build_files(host, checkout, pin), path, "missing")
            path.write_text(BUILD_FILE_TEXT, encoding="utf-8")
            with mock_patch.object(host, "read_bytes", side_effect=PermissionError("fictitious read refusal")):
                self.assert_file_refusal(read_build_files(host, checkout, pin), path, "unreadable")
            path.write_bytes(b"\xff")
            answer = read_build_files(host, checkout, pin)
            self.assert_file_refusal(answer, path, "unreadable")
            assert isinstance(answer, report.Problem)
            self.assertIn("UTF-8", answer.fix)

    def test_pin_with_no_build_files_reads_nothing(self) -> None:
        host = RealHost()
        with (
            mock_patch.object(host, "read_bytes", side_effect=AssertionError("unexpected byte read")),
            mock_patch.object(host, "read_text", side_effect=AssertionError("unexpected text read")),
            mock_patch.object(host, "exists", side_effect=AssertionError("unexpected file probe")),
        ):
            self.assertEqual(read_build_files(host, REPO, fictitious_pin(LOCK_TEXT)), {})


class BuildPlans(unittest.TestCase):
    def test_every_committed_built_pin_has_a_smoke_with_declared_version_args(self) -> None:
        result = load_image_lock(ROOT / "images.lock")
        assert result.lock is not None
        for pin in result.lock.images:
            if isinstance(pin, BuiltImagePin):
                with self.subTest(image=pin.name):
                    self.assertIn(pin.name, SMOKE)
                    self.assertTrue(set(SMOKE[pin.name].version_args) <= set(pin.build_args))

    def test_opensearch_smoke_reads_plugin_descriptor_without_starting_node(self) -> None:
        result = load_image_lock(ROOT / "images.lock")
        assert result.lock is not None
        pin = next(pin for pin in result.lock.images if pin.name == "opensearch")
        assert isinstance(pin, BuiltImagePin)
        smoke = SMOKE[pin.name]
        self.assertEqual(
            smoke.argv,
            ("cat", "/usr/share/opensearch/plugins/prometheus-exporter/plugin-descriptor.properties"),
        )
        self.assertEqual(smoke.version_args, ("PROMETHEUS_EXPORTER_VERSION",))

    def test_build_plan_has_the_exact_base_tag_args_labels_and_context(self) -> None:
        result = load_image_lock_text(LOCK_TEXT)
        assert result.lock is not None
        pin = result.lock.images[0]
        assert isinstance(pin, BuiltImagePin)
        plan = build_plan(pin, RegistryTarget("http", "127.0.0.1:5000", ""), REPO, {})
        self.assertIsInstance(plan, BuildPlan)
        self.assertEqual(plan.context, REPO / "images/postgres")
        self.assertEqual(
            plan.build_argv,
            next(iter(build_commands())),
        )
        self.assertEqual(plan.smoke, Smoke(("pgbackrest", "version"), ("PGBACKREST_VERSION",)))
        self.assertEqual(plan.usage_argv, USAGE_ARGV)
        self.assertEqual(plan.prune_argv, PRUNE_ARGV[:-1])
        self.assertEqual(plan.owner, "pulled from 127.0.0.1:5000/")

    def test_build_plan_labels_each_build_file_and_refuses_a_missing_digest(self) -> None:
        pin = fictitious_pin()
        digest = hashlib.sha256(BUILD_FILE_TEXT.encode("utf-8")).hexdigest()
        plan = build_plan(pin, TARGET, REPO, {BUILD_FILE: digest})
        self.assertEqual(plan.labels, postgres_labels(digest))
        self.assertEqual(plan.build_argv, next(iter(build_commands(file_digest=digest))))
        with self.assertRaises(ValueError) as caught:
            build_plan(pin, TARGET, REPO, {})
        self.assertIn(BUILD_FILE, str(caught.exception))
        self.assertIn("digest", str(caught.exception))

    def test_only_parse_smoke_runs_without_network(self) -> None:
        self.assertEqual({name for name, smoke in SMOKE.items() if smoke.no_network}, {"gideon-parse"})
        image = "registry.example/fictitious:1000.0.0"
        for name, smoke in SMOKE.items():
            with self.subTest(image=name):
                network = ("--network", "none") if name == "gideon-parse" else ()
                self.assertEqual(_smoke_argv(image, smoke), (
                    "docker", "run", "--rm", *network, "--entrypoint", smoke.argv[0], image, *smoke.argv[1:],
                ))

    def test_cache_owner_follows_destination_registry_prefix(self) -> None:
        result = load_image_lock_text(LOCK_TEXT)
        assert result.lock is not None
        pin = result.lock.images[0]
        assert isinstance(pin, BuiltImagePin)
        plan = build_plan(pin, RegistryTarget("https", "registry.example", "fictitious/"), REPO, {})
        self.assertEqual(plan.owner, "pulled from registry.example/fictitious/")
        records = parse_usage(USAGE_TEXT.replace("127.0.0.1:5000/", "registry.example/fictitious/"))
        self.assertEqual(owned_records(records, plan.owner), OWNED_IDS)
        self.assertEqual(owned_records(parse_usage(USAGE_TEXT), plan.owner), ())

    def test_gideon_smoke_imports_direct_packages_and_reports_all_versions(self) -> None:
        smoke = SMOKE["gideon"]

        self.assertEqual(smoke.argv[:2], ("python", "-c"))
        self.assertEqual(
            smoke.version_args,
            (
                "STARLETTE_VERSION",
                "UVICORN_VERSION",
                "HTTPX_VERSION",
                "ANYIO_VERSION",
                "HTTPCORE_VERSION",
                "H11_VERSION",
                "CERTIFI_VERSION",
                "IDNA_VERSION",
                "CLICK_VERSION",
                "TYPING_EXTENSIONS_VERSION",
                "PSYCOPG_VERSION",
                "PROCRASTINATE_VERSION",
                "PSYCOPG_POOL_VERSION",
                "ASGIREF_VERSION",
                "ATTRS_VERSION",
                "CRONITER_VERSION",
                "PYTHON_DATEUTIL_VERSION",
                "SIX_VERSION",
                "PACKAGING_VERSION",
                "EYECITE_VERSION",
                "REPORTERS_DB_VERSION",
                "COURTS_DB_VERSION",
                "PYAHOCORASICK_VERSION",
                "LXML_VERSION",
                "REGEX_VERSION",
                "TIKTOKEN_VERSION",
                "REQUESTS_VERSION",
                "URLLIB3_VERSION",
                "CHARSET_NORMALIZER_VERSION",
                "FAST_DIFF_MATCH_PATCH_VERSION",
            ),
        )
        for package in ("starlette", "uvicorn", "httpx", "psycopg", "procrastinate", "eyecite", "tiktoken"):
            self.assertIn(f"import {package}", smoke.argv[2])
        for package in (
            "starlette",
            "uvicorn",
            "httpx",
            "anyio",
            "httpcore",
            "h11",
            "certifi",
            "idna",
            "click",
            "typing_extensions",
            "psycopg",
            "psycopg-binary",
            "procrastinate",
            "psycopg-pool",
            "asgiref",
            "attrs",
            "croniter",
            "python-dateutil",
            "six",
            "packaging",
            "eyecite",
            "reporters-db",
            "courts-db",
            "pyahocorasick",
            "lxml",
            "regex",
            "tiktoken",
            "requests",
            "urllib3",
            "charset-normalizer",
            "fast-diff-match-patch",
        ):
            self.assertIn(f'"{package}"', smoke.argv[2])
        self.assertIn("eyecite.get_citations", smoke.argv[2])
        self.assertIn("tiktoken.Encoding", smoke.argv[2])
        self.assertIn('encoding.encode("ab")', smoke.argv[2])
        self.assertIn("importlib.metadata.version", smoke.argv[2])
        self.assertIn("if os.getuid() == 0:", smoke.argv[2])
        self.assertIn("default user must be unprivileged", smoke.argv[2])
        self.assertIn('psycopg.pq.__impl__ != "binary"', smoke.argv[2])
        self.assertIn(
            'importlib.metadata.version("psycopg") '
            '!= importlib.metadata.version("psycopg-binary")',
            smoke.argv[2],
        )

    def test_parse_build_labels_inputs_and_judges_smoke_exit_status_and_version(self) -> None:
        pin = committed_parse_pin()
        file_digests = {
            name: hashlib.sha256((ROOT / pin.build / name).read_bytes()).hexdigest()
            for name in pin.build_files
        }
        plan = build_plan(pin, TARGET, REPO, file_digests)
        labels = image_labels(pin, file_digests)
        self.assertEqual(sum(key.startswith("gideon.build-file.") for key in labels), 4)
        self.assertEqual(plan.build_argv.count("--build-arg"), 1 + len(pin.build_args))
        self.assertIn(f"BASE={plan.repository}@{pin.base_digest}", plan.build_argv)
        for name, value in pin.build_args.items():
            self.assertIn(f"{name}={value}", plan.build_argv)
        self.assertEqual(plan.labels, {
            "org.opencontainers.image.base.name": pin.base,
            "org.opencontainers.image.base.digest": pin.base_digest,
            **{f"gideon.build-arg.{name}": value for name, value in pin.build_args.items()},
            **{f"gideon.build-file.{name}": digest for name, digest in file_digests.items()},
        })
        for name, value in plan.labels.items():
            self.assertIn(f"{name}={value}", plan.build_argv)
        self.assertEqual(plan.smoke.version_args, tuple(pin.build_args))
        smoke_argv = ("docker", "run", "--rm", "--network", "none", "--entrypoint", "python", plan.tag, *plan.smoke.argv[1:])
        push_argv = ("docker", "push", plan.tag)
        inspect_argv = ("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", plan.tag)
        version_output = "\n".join(pin.build_args.values())
        for rc, output in ((0, version_output), (1, version_output), (127, version_output), (0, "fictitious interpreter only")):
            with self.subTest(returncode=rc, output=output):
                host = FakeHost({
                    plan.build_argv: done(plan.build_argv),
                    smoke_argv: done(
                        smoke_argv, rc, stdout=output,
                        stderr="fictitious permission denied warning" if rc == 0 else "",
                    ),
                    push_argv: done(push_argv),
                    inspect_argv: done(inspect_argv, stdout=json.dumps([f"{plan.repository}@{PUSHED_DIGEST}"])),
                })
                built = build(host, plan)
                success = rc == 0 and output == version_output
                self.assertEqual(built.ok, success)
                self.assertEqual(built.refusal, rc == 127)
                calls = [call[0] for call in host.calls]
                if success:
                    self.assertEqual(built.digest, PUSHED_DIGEST)
                    self.assertEqual(calls, [plan.build_argv, smoke_argv, push_argv, inspect_argv])
                else:
                    self.assertTrue(built.fix)
                    self.assertEqual(calls, [plan.build_argv, smoke_argv])
                    if rc == 0:
                        self.assertIn("missing", built.problem or "")
                        for version in pin.build_args.values():
                            self.assertIn(version.split("-", 1)[0], built.problem or "")


class ParseSmoke(unittest.TestCase):
    """Run the image's script against fictitious kept files and installed metadata."""

    def setUp(self) -> None:
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.pins = {
            "docling": "1000.0.0",
            "fictitious-package": "1001.0.0",
            "torch": "1002.0.0+cpu",
            "torchvision": "1003.0.0+cpu",
        }
        for filename, names, index in (
            ("requirements.txt", ("docling", "fictitious-package"), "https://pypi.example/simple"),
            ("requirements-torch.txt", ("torch", "torchvision"), "https://torch.example/whl/cpu"),
        ):
            lines = ["# Fictitious resolution", f"--index-url {index}", "--only-binary=:all:", "--require-hashes"]
            lines.extend(f"{name}=={self.pins[name]} --hash=sha256:{'a' * 64}" for name in names)
            (self.directory / filename).write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.distributions = [
            SimpleNamespace(metadata={"Name": "Fictitious_Package" if name == "fictitious-package" else name}, version=version)
            for name, version in self.pins.items()
        ]
        self.pip = SimpleNamespace(metadata={"Name": "PIP"}, version="1004.0.0")
        self.distributions.append(self.pip)

        self.modules = {name: ModuleType(name) for name in (
            "docling", "docling.document_converter", "docling.datamodel", "docling.datamodel.base_models", "torch",
        )}
        for package in ("docling", "docling.datamodel"):
            self.modules[package].__path__ = []
        self.modules["docling.document_converter"].__dict__.update(
            DocumentConverter=object(), PdfFormatOption=object(),
        )
        self.modules["docling.datamodel.base_models"].__dict__.update(
            ConversionStatus=object(), InputFormat=object(),
        )
        self.torch = self.modules["torch"]
        self.torch_version = SimpleNamespace(cuda=None)
        self.torch_cuda = SimpleNamespace(is_available=lambda: False)
        self.torch.__dict__.update(
            __version__=self.pins["torch"], version=self.torch_version, cuda=self.torch_cuda,
        )
        self.models = self.directory / "models"
        self.models.mkdir()
        self.model_pins = self.directory / "model-files.txt"
        self.contents = {"first.onnx": b"alpha", "second.onnx": b"bravo"}
        self.write_models(self.contents)
        script = self.directory / "fetch-models.py"
        shutil.copyfile(ROOT / "images/gideon-parse/fetch-models.py", script)
        self.record = Path("rapidocr/default_models.yaml")
        self.package = SimpleNamespace(files=[self.record], locate_file=self.directory.joinpath)
        self.record_path = self.directory / self.record
        self.record_path.parent.mkdir()
        self.records = [
            {"model_dir": f"https://models.example/{name}", "SHA256": hashlib.sha256(data).hexdigest()}
            for name, data in self.contents.items()
        ]
        self.write_record()
        self.script = SMOKE["gideon-parse"].argv[2]
        for original, replacement in (
            (_PARSE_REQUIREMENTS_DIR, self.directory),
            (_PARSE_FETCH_SCRIPT, script),
            (_PARSE_MODEL_PINS, self.model_pins),
            (str(OCR_MODEL_DIRECTORY), self.models),
        ):
            self.assertIn(repr(original), self.script)
            self.script = self.script.replace(repr(original), repr(str(replacement)))

    def write_models(self, files: Mapping[str, bytes]) -> None:
        lines = ["host models.example"]
        for name, data in files.items():
            (self.models / name).write_bytes(data)
            digest = hashlib.sha256(data).hexdigest()
            lines.append(f"file {digest} {len(data)} {name} https://models.example/{name}")
        self.model_pins.write_text("\n".join(lines) + "\n")

    def write_record(self, backend: str = "onnxruntime") -> None:
        self.record_path.write_text(json.dumps({backend: {"nested": self.records}}))

    @contextlib.contextmanager
    def smoke_environment(self, uid: int = 10001, gid: int = 10001) -> Iterator[io.StringIO]:
        output = io.StringIO()
        with (
            mock_patch.dict(sys.modules, self.modules),
            mock_patch("importlib.metadata.distributions", return_value=self.distributions),
            mock_patch("importlib.metadata.distribution", return_value=self.package),
            mock_patch("os.getuid", return_value=uid),
            mock_patch("os.getgid", return_value=gid),
            contextlib.redirect_stdout(output),
        ):
            yield output

    def assert_smoke_refusal(self, *fragments: str) -> None:
        with self.smoke_environment(), self.assertRaises(SystemExit) as caught:
            exec(self.script, {})
        for fragment in fragments:
            self.assertIn(fragment, str(caught.exception))

    def test_parse_smoke_imports_stdlib_and_reports_interpreter_and_ids(self) -> None:
        smoke = SMOKE["gideon-parse"]
        self.assertEqual(smoke.argv[:2], ("python", "-c"))
        self.assertEqual(smoke.version_args, tuple(committed_parse_pin().build_args))
        for module in (
            "ctypes", "fcntl", "resource", "select", "selectors", "signal",
            "socket", "subprocess", "tempfile", "threading",
        ):
            self.assertIn(f"import {module}\n", self.script)
        self.assertIn("from docling.document_converter import DocumentConverter, PdfFormatOption\n", self.script)
        self.assertIn("from docling.datamodel.base_models import ConversionStatus, InputFormat\n", self.script)
        with self.smoke_environment() as output:
            exec(self.script, {})
        self.assertEqual(output.getvalue().splitlines(), [
            *sys.version.splitlines(), "uid=10001 gid=10001",
            *(f"{name} {version}" for name, version in sorted({**self.pins, "pip": self.pip.version}.items())),
            *(f"{name} {len(data)} {hashlib.sha256(data).hexdigest()}" for name, data in self.contents.items()),
            *(f"{name} matches rapidocr {entry['model_dir']} {entry['SHA256']}"
              for name, entry in zip(self.contents, self.records, strict=True)),
        ])
        for uid, gid in ((0, 10001), (10001, 0), (10002, 10001), (10001, 10002)):
            with self.subTest(uid=uid, gid=gid), self.smoke_environment(uid, gid) as output:
                with self.assertRaises(SystemExit) as caught:
                    exec(self.script, {})
                self.assertIn("uid and gid must be 10001", str(caught.exception))
                self.assertIn(sys.version, output.getvalue())
                self.assertIn(f"uid={uid} gid={gid}", output.getvalue())

    def test_model_directory_must_match_pinned_names(self) -> None:
        """An extra or missing model changes the image's inventory."""
        extra = self.models / "extra.onnx"
        extra.write_bytes(b"extra")
        self.assert_smoke_refusal("expected", "found", extra.name)
        extra.unlink()
        missing = self.models / "first.onnx"
        missing.unlink()
        self.assert_smoke_refusal("expected", missing.name, "found")

    def test_symlink_to_matching_bytes_is_refused(self) -> None:
        """The image must carry each model as a regular file."""
        path = self.models / "first.onnx"
        target = self.directory / "target"
        path.rename(target)
        path.symlink_to(target)
        self.assert_smoke_refusal(path.name, "regular file", "found l")

    def test_model_size_and_digest_mismatches_name_both_values(self) -> None:
        """A short file fails size verification and a changed byte fails hashing."""
        path = self.models / "first.onnx"
        data = self.contents[path.name]
        path.write_bytes(data[:-1])
        self.assert_smoke_refusal(path.name, f"expected {len(data)} bytes", f"found {len(data) - 1}")
        changed = b"X" + data[1:]
        path.write_bytes(changed)
        self.assert_smoke_refusal(path.name, hashlib.sha256(data).hexdigest(), hashlib.sha256(changed).hexdigest())

    def test_package_must_record_each_url_under_onnxruntime(self) -> None:
        """A URL recorded only for another backend cannot satisfy a pin."""
        self.write_record("openvino")
        self.assert_smoke_refusal("default_models.yaml", "onnxruntime")
        missing = self.records.pop()
        self.write_record()
        self.assert_smoke_refusal("model_dir", missing["model_dir"], "found none")

    def test_swapped_pins_and_files_disagree_with_the_package(self) -> None:
        """Even verified bytes must match the package digest at their own URL."""
        first, second = self.contents
        self.write_models({first: self.contents[second], second: self.contents[first]})
        self.assert_smoke_refusal(first, self.records[1]["SHA256"], self.records[0]["SHA256"])

    def test_missing_package_or_record_refuses_by_name(self) -> None:
        """The installed distribution must list and supply its model record."""
        from importlib.metadata import PackageNotFoundError

        self.record_path.unlink()
        self.assert_smoke_refusal(str(self.record))
        self.package.files = None
        self.assert_smoke_refusal(str(self.record))
        with self.smoke_environment(), mock_patch(
            "importlib.metadata.distribution", side_effect=PackageNotFoundError("rapidocr")
        ), self.assertRaisesRegex(SystemExit, "rapidocr"):
            exec(self.script, {})

    def test_parse_smoke_refuses_torch_without_cpu_build_or_with_cuda(self) -> None:
        for version, cuda_version, available in (
            (self.pins["torch"].removesuffix("+cpu"), None, False),
            (self.pins["torch"], "1000.0", False),
            (self.pins["torch"], None, True),
        ):
            with (
                self.subTest(version=version, cuda_version=cuda_version, available=available),
                mock_patch.object(self.torch, "__version__", version),
                mock_patch.object(self.torch_version, "cuda", cuda_version),
                mock_patch.object(self.torch_cuda, "is_available", return_value=available),
            ):
                self.assert_smoke_refusal("+cpu", "CUDA")

    def test_parse_smoke_names_missing_extra_and_different_versions(self) -> None:
        name = "fictitious-package"
        wanted = f"{name}=={self.pins[name]}"
        without_package = [dist for dist in self.distributions if dist.metadata["Name"] != "Fictitious_Package"]
        extra = SimpleNamespace(metadata={"Name": "Invented_Extra"}, version="1005.0.0")
        wrong = SimpleNamespace(metadata={"Name": "Fictitious_Package"}, version="1006.0.0")
        for distributions, missing, unexpected in (
            (without_package, [wanted], []),
            ([*self.distributions, extra], [], [f"invented-extra=={extra.version}"]),
            ([*without_package, wrong], [wanted], [f"{name}=={wrong.version}"]),
        ):
            with (
                self.subTest(missing=missing, extra=unexpected),
                mock_patch.object(self, "distributions", distributions),
            ):
                self.assert_smoke_refusal(f"missing={missing}", f"extra={unexpected}")

    def test_parse_smoke_refuses_malformed_requirement_lines(self) -> None:
        path = self.directory / "requirements.txt"
        contents = path.read_text()
        for line in (
            "fictitious-extra==1000.0.0",
            "fictitious-extra==1000.0.0 --hash=sha256:abc",
            "fictitious-extra>=1000.0.0 --hash=sha256:" + "a" * 64,
            "--fictitious-option",
        ):
            with self.subTest(line=line):
                path.write_text(contents + line + "\n")
                self.assert_smoke_refusal("invalid hashed requirement", path.name, line)

    def test_parse_smoke_names_an_unreadable_build_file_without_dockers_refusal_words(self) -> None:
        # The build tool reads "permission denied" on stderr as Docker's own refusal.
        with (
            self.smoke_environment(),
            mock_patch.object(Path, "read_text", side_effect=PermissionError(13, "Permission denied")),
            self.assertRaises(SystemExit) as caught,
        ):
            exec(self.script, {})
        self.assertIn(str(self.directory / "requirements.txt"), str(caught.exception))
        self.assertIn("PermissionError", str(caught.exception))
        self.assertNotIn("permission denied", str(caught.exception).lower())

    def test_parse_smoke_refuses_distributions_without_names(self) -> None:
        self.distributions.append(SimpleNamespace(metadata={}, version="1007.0.0"))
        self.assert_smoke_refusal("no Name metadata")

    def test_parse_smoke_refuses_repeated_normalized_installed_names(self) -> None:
        self.distributions.append(SimpleNamespace(metadata={"Name": "fictitious.package"}, version=self.pins["fictitious-package"]))
        self.assert_smoke_refusal("repeated installed distribution fictitious-package")

    def test_parse_smoke_refuses_repeated_requirement_names_across_files(self) -> None:
        first = self.directory / "requirements.txt"
        repeated = next(line for line in first.read_text().splitlines() if line.startswith("docling=="))
        second = self.directory / "requirements-torch.txt"
        second.write_text(second.read_text() + repeated + "\n")
        self.assert_smoke_refusal("repeated package docling", second.name)


PROXY = {
    "HTTP_PROXY": "http://user:s3cret@proxy.example:3128",
    "HTTPS_PROXY": "http://user:s3cret@proxy.example:3128",
    "NO_PROXY": "127.0.0.1,localhost",
}


class CacheOwnership(unittest.TestCase):
    """Cache attribution uses registry pulls and wholly owned ancestry."""

    def test_usage_preserves_record_fields_and_skips_blank_lines(self) -> None:
        records = parse_usage("\n \n" + USAGE_TEXT + "\n")
        source = [json.loads(line) for line in USAGE_TEXT.splitlines()]
        self.assertEqual(len(records), len(source))
        for record, item in zip(records, source, strict=True):
            with self.subTest(record=record.id):
                self.assertEqual(record.id, item["ID"])
                self.assertEqual(record.description, item["Description"])
                self.assertEqual(record.size, item["Size"])
                self.assertEqual(record.parents, tuple(item["Parents"] or ()))

    def test_null_parents_parse_as_no_parents(self) -> None:
        line = next(line for line in USAGE_TEXT.splitlines() if json.loads(line)["ID"] == "k" * 25)
        self.assertIsNone(json.loads(line)["Parents"])
        self.assertEqual(parse_usage(line), (CacheRecord("k" * 25, "", (), "10MB"),))

    def test_missing_parents_parse_as_no_parents(self) -> None:
        item = json.loads(USAGE_TEXT.splitlines()[0])
        del item["Parents"]
        self.assertEqual(parse_usage(json.dumps(item))[0].parents, ())

    def test_ownership_reaches_fixpoint_and_keeps_listing_order(self) -> None:
        records = parse_usage(USAGE_TEXT)
        self.assertEqual(owned_records(records, "pulled from 127.0.0.1:5000/"), OWNED_IDS)
        self.assertEqual(
            owned_records(tuple(reversed(records)), "pulled from 127.0.0.1:5000/"),
            tuple(reversed(OWNED_IDS)),
        )

    def test_foreign_parentless_anonymous_chains_and_mixed_parents_stay_unowned(self) -> None:
        records = parse_usage(USAGE_TEXT)
        owned = owned_records(records, "pulled from 127.0.0.1:5000/")
        for letter in "hijklmno":
            with self.subTest(record=letter):
                self.assertNotIn(letter * 25, owned)

    def test_filter_is_anchored_and_matches_only_owned_ids(self) -> None:
        value = prune_filter(OWNED_IDS)
        self.assertEqual(value, PRUNE_ARGV[-1])
        expression = re.compile(value.removeprefix("id="))
        for record in parse_usage(USAGE_TEXT):
            with self.subTest(record=record.id):
                self.assertEqual(expression.search(record.id) is not None, record.id in OWNED_IDS)
        self.assertIsNone(expression.search("z" + OWNED_IDS[0]))
        self.assertIsNone(expression.search(OWNED_IDS[0] + "z"))

    def test_empty_filter_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            prune_filter(())

    def test_malformed_usage_is_refused(self) -> None:
        for text in ("not json", "[]", "null", '{"Description": "fictitious"}'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_usage(text)


class ProxyPlans(unittest.TestCase):

    def test_proxy_reaches_the_build_by_environment_never_argv(self) -> None:
        result = load_image_lock_text(LOCK_TEXT)
        assert result.lock is not None
        pin = result.lock.images[0]
        assert isinstance(pin, BuiltImagePin)
        plan = build_plan(pin, RegistryTarget("http", "127.0.0.1:5000", ""), REPO, {}, PROXY)
        argv = " ".join(plan.build_argv)
        self.assertNotIn("s3cret", argv)
        self.assertIn("--build-arg HTTPS_PROXY --build-arg NO_PROXY", argv)
        self.assertEqual(plan.environment["HTTPS_PROXY"], PROXY["HTTPS_PROXY"])

    def test_docker_child_keeps_its_environment_plus_the_proxy(self) -> None:
        from tools.imagebuild.build import _child_env

        self.assertIsNone(_child_env({}))
        merged = _child_env(PROXY)
        assert merged is not None
        self.assertEqual(merged["HTTPS_PROXY"], PROXY["HTTPS_PROXY"])
        self.assertIn("PATH", merged)


class BuildTool(unittest.TestCase):
    def test_build_records_inputs_digest_over_build_files(self) -> None:
        pin = fictitious_pin()
        contents = BUILD_FILE_TEXT.encode("utf-8")
        digest = hashlib.sha256(contents).hexdigest()
        host = FakeHost(
            build_commands(file_digest=digest),
            files={**files(lock_text=LOCK_WITH_FILE), BUILD_FILE_PATH: BUILD_FILE_TEXT},
        )
        code, out, err = run_tool(host)
        self.assertEqual((code, err), (0, ""), out)
        recorded = fictitious_pin(host.files[LOCK_PATH])
        self.assertEqual(recorded.digest, PUSHED_DIGEST)
        self.assertEqual(recorded.build_files, pin.build_files)
        self.assertEqual(recorded.inputs_digest, compute_inputs_digest(
            pin.base_digest, pin.build_args, DOCKERFILE.encode("utf-8"), {BUILD_FILE: contents},
        ))
        self.assertNotEqual(recorded.inputs_digest, compute_inputs_digest(
            pin.base_digest, pin.build_args, DOCKERFILE.encode("utf-8"), {},
        ))

    def test_build_sequence_records_digest_and_regenerates_fixtures(self) -> None:
        host = FakeHost(build_commands(), files=files())
        code, out, err = run_tool(host)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("postgres: built — 127.0.0.1:5000/postgres@" + PUSHED_DIGEST, out)
        prune_row = f"postgres: pruned — {RECLAIMED} reclaimed from {len(OWNED_IDS)} of {len(OWNED_IDS)} records"
        self.assertIn(prune_row, out)
        self.assertLess(out.index(prune_row), out.index("postgres: built"))
        self.assertEqual(
            [call[0] for call in host.calls],
            [
                *build_commands().keys(),
                (sys.executable, "tests/regenerate_render_fixtures.py"),
            ],
        )
        self.assertEqual(host.calls[-1][2], REPO)
        for argv, _, _ in host.calls:
            if argv[:2] == ("docker", "build") or argv[:2] == ("docker", "buildx"):
                with self.subTest(argv=argv):
                    self.assertEqual(argv[argv.index("--builder") + 1], "default")
            if argv[:3] == ("docker", "buildx", "prune"):
                self.assertEqual(argv, PRUNE_ARGV)
        lock = load_image_lock_text(host.files[LOCK_PATH]).lock
        assert lock is not None
        pin = lock.images[0]
        assert isinstance(pin, BuiltImagePin)
        self.assertEqual(pin.digest, PUSHED_DIGEST)
        self.assertEqual(
            pin.inputs_digest,
            compute_inputs_digest(BASE_DIGEST, {"PGBACKREST_VERSION": VERSION}, DOCKERFILE.encode(), {}),
        )

    def test_prune_shortfall_reports_removed_and_named_counts(self) -> None:
        commands = build_commands()
        output = PRUNE_OUTPUT.replace(f"{OWNED_IDS[-1]}\ttrue\t1.5MB\t3 minutes ago\n", "")
        commands[PRUNE_ARGV] = done(PRUNE_ARGV, stdout=output)
        host = FakeHost(commands, files=files())
        code, out, err = run_tool(host)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(
            f"postgres: pruned — {RECLAIMED} reclaimed from {len(OWNED_IDS) - 1} of {len(OWNED_IDS)} records",
            out,
        )

    def test_prune_without_total_reports_unreported_size(self) -> None:
        commands = build_commands()
        commands[PRUNE_ARGV] = done(PRUNE_ARGV, stdout=PRUNE_OUTPUT.rsplit("Total:", 1)[0])
        host = FakeHost(commands, files=files())
        code, out, err = run_tool(host)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(
            f"postgres: pruned — unreported reclaimed from {len(OWNED_IDS)} of {len(OWNED_IDS)} records",
            out,
        )

    def test_no_owned_records_skips_prune_and_still_records_digest(self) -> None:
        commands = build_commands()
        usage = "\n".join(
            line for line in USAGE_TEXT.splitlines() if json.loads(line)["ID"] not in OWNED_IDS
        )
        commands[USAGE_ARGV] = done(USAGE_ARGV, stdout=usage)
        host = FakeHost(commands, files=files())
        code, out, err = run_tool(host)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("postgres: pruned — nothing to prune", out)
        self.assertEqual(
            [call[0] for call in host.calls],
            [*(argv for argv in commands if argv != PRUNE_ARGV),
             (sys.executable, "tests/regenerate_render_fixtures.py")],
        )
        lock = load_image_lock_text(host.files[LOCK_PATH]).lock
        assert lock is not None
        self.assertEqual(lock.images[0].digest, PUSHED_DIGEST)

    def test_cache_failure_still_records_digest_regenerates_fixtures_and_prints_built(self) -> None:
        cases = (
            (
                PRUNE_ARGV,
                done(PRUNE_ARGV, 1, stdout=PRUNE_OUTPUT, stderr="fictitious prune failure"),
                "Docker buildx prune failed: fictitious prune failure",
            ),
            (
                USAGE_ARGV,
                done(USAGE_ARGV, 1, stdout=USAGE_TEXT, stderr="fictitious usage failure"),
                "Docker buildx du failed: fictitious usage failure",
            ),
            (
                USAGE_ARGV,
                done(USAGE_ARGV, 127, stderr="fictitious unavailable buildx"),
                "Docker buildx du is not available",
            ),
            (
                USAGE_ARGV,
                done(USAGE_ARGV, 1, stderr="permission denied"),
                "Docker refused buildx du: permission denied",
            ),
            (
                USAGE_ARGV,
                done(USAGE_ARGV, stdout="not JSON"),
                "Docker buildx du returned invalid cache usage",
            ),
        )
        for failed_argv, failure, problem in cases:
            with self.subTest(problem=problem):
                commands = build_commands()
                commands[failed_argv] = failure
                host = FakeHost(commands, files=files())
                code, out, err = run_tool(host)
                self.assertEqual((code, err), (1, ""), out)
                self.assertIn(f"postgres: prune failed — {problem}", out)
                self.assertIn(
                    "Fix: Run sudo docker buildx prune --builder default --all --force --filter '",
                    out,
                )
                if failed_argv == PRUNE_ARGV:
                    self.assertIn(PRUNE_ARGV[-1], out)
                self.assertIn("by hand, then re-run image build --check", out)
                self.assertIn("postgres: built — 127.0.0.1:5000/postgres@" + PUSHED_DIGEST, out)
                self.assertLess(out.index("postgres: prune failed"), out.index("postgres: built"))
                expected_calls = [argv for argv in commands if failed_argv == PRUNE_ARGV or argv != PRUNE_ARGV]
                self.assertEqual(
                    [call[0] for call in host.calls],
                    [*expected_calls, (sys.executable, "tests/regenerate_render_fixtures.py")],
                )
                self.assertIn(LOCK_PATH, host.writes)
                lock = load_image_lock_text(host.files[LOCK_PATH]).lock
                assert lock is not None
                pin = lock.images[0]
                assert isinstance(pin, BuiltImagePin)
                self.assertEqual(pin.digest, PUSHED_DIGEST)
                self.assertEqual(
                    pin.inputs_digest,
                    compute_inputs_digest(BASE_DIGEST, {"PGBACKREST_VERSION": VERSION}, DOCKERFILE.encode(), {}),
                )

    def test_failed_smoke_does_not_push_or_write_lock(self) -> None:
        commands = build_commands(smoke=done(("docker", "run"), 1, stdout="wrong output"))
        host = FakeHost(commands, files=files())
        original = host.files[LOCK_PATH]
        code, out, err = run_tool(host)
        self.assertEqual((code, err), (1, ""))
        self.assertIn("wrong output", out)
        self.assertIn("the push did not happen", out)
        self.assertEqual(host.files[LOCK_PATH], original)
        self.assertNotIn(("docker", "push", "127.0.0.1:5000/postgres:18-gideon"), [call[0] for call in host.calls])
        self.assertFalse(any("buildx" in call[0] for call in host.calls))

    def test_failed_push_does_not_prune_or_write_lock(self) -> None:
        commands = build_commands()
        push = ("docker", "push", "127.0.0.1:5000/postgres:18-gideon")
        commands[push] = done(push, 1, stderr="fictitious registry failure")
        host = FakeHost(commands, files=files())
        code, out, err = run_tool(host)
        self.assertEqual((code, err), (1, ""))
        self.assertIn("Docker push failed", out)
        self.assertFalse(any("buildx" in call[0] for call in host.calls))
        self.assertEqual(host.writes, [])
        self.assertEqual(host.files[LOCK_PATH], LOCK_TEXT)

    def test_sudo_ownership_is_restored_for_lock_and_fixture_files(self) -> None:
        fixture = "/repo/tests/fixtures/render/example/compose.yaml"
        host = FakeHost(
            build_commands(),
            files={**files(), fixture: "fixture"},
            directories={"/repo/tests/fixtures/render", "/repo/tests/fixtures/render/example"},
        )
        code, _, err = run_tool(host, environ={"SUDO_UID": "123", "SUDO_GID": "456"})
        self.assertEqual((code, err), (0, ""))
        self.assertIn((LOCK_PATH, 123, 456), host.chowns)
        self.assertIn((fixture, 123, 456), host.chowns)


class CheckTool(unittest.TestCase):
    def check_commands(self, labels: Mapping[str, str] | None = None) -> dict[tuple[str, ...], subprocess.CompletedProcess[str]]:
        ref = f"127.0.0.1:5000/postgres@{BUILT_DIGEST}"
        expected_labels = postgres_labels() if labels is None else labels
        return {
            ("docker", "manifest", "inspect", "--insecure", ref): done(("docker", "manifest", "inspect")),
            ("docker", "pull", ref): done(("docker", "pull", ref)),
            ("docker", "image", "inspect", "--format", "{{json .Config.Labels}}", ref): done(("docker", "image", "inspect"), stdout=json.dumps(expected_labels)),
            ("docker", "run", "--rm", "--entrypoint", "pgbackrest", ref, "version"): done(("docker", "run"), stdout=f"pgBackRest {VERSION.split('-', 1)[0]}\n"),
        }

    def test_check_probes_pulls_compares_labels_and_smokes(self) -> None:
        host = FakeHost(self.check_commands(), files=files())
        code, out, err = run_tool(host, argv=["postgres", "--to", "127.0.0.1:5000", "--check"])
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("postgres: ok — 127.0.0.1:5000/postgres@", out)
        self.assertEqual([call[0] for call in host.calls], list(self.check_commands()))
        self.assertFalse(any("buildx" in call[0] for call in host.calls))

    def test_check_label_mismatch_names_the_label(self) -> None:
        host = FakeHost(
            self.check_commands({"org.opencontainers.image.base.name": "wrong"}),
            files=files(),
        )
        code, out, err = run_tool(host, argv=["postgres", "--to", "127.0.0.1:5000", "--check"])
        self.assertEqual((code, err), (1, ""))
        self.assertIn("label org.opencontainers.image.base.name", out)
        self.assertFalse(any("buildx" in call[0] for call in host.calls))

    def test_check_compares_build_file_labels_and_names_the_moved_digest(self) -> None:
        pin = fictitious_pin()
        contents = BUILD_FILE_TEXT.encode("utf-8")
        digest = hashlib.sha256(contents).hexdigest()
        commands = self.check_commands(postgres_labels(digest))
        host = FakeHost(commands, files={**files(lock_text=LOCK_WITH_FILE), BUILD_FILE_PATH: BUILD_FILE_TEXT})
        code, out, err = run_tool(host, argv=[pin.name, "--to", TARGET.authority, "--check"])
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"{pin.name}: ok", out)
        self.assertEqual([call[0] for call in host.calls], list(commands))

        moved = hashlib.sha256(contents + b"x").hexdigest()
        host = FakeHost(commands)
        checked = check(host, TARGET, pin, {BUILD_FILE: moved})
        self.assertFalse(checked.ok)
        self.assertIn(f"label gideon.build-file.{BUILD_FILE}", checked.problem)
        self.assertIn(digest, checked.problem)
        self.assertIn(moved, checked.problem)
        self.assertIn(f"python3 -m tools.imagebuild {pin.name} --to {TARGET.authority}", checked.fix)
        self.assertEqual([call[0] for call in host.calls], list(commands)[:-1])

    def test_check_refuses_missing_file_digest_before_any_docker_command(self) -> None:
        pin = fictitious_pin()
        host = FakeHost()
        checked = check(host, TARGET, pin, {})
        self.assertFalse(checked.ok)
        self.assertIn(BUILD_FILE, checked.problem)
        self.assertIn("digest", checked.problem)
        self.assertIn(f"python3 -m tools.imagebuild {pin.name} --to {TARGET.authority}", checked.fix)
        self.assertEqual(host.calls, [])


class Refusals(unittest.TestCase):
    def test_missing_build_file_refuses_before_build_or_check_probes(self) -> None:
        for options in ([], ["--check"]):
            with self.subTest(options=options):
                host = FakeHost(files=files(lock_text=LOCK_WITH_FILE))
                fetcher = FakeFetcher()
                code, out, err = run_tool(host, fetcher, ["postgres", "--to", TARGET.authority, *options])
                self.assertEqual((code, out), (1, ""))
                self.assertIn("build file is missing", err)
                self.assertIn(BUILD_FILE_PATH, err)
                self.assertIn(f"Fix: Add the build file {BUILD_FILE_PATH}", err)
                self.assertEqual(fetcher.calls, [])
                self.assertEqual(host.calls, [])
                self.assertEqual(host.writes, [])

    def test_egress_refusal_lists_unreachable_hosts(self) -> None:
        host = FakeHost(files=files())
        fetcher = FakeFetcher({"apt.postgresql.org", "deb.debian.org"})
        code, out, err = run_tool(host, fetcher)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("apt.postgresql.org", err)
        self.assertIn("deb.debian.org", err)
        self.assertIn("allow these hosts from the box, or set egress_proxy", err)
        self.assertEqual(host.calls, [])

    def test_docker_unavailable_and_permission_denied_are_stderr_refusals(self) -> None:
        for installed, prefix in COMMAND_PREFIXES.items():
            with self.subTest(installed=installed), mock_patch.object(report, "_installed_form", installed):
                cases = (
                    (127, "fictitious Docker unavailable", "Docker build is not available",
                     f"Run {prefix} host provision --only docker-engine, then re-run image build."),
                    (1, "permission denied while trying to connect",
                     "Docker refused build: permission denied while trying to connect",
                     "Run image build as a user with Docker access (the docker group, or sudo), then re-run it."),
                )
                for status, diagnostic, problem, fix in cases:
                    with self.subTest(status=status):
                        commands = build_commands()
                        first = next(iter(commands))
                        commands[first] = done(first, status, stderr=diagnostic)
                        host = FakeHost(commands, files=files())
                        code, out, err = run_tool(host)
                        self.assertEqual((code, out, err), (1, "", f"tools.imagebuild: {problem}. Fix: {fix}\n"))

    def test_dry_run_makes_no_network_or_docker_call_and_writes_nothing(self) -> None:
        host = FakeHost(files=files())
        fetcher = FakeFetcher()
        code, out, err = run_tool(host, fetcher, ["postgres", "--to", "127.0.0.1:5000", "--dry-run"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("postgres: would build — docker build", out)
        self.assertIn(
            "postgres: would prune — docker buildx du --builder default --format json, "
            "then docker buildx prune --builder default --all --force --filter "
            "id=^(<GIDEON's record ids>)$",
            out,
        )
        self.assertEqual(fetcher.calls, [])
        self.assertEqual(host.calls, [])
        self.assertEqual(host.writes, [])

    def test_mirrored_and_unknown_names_refuse(self) -> None:
        host = FakeHost(files=files(lock_text=MIRRORED_LOCK_TEXT))
        code, out, err = run_tool(host, argv=["postgres", "--to", "127.0.0.1:5000"])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("mirrored", err)
        host = FakeHost(files=files())
        code, out, err = run_tool(host, argv=["missing", "--to", "127.0.0.1:5000"])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("unknown image", err)


if __name__ == "__main__":
    unittest.main()
