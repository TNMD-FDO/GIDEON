"""Shared signed tags, worktree commits and stand-in tools for the acceptance wrapper tests."""

import errno
import fcntl
import hashlib
import io
import json
import os
import pwd
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from test_siblingtree import _TagFixture

from gideon.host import acceptancewrap as wrapper
from gideon.host import siblingtree
from gideon.host.steps import devwrappers

START = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
OLD_IMAGE = b"fictitious installed acceptance image"
TAG_IMAGE = b"fictitious signed acceptance image"
IMAGE_NAME = "example-cloud.img"
IMAGE_URL = f"https://example.invalid/build/{IMAGE_NAME}"
OLD_DIGEST = hashlib.sha256(OLD_IMAGE).hexdigest()
TAG_DIGEST = hashlib.sha256(TAG_IMAGE).hexdigest()
NAMES = ("01-example.txt", "02-provision-2.txt", "03-example-0.txt")
BOOT = "fictitious boot row"
TEARDOWN = "fictitious teardown entered"
SWEEP = "fictitious sweep ready"

# The child runs from the signed checkout, with no imports from the test tree.
HARNESS = r"""
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import threading

control = json.loads((BASE / "control.json").read_text())
out = Path(sys.argv[sys.argv.index("--out") + 1])
sweep = out.name.endswith("-sweep")
mode = control["sweep_mode"] if sweep else control["mode"]
signal.alarm(12)

source = Path(sys.argv[sys.argv.index("--source") + 1]) if "--source" in sys.argv else Path.cwd()

def git(*words):
    result = subprocess.run(["/usr/bin/git", "-C", str(source), "-c", "maintenance.auto=false", *words],
                            text=True, capture_output=True, check=False)
    if result.returncode:
        raise SystemExit(result.returncode)
    return result.stdout

lock = (BASE / "state/acceptance/lock").stat()
lock_fd = None
for name in os.listdir("/proc/self/fd"):
    try:
        info = os.fstat(int(name))
    except OSError:
        continue
    if (info.st_dev, info.st_ino) == (lock.st_dev, lock.st_ino):
        lock_fd = int(name)
        break
grandchild = False
if lock_fd is not None:
    probe = (
        "import os,sys\n"
        "try: info=os.fstat(int(sys.argv[1]))\n"
        "except OSError: raise SystemExit(0)\n"
        "raise SystemExit(int((info.st_dev,info.st_ino)==(int(sys.argv[2]),int(sys.argv[3]))))\n"
    )
    result = subprocess.run([sys.executable, "-c", probe, str(lock_fd), str(lock.st_dev), str(lock.st_ino)],
                            check=False)
    if result.returncode not in (0, 1):
        raise SystemExit(result.returncode)
    grandchild = result.returncode == 1

observation = {
    "pid": os.getpid(), "argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ),
    "lock": lock_fd is not None, "grandchild_lock": grandchild,
    "stdin": sys.stdin.read(), "refs": git("for-each-ref", "--format=%(refname)").splitlines(),
    "flags": [sys.dont_write_bytecode, sys.flags.no_user_site, sys.stdout.write_through],
    "initial_sigint": signal.getsignal(signal.SIGINT) == signal.default_int_handler,
    "image": hashlib.sha256(Path(control["image"]).read_bytes()).hexdigest(),
}
if "--source" in sys.argv:
    observation.update({
        "commits": git("rev-list", "--all").splitlines(),
        "bare": git("rev-parse", "--is-bare-repository").strip(),
    })
else:
    entries = {}
    for path in (Path.cwd(), *Path.cwd().rglob("*")):
        info = path.lstat()
        entries[str(path.relative_to(Path.cwd()))] = [
            info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode), stat.S_ISREG(info.st_mode), stat.S_ISDIR(info.st_mode),
        ]
    tracked = git("ls-files", "-z").split("\0")[:-1]
    observation.update({
        "remote": git("remote"), "head": Path(".git/HEAD").read_text().strip(),
        "tracked": tracked, "entries": entries,
        "tracked_contents": {name: hashlib.sha256(Path(name).read_bytes()).hexdigest() for name in tracked},
        "example": Path("example").read_text(),
    })
(BASE / "observations" / out.name).write_text(json.dumps(observation))

def interrupt(signum, frame):
    with (BASE / "interrupts").open("a") as stream:
        stream.write(out.name + "\n")
    if mode != "ignore":
        raise KeyboardInterrupt

def pause():
    while True:
        signal.pause()

def gate(name):
    with (BASE / name).open("rb") as stream:
        stream.read(1)

signal.signal(signal.SIGINT, interrupt)
if sweep:
    print("fictitious sweep ready")
    if mode == "gate":
        gate("sweep-gate")
    elif mode == "stall":
        pause()
    raise SystemExit(0)

for name in control["names"]:
    (out / name).write_text("fictitious transcript " + name)
if control.get("private"):
    (out / "console.log").write_text("fictitious private console")
    (out / "mail").mkdir()
    (out / "mail/message").write_text("fictitious private mail")
    (out / "outside.txt").write_text("fictitious unrelated output")
    (out / "04-link.txt").symlink_to(out / control["names"][0])
    with (out / "05-large.txt").open("wb") as stream:
        stream.truncate(control["oversized"])
    (out / "06-foreign.txt").write_text("fictitious foreign file")
    if "foreign_uid" in control:
        os.chown(out / "06-foreign.txt", control["foreign_uid"], -1)
if control.get("publication_failure"):
    (BASE / "state/acceptance-runs" / out.name / control["names"][0]).mkdir()

try:
    print("fictitious boot row")
    if mode in ("hold", "before-hold", "after-hold"):
        if mode == "before-hold":
            gate("main-gate")
        seconds = int(sys.argv[sys.argv.index("--hold") + 1])
        try:
            print(control["hold_start"] + " example-vm")
            threading.Event().wait(seconds)
        except KeyboardInterrupt:
            print(control["hold_end"] + " by caller")
        else:
            print(control["hold_end"] + " at the bound")
        if mode == "after-hold":
            gate("main-gate")
    elif mode == "teardown":
        try:
            pass
        finally:
            print("fictitious teardown entered")
            pause()
    elif mode in ("interrupt", "ignore"):
        pause()
    elif mode == "gate":
        gate("main-gate")
    else:
        os.write(1, b"fictitious last row: \xff")
except KeyboardInterrupt:
    print("fictitious interrupted teardown")
    raise SystemExit(9)
finally:
    (BASE / "observations" / (out.name + ".done")).touch()
raise SystemExit(control["code"])
"""

HOST_TOOL = """
import json
import os
import signal
import sys
from pathlib import Path
base = Path({base!r})
name = Path(sys.argv[0]).name
control = json.loads((base / "control.json").read_text())
if not control.get("skip_tool_log"):
    with (base / (name + "-calls")).open("a") as stream:
        stream.write(json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ)}}) + "\\n")
if name == "wget":
    destination = Path(sys.argv[sys.argv.index("-qO") + 1])
    if control.get("size_probe"):
        (base / "size-attempt").touch()
    destination.write_bytes((base / "fetch-image").read_bytes())
    if control.get("fetch_mode") == "stop":
        (base / "fetch-pid").write_text(str(os.getpid()))
        signal.pause()
    raise SystemExit(int(control.get("fetch_code", 0)))
print(control.get(name + "_output", ""), end="")
if control.get(name + "_mode") == "stall":
    signal.pause()
raise SystemExit(9 if control.get(name + "_mode") == "fail" else 0)
"""


def wait_for(predicate: Callable[[], bool], timeout: float = 8) -> None:
    deadline = time.monotonic() + timeout
    pause = threading.Event()
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("the fictitious child did not reach its rendezvous")
        pause.wait(0.01)


class _AcceptanceFixture(_TagFixture):
    def setUp(self) -> None:
        super().setUp()
        self.home = self.state / "acceptance"
        self.private = self.home / "out"
        self.published = self.state / "acceptance-runs"
        self.repository = self.home / "repository"
        self.lock = self.home / "lock"
        self.cache = self.home / "images"
        self.record_path = self.home / "image.json"
        self.image_dir = self.base / "libvirt-images"
        self.image_dir.mkdir(mode=0o755)
        self.image = self.image_dir / IMAGE_NAME
        self.image.write_bytes(OLD_IMAGE)
        self.aside = self.image_dir / (wrapper._IMAGE_ASIDE_PREFIX + IMAGE_NAME)
        self.temporary_image = self.image_dir / (wrapper._IMAGE_COPY_PREFIX + IMAGE_NAME)
        self.harness_root = self.base / "harness"
        self.harness_root.mkdir()
        self.site = self.base / "site.yaml"
        self.observations = self.base / "observations"
        self.observations.mkdir()
        self.control = self.base / "control.json"
        self.settings: dict[str, Any] = {"mode": "normal", "sweep_mode": "normal", "code": 0,
                                        "names": list(NAMES), "image": str(self.image)}
        self.configure()
        for name in ("main-gate", "sweep-gate"):
            os.mkfifo(self.base / name, 0o600)
        (self.base / "fetch-image").write_bytes(TAG_IMAGE)
        self.ss = self.base / "ss"
        self.wget, self.virsh, self.ufw = (self.base / name for name in ("wget", "virsh", "ufw"))
        for path in (self.wget, self.virsh, self.ufw, self.ss):
            path.write_text("#!/usr/bin/python3\n" + HOST_TOOL.format(base=str(self.base)))
            path.chmod(0o755)
        self.write_pin(self.release, OLD_DIGEST)
        self.write_pin(self.primary, TAG_DIGEST)
        entry = self.primary / "tools/acceptance/__main__.py"
        entry.parent.mkdir(parents=True)
        entry.write_text(f"from pathlib import Path\nBASE = Path({str(self.base)!r})\n" + HARNESS)
        self.primary_git("add", "host.lock", "tools/acceptance/__main__.py")
        self.primary_git("commit", "-qm", "fictitious harness")
        self.commit = self.primary_git("rev-parse", "HEAD").strip()
        self.sign(self.release_key)
        self.sequence = 0
        self.children: list[subprocess.Popen[bytes]] = []
        self.vectors: list[list[str]] = []
        self.addCleanup(self.reap_children)

    def configure(self, **values: Any) -> None:
        self.settings.update(values)
        self.control.write_text(json.dumps(self.settings))

    def write_pin(self, checkout: Path, digest: str) -> None:
        (checkout / "host.lock").write_text(json.dumps({"acceptance_vm_image": {"url": IMAGE_URL, "sha256": digest}}))

    def retag(self, document: object) -> None:
        self.primary_git("tag", "-d", self.tag)
        (self.primary / "host.lock").write_text(json.dumps(document))
        self.primary_git("add", "host.lock")
        self.primary_git("commit", "--allow-empty", "-qm", "fictitious pin change")
        self.commit = self.primary_git("rev-parse", "HEAD").strip()
        self.sign(self.release_key)

    def stamp(self, sequence: int) -> datetime:
        return START + timedelta(seconds=sequence)

    def run_id(self, *, next_run: bool = False, form: wrapper.AcceptanceForm = wrapper._ACCEPTANCE_FORMS[0]) -> str:
        stamp = self.stamp(self.sequence + int(next_run)).strftime("%Y%m%dT%H%M%SZ")
        return f"{self.tag}-{form.name}-{stamp}"

    def run_tool(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((argv, kwargs.copy()))
        self.assertIn(argv[0], ("/usr/bin/git", str(self.wget), str(self.virsh), str(self.ufw), str(self.ss)))
        if argv[0] == "/usr/bin/git" and os.getuid() != 0:
            for name in ("user", "group", "extra_groups"):
                kwargs.pop(name, None)
        return subprocess.run(argv, **kwargs)

    def launch_child(self, argv: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        self.vectors.append(argv)
        child = subprocess.Popen(argv, **kwargs)
        self.children.append(child)
        return child

    def reap_children(self) -> None:
        for child in self.children:
            if child.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=5)
            if child.stdout is not None:
                child.stdout.close()

    def options(self) -> dict[str, Any]:
        return {
            "release_copy": self.release, "state_home": self.state, "walk_root": self.base, "root": self.root,
            "getcwd": lambda: str(self.primary), "environ": {"SUDO_UID": str(self.caller.uid)},
            "getpwuid": lambda uid: pwd.struct_passwd((self.caller.name, "x", uid, self.caller.gid, "", str(self.caller.home), "/bin/sh")),
            "run": self.run_tool, "popen": self.launch_child, "now": lambda: self.stamp(self.sequence),
            "image_dir": self.image_dir, "site_path": self.site, "wget": self.wget, "virsh": self.virsh, "ufw": self.ufw,
            "harness_root": self.harness_root, "python": Path(sys.executable),
            "fetch_timeout": 8, "teardown_timeout": 2, "sweep_timeout": 3, "read_timeout": 2,
        }

    def call_wrapper(self, *words: str, output: TextIO | None = None, **overrides: Any) -> tuple[int, str, str]:
        self.sequence += 1
        options = self.options()
        options.update(overrides)
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout if output is None else output), redirect_stderr(stderr):
            code = wrapper.acceptance(words, **options)
        return code, stdout.getvalue(), stderr.getvalue()

    def rows(self, run_id: str) -> str:
        path = self.published / run_id / "rows.txt"
        return path.read_text() if path.exists() else ""

    def observed(self, run_id: str) -> dict[str, Any]:
        return json.loads((self.observations / run_id).read_text())

    def release_gate(self, name: str) -> None:
        fd = None

        def connected() -> bool:
            nonlocal fd
            try:
                fd = os.open(self.base / name, os.O_WRONLY | os.O_NONBLOCK)
            except OSError as exc:
                if exc.errno != errno.ENXIO:
                    raise
                return False
            return True

        wait_for(connected)
        assert fd is not None
        try:
            os.write(fd, b"x")
        finally:
            os.close(fd)

    def during_run(self, action: Callable[[], None], *words: str, ignored_int: bool = False,
                   **overrides: Any) -> tuple[int, str, str]:
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                action()
            except BaseException as exc:  # noqa: BLE001  # report worker failures on the test thread
                errors.append(exc)

        # Even a failing rendezvous must never send a default-action signal to pytest.
        def unexpected_signal(signum: int, frame: object) -> None:
            errors.append(AssertionError(f"signal {signum} reached the test outside the wrapper"))

        previous = {sig: signal.signal(sig, unexpected_signal)
                    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
        if ignored_int:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        expected = {sig: signal.getsignal(sig) for sig in previous}
        thread = threading.Thread(target=worker)
        thread.start()
        try:
            result = self.call_wrapper(*words, **overrides)
            for sig, handler in expected.items():
                self.assertEqual(signal.getsignal(sig), handler)
        finally:
            thread.join(10)
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        self.assertFalse(thread.is_alive())
        if errors:
            raise errors[0]
        return result

    def assert_closed(self, *, image: bytes = OLD_IMAGE) -> None:
        self.assertEqual(self.image.read_bytes(), image)
        self.assertFalse(self.record_path.exists())
        self.assertFalse(self.aside.exists())
        self.assertFalse(self.temporary_image.exists())
        self.assert_repository_closed()

    def assert_repository_closed(self) -> None:
        self.assertFalse(self.repository.exists())
        staging = self.home / siblingtree.STAGING_HOME.name
        self.assertFalse(staging.exists() and list(staging.iterdir()))
        self.assertEqual(self.lock.read_bytes(), b"")
        with self.lock.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertTrue(all(child.poll() is not None for child in self.children))

    def built_process(
        self, *words: str, env: dict[str, str] | None = None, stdin: BinaryIO | None = None,
    ) -> subprocess.Popen[str]:
        self.sequence += 1
        spec = next(spec for spec in devwrappers.WRAPPERS if spec.grammar == "acceptance")
        text = devwrappers.wrapper_text(spec)
        closing = "raise SystemExit(acceptance(sys.argv[1:]))\n"
        self.assertTrue(text.endswith(closing))
        # Keep the installed program intact, supplying the private host seams at its closing call.
        launcher = f"""
def fixture_run(argv, **kwargs):
    if os.getuid() != 0 and argv[0] == "/usr/bin/git":
        for name in ("user", "group", "extra_groups"):
            kwargs.pop(name, None)
    return subprocess.run(argv, **kwargs)
raise SystemExit(acceptance(sys.argv[1:], release_copy=Path({str(self.release)!r}),
    state_home=Path({str(self.state)!r}), walk_root=Path({str(self.base)!r}),
    root=Caller({self.root.uid}, {self.root.gid}, {self.root.name!r}, Path({str(self.root.home)!r})),
    getcwd=lambda: {str(self.primary)!r}, environ={{"SUDO_UID": {str(self.caller.uid)!r}}},
    getpwuid=lambda uid: pwd.struct_passwd(({self.caller.name!r}, "x", uid, {self.caller.gid},
                                         "", {str(self.caller.home)!r}, "/bin/sh")),
    ss=Path({str(self.ss)!r}), run=fixture_run, now=lambda: datetime.fromisoformat({self.stamp(self.sequence).isoformat()!r}),
    image_dir=Path({str(self.image_dir)!r}), site_path=Path({str(self.site)!r}),
    wget=Path({str(self.wget)!r}), virsh=Path({str(self.virsh)!r}), ufw=Path({str(self.ufw)!r}),
    harness_root=Path({str(self.harness_root)!r}), python=Path({sys.executable!r}),
    fetch_timeout=8, teardown_timeout=2, sweep_timeout=3, read_timeout=2))
"""
        script = self.base / "gideon-dev-acceptance"
        script.write_text(text.removesuffix(closing) + launcher)
        process = subprocess.Popen([sys.executable, "-I", str(script), *words], cwd=self.primary, env=env, stdin=stdin,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)

        def cleanup() -> None:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
            process.wait(timeout=5)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()

        self.addCleanup(cleanup)
        return process


class _WorktreeFixture(_AcceptanceFixture):
    """The installed copy drives a parentless snapshot from a registered worktree."""

    def setUp(self) -> None:
        super().setUp()
        self.current = self.base / "current"
        self.current.symlink_to(self.release, target_is_directory=True)
        entry = self.release / "tools/acceptance/__main__.py"
        entry.parent.mkdir(parents=True)
        entry.write_bytes((self.primary / "tools/acceptance/__main__.py").read_bytes())
        self.configure(mode="hold", hold_start=wrapper.HOLD_START, hold_end=wrapper.HOLD_END)
        self.bundle_directories: list[Path] = []
        self.mark = self.home / "release"
        self.ref_name = "example-1"
        self.ref = f"refs/worktree/{self.ref_name}"
        self.words = ("--worktree", str(self.worktree), "--ref", self.ref_name)
        self.key = self.foreign_key.with_suffix(".pub").read_text().split()[1]
        self.comment = "comment-only-for-this-session"
        self.public_key = f"ssh-ed25519 {self.key} {self.comment}\n".encode()
        product = self.worktree / "gideon/__main__.py"
        product.parent.mkdir(exist_ok=True)
        product.write_text("print('fictitious product')\n")
        self.tree_git("read-tree", "--empty")
        self.tree_git("add", "gideon/__main__.py")
        self.tree = self.tree_git("write-tree")
        self.snapshot = self.commit_tree(self.tree)
        self.point_at(self.snapshot)

    def run_tool(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["bundle", "create"]:
            self.bundle_directories.append(Path(kwargs["cwd"]).resolve(strict=True))
        return super().run_tool(argv, **kwargs)

    def leave_mark(self, run_id: str) -> None:
        fd = os.open(self.mark, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(run_id + "\n")

    def tree_git(self, *words: str) -> str:
        return self.primary_git("-C", str(self.worktree), "-c", f"safe.directory={self.worktree}", *words).strip()

    def point_at(self, oid: str) -> None:
        self.tree_git("update-ref", self.ref, oid)
        self.hand_back_primary()

    def commit_tree(self, tree: str, *, parent: str | None = None) -> str:
        parents = ("-p", parent) if parent else ()
        return self.tree_git("commit-tree", tree, *parents, "-m", "fictitious session")

    def unsafe_commit(self, kind: str) -> str:
        if kind == "parent":
            return self.commit_tree(self.tree, parent=self.snapshot)
        if kind == "tag":
            return self.primary_git("rev-parse", f"refs/tags/{self.tag}").strip()
        if kind == "missing":
            return self.commit_tree(self.primary_git("rev-parse", "HEAD^{tree}").strip())
        if kind == "link":
            (self.worktree / "link").symlink_to("gideon/__main__.py")
            self.tree_git("add", "link")
        elif kind == "gitlink":
            self.tree_git("update-index", "--add", "--cacheinfo", f"160000,{self.snapshot},nested")
        elif kind == ".git":
            # The normal index refuses this name. Build the raw tree directly.
            blob = self.tree_git("rev-parse", f"{self.snapshot}:gideon/__main__.py")
            tree = self.tree_git("rev-parse", f"{self.snapshot}:gideon")
            listing = f"100644 blob {blob}\t.git\n040000 tree {tree}\tgideon\n"
            result = subprocess.run(
                ["git", "-c", f"safe.directory={self.worktree}", "mktree"], cwd=self.worktree,
                text=True, input=listing, capture_output=True, check=False, timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return self.commit_tree(result.stdout.strip())
        else:
            raise AssertionError(kind)
        return self.commit_tree(self.tree_git("write-tree"))

    def worktree_id(self, *, next_run: bool = False) -> str:
        stamp = self.stamp(self.sequence + int(next_run)).strftime("%Y%m%dT%H%M%SZ")
        return f"{self.worktree.name}-worktree-{stamp}"

    def options(self) -> dict[str, Any]:
        return {**super().options(), "stdin": io.BytesIO(self.public_key), "release_copy": self.current, "ss": self.ss}
