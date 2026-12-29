"""Run the acceptance wrapper over signed fictitious releases and private host tools."""

import ast
import base64
import fcntl
import hashlib
import io
import json
import os
import pwd
import shutil
import signal
import stat
import subprocess
import sys
import unittest
from collections.abc import Callable
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from acceptancewrap_harness import (
    BOOT,
    IMAGE_NAME,
    IMAGE_URL,
    NAMES,
    OLD_DIGEST,
    OLD_IMAGE,
    START,
    SWEEP,
    TAG_DIGEST,
    TAG_IMAGE,
    TEARDOWN,
    _AcceptanceFixture,
    _WorktreeFixture,
    wait_for,
)

from gideon.host import acceptancewrap as wrapper
from gideon.host import siblingtree
from gideon.host.lock import load_host_lock
from gideon.host.report import StageResult, stage_line
from gideon.host.steps.services import acceptance_image_path
from tools.acceptance import context, hold, run, services
from tools.exportboundary import absent_from_export

ROOT = Path(__file__).resolve().parent.parent


class Refusals(_AcceptanceFixture):
    def test_bad_arguments_and_caller_leave_nothing(self) -> None:
        tag = self.tag
        cases = ((), ("main",), (self.commit,), (str(self.primary),), ("v9875.01.0",),
                 ("v9875.1.0\n",), (tag, "--out", "/example"), (tag, "--name", "example"),
                 (tag, "--keep"), (tag, "--dry-run"), (tag, "--synthetic-site"),
                 (tag, "--unknown"), (tag, "extra"),
                 (tag, "--cotenant", "beside"), (tag, "--pair"), (tag, "--pair=before"),
                 (tag, "--full-restore", "--pair", "before"), (tag, "--full-restore", "--full-restore"),
                 (tag, "--cotenant", "before", "--cotenant", "after"),
                 (tag, "--until"), (tag, "--until", "Bad"), (tag, "--until", "a" * 41),
                 (tag, "--until", "abc\n"), (tag, "--until", "boot", "--until", "boot"),
                 (tag, "--transcribe-tag", "v9875.1.0"),
                 (tag, "--pair", "after", "--transcribe-tag", "v9875.1.0-rc.1"),
                 (tag, "--pair", "after", "--transcribe-tag", "v9875.1.0", "--transcribe-tag", "v9875.1.0"))
        for words in cases:
            with self.subTest(words=words):
                self.nothing_run(words, "grammar")
        for environment in ({}, {"SUDO_UID": "0"}, {"SUDO_UID": "bad"}, {"SUDO_UID": "-1"}):
            self.nothing_run((tag,), "sudo account", environ=environment)
        self.nothing_run((tag,), "caller is not root", geteuid=lambda: self.root.uid + 1)
        def missing_account(uid: int) -> pwd.struct_passwd:
            raise KeyError(uid)
        self.nothing_run((tag,), "sudo account", getpwuid=missing_account)

    def nothing_run(self, words: tuple[str, ...], problem: str, **options: Any) -> None:
        code, out, err = self.call_wrapper(*words, **options)
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn(problem, err)
        self.assertIn(" Fix: ", err)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.calls, [])
        self.assertEqual(self.children, [])

    def test_path_refusals(self) -> None:
        link = self.base / "link"
        link.symlink_to(self.primary, target_is_directory=True)
        for path, problem in (("relative", "path"), (str(link), "without following links")):
            self.nothing_run((self.tag,), problem, getcwd=lambda path=path: path)
        original = stat.S_IMODE(self.primary.stat().st_mode)
        try:
            self.primary.chmod(0o777)
            self.nothing_run((self.tag,), "permissions", getcwd=lambda: str(self.primary))
        finally:
            self.primary.chmod(original)
        inode = self.primary.stat().st_ino
        real_fstat = os.fstat

        def foreign(fd: int) -> os.stat_result:
            info = real_fstat(fd)
            if info.st_ino == inode:
                fields = list(info)
                fields[4] = max(self.root.uid, self.caller.uid) + 100
                return os.stat_result(fields)
            return info

        with patch.object(wrapper.os, "fstat", side_effect=foreign):
            self.nothing_run((self.tag,), "ownership")

    def test_unsigned_lightweight_and_alias_tags(self) -> None:
        alias = "v9876.0.0"
        self.primary_git("update-ref", f"refs/tags/{alias}", f"refs/tags/{self.tag}")
        self.hand_back_primary()
        self.refuse_tag(alias, "tag name")
        self.primary_git("tag", "-d", self.tag)
        for words, problem in ((("-a", "-m", "fictitious unsigned"), "signature"), ((), "annotated tag")):
            self.primary_git("tag", *words, self.tag, self.commit)
            self.hand_back_primary()
            self.refuse_tag(self.tag, problem)
            self.primary_git("tag", "-d", self.tag)

    def refuse_tag(self, tag: str, problem: str) -> None:
        code, _out, err = self.call_wrapper(tag)
        self.assertEqual(code, 2, err)
        self.assertIn(problem, err)
        self.assert_repository_closed()
        self.assertEqual(self.children, [])
        self.assertFalse(list(self.private.iterdir()))
        self.assertFalse(list(self.published.iterdir()))


class WorktreeRefusals(_WorktreeFixture):
    """Rejected inputs leave no checkout, child, published run or locked descriptor."""

    def refuse(self, words: tuple[str, ...], problem: str, **options: Any) -> None:
        code, out, err = self.call_wrapper(*words, **options)
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn(problem, err)
        self.assertIn(" Fix: ", err)
        self.assertEqual(self.children, [])
        self.assertFalse(self.repository.exists())
        for home in (self.private, self.published):
            if home.exists():
                self.assertEqual(list(home.iterdir()), [])
        if self.lock.exists():
            self.assert_repository_closed()

    def test_only_ordered_worktree_and_release_words_reach_the_caller_check(self) -> None:
        path, ref = self.words[:2], self.words[2:]
        until = ("--until", "boot")
        release = ("--release", self.worktree_id(next_run=True))
        cases = [
            path, ref, path + ("--ref",), path + path, ref + path, until + self.words, path + until + ref,
            ref + until + path, until + ref + path, ref + path + until,
            ("--worktree",), ("--ref",), ("--ref", self.ref_name, "--worktree"),
            self.words + until + until, self.words + ref, self.words + path, self.words + ("--until",),
            self.words + ("--until", ""), self.words + ("--until", "Boot"), self.words + ("extra",),
            (self.tag, *self.words), (*self.words, self.tag), (*self.words, *release),
            ("--worktree", str(self.worktree.with_name("s" * (wrapper.MAX_SLUG_LENGTH + 1))), *ref),
            ("--release",), ("--release", ""), ("--release", self.run_id()), ("--release", "bad"),
            (self.tag, *release), (*release, self.tag), (*release, *release), (*release, *self.words), (*release, *until), (*release, "extra"),
            ("--release", "example-worktree-20300231T120000Z"),
        ]
        for name in ("", "a/b", "refs/heads/example", "refs/tags/example", "..", "a..b", "Example", "-start", "x" * 41, "a_b"):
            cases.append((*path, "--ref", name))
        for stage in run.STAGE_IDENTIFIERS[:run.STAGE_IDENTIFIERS.index("boot")]:
            cases.append((*self.words, "--until", stage))
        extras = [form.words for form in wrapper._ACCEPTANCE_FORMS if form.words]
        extras.extend([("--transcribe-tag", self.tag), ("--synthetic-site",), ("--out", "/example"), ("--hold", "10"),
                       ("--session-key", "example"), ("--source", "/example"),
                       ("--name", "example"), ("--keep",), ("--dry-run",), ("--unknown",)])
        for extra in extras:
            cases.extend((self.words + extra, release + extra))
        for words in cases:
            with self.subTest(words=words):
                self.refuse(words, "grammar")
        for value in ("", "relative"):
            self.refuse(("--worktree", value, *ref), "path")
        self.assertFalse(self.state.exists())
        self.assertEqual(self.calls, [])

    def test_public_key_is_one_bounded_redirected_ed25519_line(self) -> None:
        class Terminal(io.BytesIO):
            def isatty(self) -> bool:
                return True

        field = self.key.encode()
        wire = base64.b64decode(field)
        inputs = (
            io.BytesIO(), Terminal(self.public_key), io.BytesIO(self.public_key * 2),
            io.BytesIO(self.public_key + b"\n"), io.BytesIO(field), io.BytesIO(b"ssh-ed25519\n"),
            io.BytesIO(self.public_key.replace(field, field + b"X")),
            io.BytesIO(self.public_key.replace(field, field[:-1] + b"=")),
            io.BytesIO(self.public_key.replace(b"ssh-ed25519", b"ssh-rsa")),
            io.BytesIO(self.public_key.replace(field, field[:-1])),
            io.BytesIO(self.public_key.replace(field, b"!" + field[1:])),
            io.BytesIO(self.public_key.replace(field, base64.b64encode(wire.replace(b"ed25519", b"example")))),
            io.BytesIO(self.public_key.replace(field, base64.b64encode(wire[:18] + b"\x1f" + wire[19:]))),
            io.BytesIO(self.public_key.rstrip() + b"x" * wrapper.MAX_KEY_BYTES),
        )
        for index, stream in enumerate(inputs):
            with self.subTest(index=index):
                self.refuse(self.words, "public key", stdin=stream)
                self.assertLessEqual(stream.tell(), wrapper.MAX_KEY_BYTES + 1)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.calls, [])

    def test_only_the_callers_registered_worktree_is_opened(self) -> None:
        other = self.worktree.with_name("not-registered")
        other.mkdir()
        self.hand_back_primary()
        link = self.worktree.with_name("example-link")
        link.symlink_to(self.worktree)
        for path, problem in ((self.primary, "outside"), (other, "registered"), (link, "links")):
            with self.subTest(path=path):
                self.refuse(("--worktree", str(path), *self.words[2:]), problem)
        inode = self.worktree.stat().st_ino
        actual = os.fstat

        def foreign(fd: int) -> os.stat_result:
            info = actual(fd)
            if info.st_ino != inode:
                return info
            fields = list(info)
            fields[4] = max(self.root.uid, self.caller.uid) + 1
            return os.stat_result(fields)

        with patch.object(wrapper.os, "fstat", side_effect=foreign):
            self.refuse(self.words, "ownership")
        self.assertFalse(self.state.exists())

    def test_branch_tag_and_primary_ref_do_not_supply_a_worktree_ref(self) -> None:
        self.primary_git("branch", "branch-only", self.snapshot)
        self.primary_git("tag", "tag-only", self.snapshot)
        self.primary_git("update-ref", "refs/worktree/primary-only", self.snapshot)
        self.hand_back_primary()
        for name in ("branch-only", "tag-only", "primary-only"):
            with self.subTest(name=name):
                self.refuse((*self.words[:3], name), "bundle")

    def test_two_heads_and_overlarge_bundle_stop_before_fetch(self) -> None:
        second = "refs/worktree/extra"
        self.tree_git("update-ref", second, self.snapshot)
        self.hand_back_primary()

        def two_heads(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if argv[1:3] == ["bundle", "create"]:
                argv = [*argv, second]
            return self.run_tool(argv, **kwargs)

        self.refuse(self.words, "one head", run=two_heads)
        self.refuse(self.words, "bundle", max_bundle_bytes=32)
        self.assertFalse(any("fetch" in argv for argv, _ in self.calls))

    def test_only_a_direct_parentless_product_commit_of_regular_files_can_pass(self) -> None:
        for kind, problem in (("tag", "commit"), ("parent", "parent"), ("missing", "entrypoint"),
                              ("link", "unsafe"), ("gitlink", "unsafe"), (".git", "worktree")):
            with self.subTest(kind=kind):
                self.tree_git("read-tree", self.tree)
                self.point_at(self.unsafe_commit(kind))
                self.refuse(self.words, problem)


class _RowObserver(io.StringIO):
    """Let a second invocation act on a row before the relay polls again."""

    def __init__(self, observe: Callable[[str], None]):
        super().__init__()
        self.observe = observe

    def write(self, text: str) -> int:
        self.observe(text)
        return super().write(text)


class WorktreeRuns(_WorktreeFixture):
    """The installed harness receives only a checked snapshot and fixed worktree words."""

    def release_run(self, run_id: str, *, expected: int = 0) -> str:
        code, out, err = self.call_wrapper("--release", run_id)
        self.assertEqual(code, expected, out + err)
        if expected:
            self.assertEqual(out, "")
            self.assertIn(" Fix: ", err)
            self.assertIn(run_id, err)
            return err
        self.assertEqual(err, "")
        self.assertEqual(len(out.splitlines()), 1)
        self.assertIn(run_id, out)
        return out

    def assert_end(self, run_id: str, out: str, outcome: str, *, sink: str = "absent", directory: str = "absent") -> None:
        line = (f"{outcome}: VM absent, run directory absent, firewall rule absent, "
                f"sink listener {sink}, directory listener {directory}")
        self.assertEqual(out.splitlines()[-1], line)
        self.assertIn(SWEEP, self.rows(run_id))
        self.assertTrue((self.private / (run_id + "-sweep")).is_dir())
        sweep = self.observed(run_id + "-sweep")
        self.assertEqual(sweep["cwd"], str(self.current.resolve(strict=True)))
        self.assertEqual(sweep["argv"], [
            self.snapshot, "--synthetic-site", "--source", str(self.repository),
            "--until", "preconditions", "--out", str(self.private / (run_id + "-sweep")),
        ])
        calls = [kwargs for argv, kwargs in self.calls if argv[0] == str(self.ss)]
        self.assertEqual(len(calls), 1)
        self.assertGreater(calls[0]["timeout"], 0)
        self.assertEqual(json.loads((self.base / "ss-calls").read_text())["argv"], ["-Hltn"])
        self.assertFalse(self.mark.exists())
        self.assert_closed()

    def test_installed_harness_and_pin_drive_only_the_one_bare_snapshot(self) -> None:
        self.configure(code=7)
        code, out, err = self.call_wrapper(*self.words, "--until", "boot", hold_seconds=1)
        self.assertEqual((code, err), (7, ""), out)
        run_id = self.worktree_id()
        self.assertIn(f"run: {run_id},", out)
        self.assertIn("installed release's pin", out)
        self.assertNotIn(self.key, out + err)
        observation = self.observed(run_id)
        self.assertEqual(observation["cwd"], str(self.release))
        self.assertEqual(self.bundle_directories, [self.worktree])
        bundles = [(argv, options) for argv, options in self.calls if argv[1:3] == ["bundle", "create"]]
        self.assertEqual(len(bundles), 1)
        argv, options = bundles[0]
        self.assertEqual(argv[3:], ["-", self.ref])
        self.assertEqual(options["user"], self.caller.uid)
        self.assertEqual(options["group"], self.caller.gid)
        self.assertEqual(options["extra_groups"], ())
        # From git 2.56 a fetch's detached maintenance outlives it in the repository the wrapper then walks.
        roots = [kwargs["env"] for argv, kwargs in self.calls if argv[0] == "/usr/bin/git" and "user" not in kwargs]
        self.assertTrue(any("fetch" in argv for argv, kwargs in self.calls if "user" not in kwargs))
        for env in roots:
            self.assertEqual({key: env.get(key) for key in ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0")},
                             {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "maintenance.auto", "GIT_CONFIG_VALUE_0": "false"})
        self.assertTrue(observation["lock"])
        self.assertFalse(observation["grandchild_lock"])
        self.assertEqual(observation["bare"], "true")
        self.assertEqual(observation["refs"], ["refs/heads/main"])
        self.assertEqual(observation["commits"], [self.snapshot])
        self.assertEqual(observation["image"], OLD_DIGEST)
        self.assertEqual(observation["stdin"], "")
        self.assertEqual(observation["env"], wrapper.CHILD_ENV)
        self.assertEqual(observation["argv"], [
            self.snapshot, "--synthetic-site", "--source", str(self.repository), "--session-key", self.key,
            "--hold", "1", "--until", "boot", "--out", str(self.private / run_id),
        ])
        self.assertEqual(len(self.vectors), 2)
        for argv in self.vectors:
            self.assertEqual(argv[:6], [sys.executable, "-B", "-s", "-u", "-m", "tools.acceptance"])
            self.assertNotIn(self.comment, " ".join(argv))
        self.assertNotIn(self.comment, out + err)
        for path in self.base.rglob("*"):
            if path.is_file() and not path.is_symlink():
                self.assertNotIn(self.comment.encode(), path.read_bytes(), str(path))
        self.assertIn(wrapper.HOLD_END + " at the bound", out)
        self.assertLess(out.index(wrapper.HOLD_END), out.index(SWEEP))
        self.assertFalse((self.base / "interrupts").exists())
        self.assert_end(run_id, out, "expired")

    def test_failure_before_the_hold_skips_the_sweep_and_clears_a_stale_request(self) -> None:
        self.home.mkdir(parents=True, mode=0o700)
        self.state.chmod(0o755)
        self.leave_mark(self.worktree_id(next_run=True))
        self.configure(mode="normal", code=8)
        code, out, err = self.call_wrapper(*self.words)
        self.assertEqual((code, err), (8, ""), out)
        self.assertFalse(self.mark.exists())
        self.assertNotIn(wrapper.HOLD_START, out)
        self.assertNotIn(SWEEP, out)
        self.assertEqual(len(self.children), 1)
        self.assertFalse((self.base / "ss-calls").exists())
        self.assert_closed()

    def test_tag_lock_record_and_release_miss_name_the_tag(self) -> None:
        self.configure(mode="gate")
        run_id = self.run_id(next_run=True)
        request = self.worktree_id(next_run=True)

        def check() -> None:
            wait_for(lambda: BOOT in self.rows(run_id))
            try:
                stamp = run_id.rsplit("-", 1)[1]
                self.assertEqual(self.lock.read_text(), f"{self.tag} install {stamp} {run_id}\n")
                self.assertIn(run_id, self.release_run(request, expected=1))
                busy, _, detail = self.call_wrapper(*self.words)
                self.assertEqual(busy, 1)
                self.assertIn(f"Tag {self.tag},", detail)
                self.assertIn(run_id, detail)
                self.assertFalse(self.mark.exists())
            finally:
                self.release_gate("main-gate")

        code, out, err = self.during_run(check, self.tag)
        self.assertEqual((code, err), (0, ""), out)
        self.assertFalse((self.base / "ss-calls").exists())
        self.assert_closed()

    def test_release_before_during_and_after_the_window(self) -> None:
        run_id = self.worktree_id(next_run=True)
        other = run_id.replace(self.worktree.name, "another-session")
        self.release_run(run_id, expected=1)
        self.assertFalse(self.home.exists())
        run_id = self.worktree_id(next_run=True)
        self.configure(mode="before-hold")
        stamp = run_id.rsplit("-", 1)[1]
        record = f"{self.worktree.name} worktree {stamp} {run_id}"

        def request() -> None:
            wait_for(lambda: BOOT in self.rows(run_id))
            try:
                self.assertEqual(self.lock.read_text(), record + "\n")
                self.assertIn(run_id, self.release_run(run_id, expected=1))
            finally:
                self.release_gate("main-gate")
            wait_for(lambda: wrapper.HOLD_START in self.rows(run_id))
            self.assertEqual(self.lock.read_text(), record + " held\n")
            self.assertIn(run_id, self.release_run(other, expected=1))
            busy, _, detail = self.call_wrapper(self.tag)
            self.assertEqual(busy, 1)
            self.assertIn(f"Worktree {self.worktree.name},", detail)
            self.assertIn(run_id, detail)
            self.assertFalse(self.mark.exists())
            self.leave_mark(other)
            wait_for(lambda: not self.mark.exists())
            self.assertIn("asked", self.release_run(run_id))

        code, out, err = self.during_run(request, *self.words)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(wrapper.HOLD_END + " by caller", self.rows(run_id))
        self.assertEqual((self.base / "interrupts").read_text().splitlines(), [run_id])
        self.assert_end(run_id, out, "released")
        self.release_run(run_id, expected=1)
        self.assertFalse(self.mark.exists())

    def test_release_refuses_a_standing_request_for_another_run(self) -> None:
        run_id = self.worktree_id(next_run=True)
        other = run_id.replace(self.worktree.name, "another-session")

        def request(row: str) -> None:
            if row.startswith(wrapper.HOLD_START):
                self.leave_mark(other)
                self.assertIn("another release request", self.release_run(run_id, expected=1))
                self.assertEqual(self.mark.read_text(), other + "\n")

        output = _RowObserver(request)
        code, _, err = self.call_wrapper(*self.words, output=output, hold_seconds=1)
        self.assertEqual((code, err), (0, ""), output.getvalue())
        self.assert_end(run_id, output.getvalue(), "expired")

    def test_release_publishes_a_whole_mark_and_run_start_clears_abandoned_temporaries(self) -> None:
        run_id = self.worktree_id(next_run=True)
        self.home.mkdir(parents=True, mode=0o700)
        self.state.chmod(0o755)
        abandoned = self.home / ".release-abandoned"
        abandoned.touch(mode=0o600)

        def request(row: str) -> None:
            if row.startswith(wrapper.HOLD_START):
                self.assertFalse(abandoned.exists())
                self.release_run(run_id)
                self.assertEqual(self.mark.read_bytes(), f"{run_id}\n".encode("ascii"))
                self.assertEqual(list(self.home.glob(".release-*")), [])

        output = _RowObserver(request)
        code, _, err = self.call_wrapper(*self.words, output=output)
        self.assertEqual((code, err), (0, ""), output.getvalue())
        self.assert_end(run_id, output.getvalue(), "released")

    def test_second_release_while_mark_stands_is_idempotent(self) -> None:
        run_id = self.worktree_id(next_run=True)
        replies: list[str] = []
        # The lock is marked before the opening row is printed. The relay cannot
        # consume the first request until both calls have returned to this writer.
        def request(row: str) -> None:
            if row.startswith(wrapper.HOLD_START):
                replies.append(self.release_run(run_id))
                self.assertEqual(self.mark.read_text(), run_id + "\n")
                self.assertEqual(stat.S_IMODE(self.mark.stat().st_mode), 0o600)
                replies.append(self.release_run(run_id))

        output = _RowObserver(request)
        code, _, err = self.call_wrapper(*self.words, output=output)
        self.assertEqual((code, err), (0, ""), output.getvalue())
        self.assertEqual(len(replies), 2)
        self.assertNotIn("already", replies[0])
        self.assertIn("already", replies[1])
        self.assertEqual((self.base / "interrupts").read_text().splitlines(), [run_id])
        self.assert_end(run_id, output.getvalue(), "released")

    def test_a_request_after_the_second_row_is_discarded_without_interrupting_teardown(self) -> None:
        run_id = self.worktree_id(next_run=True)
        self.configure(mode="after-hold")

        def late() -> None:
            wait_for(lambda: wrapper.HOLD_END in self.rows(run_id))
            try:
                self.assertFalse(self.lock.read_text().endswith(" held\n"))
                self.assertIn(run_id, self.release_run(run_id, expected=1))
                self.leave_mark(run_id)
            finally:
                self.release_gate("main-gate")

        code, out, err = self.during_run(late, *self.words, hold_seconds=1)
        self.assertEqual((code, err), (0, ""), out)
        self.assertFalse((self.base / "interrupts").exists())
        self.assert_end(run_id, out, "expired")

    def test_teardown_stalled_after_the_hold_bound_is_killed_and_swept(self) -> None:
        self.configure(mode="after-hold")
        code, out, err = self.call_wrapper(*self.words, hold_seconds=1, teardown_timeout=0.25)
        self.assertEqual(code, 1, out + err)
        self.assertIn(wrapper.HOLD_END + " at the bound", out)
        self.assertIn("the acceptance teardown exceeded its time bound.", err)
        self.assertEqual(self.children[0].returncode, -signal.SIGKILL)
        self.assert_end(self.worktree_id(), out, "expired")

    def test_sweep_follows_current_when_an_upgrade_replaces_the_held_copy(self) -> None:
        self.configure(mode="after-hold")
        run_id = self.worktree_id(next_run=True)
        replacement = self.base / "replacement"
        shutil.copytree(self.release, replacement)

        def upgrade() -> None:
            wait_for(lambda: wrapper.HOLD_END in self.rows(run_id))
            try:
                link = self.base / "next"
                link.symlink_to(replacement, target_is_directory=True)
                link.replace(self.current)
                self.release.rename(self.base / "withdrawn")
            finally:
                self.release_gate("main-gate")

        code, out, err = self.during_run(upgrade, *self.words, hold_seconds=1)
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(self.observed(run_id)["cwd"], str(self.release))
        self.assert_end(run_id, out, "expired")
        for tool in (self.virsh, self.ufw, self.ss):
            reads = [options["cwd"] for argv, options in self.calls if argv[0] == str(tool)]
            self.assertEqual(reads, [self.private], tool.name)

    def test_wrapper_deadline_interrupts_once_and_preserves_the_harness_exit(self) -> None:
        run_id = self.worktree_id(next_run=True)
        seconds = 43
        bound = float(seconds + wrapper.HOLD_GRACE_SECONDS)
        ticks = iter((0.0, bound))
        self.configure(code=6)
        code, out, err = self.call_wrapper(*self.words, hold_seconds=seconds, monotonic=lambda: next(ticks, bound))
        self.assertEqual((code, err), (6, ""), out)
        self.assertEqual((self.base / "interrupts").read_text().splitlines(), [run_id])
        self.assert_end(run_id, out, "expired")

    def test_stop_while_held_interrupts_once_and_sweeps(self) -> None:
        run_id = self.worktree_id(next_run=True)

        def stop() -> None:
            wait_for(lambda: wrapper.HOLD_START in self.rows(run_id))
            os.kill(os.getpid(), signal.SIGTERM)

        code, out, err = self.during_run(stop, *self.words)
        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual((self.base / "interrupts").read_text().splitlines(), [run_id])
        self.assert_end(run_id, out, "stopped")

    def test_listener_presence_and_unreadable_listings_fail_the_run(self) -> None:
        bridge = services.ACCEPTANCE_BRIDGE_ADDRESS
        sink, directory = services.ACCEPTANCE_SINK_PORT, services.ACCEPTANCE_STANDIN_PORT
        for mode, listing, first, second in (
            ("normal", f"LISTEN 0 1 {bridge}:{sink} 0.0.0.0:*\n", "present", "absent"),
            ("normal", f"LISTEN 0 1 {bridge}:{directory} 0.0.0.0:*\n", "absent", "present"),
            ("fail", "", "unreadable", "unreadable"),
            ("normal", "unparseable\n", "unreadable", "unreadable"),
        ):
            with self.subTest(mode=mode, listing=listing):
                self.configure(ss_mode=mode, ss_output=listing)
                self.calls.clear()
                (self.base / "ss-calls").unlink(missing_ok=True)
                run_id = self.worktree_id(next_run=True)

                def ask(run_id: str = run_id) -> None:
                    wait_for(lambda: wrapper.HOLD_START in self.rows(run_id))
                    self.release_run(run_id)

                code, out, err = self.during_run(ask, *self.words)
                self.assertEqual(code, 1, out + err)
                self.assertIn(" Fix: ", err)
                self.assert_end(run_id, out, "released", sink=first, directory=second)


class RepositoryAndImages(_AcceptanceFixture):
    def test_repository_child_and_publication(self) -> None:
        self.repository.mkdir(parents=True, mode=0o700)
        self.state.chmod(0o755)
        self.home.chmod(0o700)
        (self.repository / "leftover").touch()
        (self.primary / "example").write_text("fictitious dirty checkout")
        form = wrapper._ACCEPTANCE_FORMS[-1]
        transcribe = "v9876.7.8"
        code, out, err = self.call_wrapper(self.tag, "--until", "boot", *form.words, "--transcribe-tag", transcribe)
        self.assertEqual((code, err), (0, ""))
        run_id = self.run_id(form=form)
        observation = self.observed(run_id)
        self.assertEqual(observation["cwd"], str(self.repository))
        self.assertEqual(observation["refs"], [f"refs/tags/{self.tag}"])
        self.assertEqual(observation["remote"], "")
        self.assertEqual(observation["head"], self.commit)
        self.assertEqual(observation["example"], self.primary_git("show", f"{self.commit}:example"))
        self.assertEqual(set(observation["tracked"]), set(self.primary_git("ls-tree", "-r", "--name-only", self.commit).splitlines()))
        self.assertEqual(observation["tracked_contents"], {
            name: hashlib.sha256(self.primary_git("show", f"{self.commit}:{name}").encode()).hexdigest()
            for name in observation["tracked"]
        })
        self.assertNotIn("leftover", observation["entries"])
        self.assertNotIn("untracked-example", observation["entries"])
        for name, (uid, gid, mode, regular, directory) in observation["entries"].items():
            with self.subTest(name=name):
                self.assertEqual((uid, gid), (self.root.uid, self.root.gid))
                self.assertTrue(regular or directory)
                self.assertFalse(mode & 0o022)
        self.assertEqual(observation["entries"]["example-executable"][2], 0o755)
        self.assertEqual(observation["env"], wrapper.CHILD_ENV)
        self.assertNotIn("SUDO_UID", observation["env"])
        self.assertEqual(observation["stdin"], "")
        self.assertEqual(observation["flags"], [True, 1, True])
        self.assertTrue(observation["lock"])
        self.assertFalse(observation["grandchild_lock"])
        expected = [self.tag, *form.words, "--until", "boot", "--transcribe-tag", transcribe, "--out", str(self.private / run_id)]
        self.assertEqual(observation["argv"], expected)
        self.assertEqual(self.vectors, [[sys.executable, "-B", "-s", "-u", "-m", "tools.acceptance", *expected]])
        expected_rows = f"{BOOT}\nfictitious last row: \ufffd\n"
        self.assertEqual(self.rows(run_id), expected_rows)
        self.assertIn(expected_rows, out)
        self.assertIn(f"closed: harness exit 0, {len(NAMES)} transcripts published, 0 held back", out)
        self.assertEqual(observation["image"], TAG_DIGEST)
        for name in NAMES:
            file = self.published / run_id / name
            self.assertEqual(file.read_text(), "fictitious transcript " + name)
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o644)
        self.assertFalse((self.private / f"{run_id}-sweep").exists())
        self.assert_closed()

    def test_a_killed_intakes_staging_is_reclaimed_and_the_siblings_is_not(self) -> None:
        self.assertEqual(self.call_wrapper(self.tag)[0], 0)
        killed = self.home / siblingtree.STAGING_HOME.name / "example-killed"
        killed.mkdir()
        (killed / "bundle").write_bytes(b"fictitious bundle of a killed intake")
        sibling = self.state / siblingtree.STAGING_HOME.name / "example-sibling/bundle"
        sibling.parent.mkdir(parents=True)
        sibling.write_bytes(b"fictitious bundle of a live converge")
        code, _out, err = self.call_wrapper(self.tag)
        self.assertEqual((code, err), (0, ""))
        self.assert_closed()
        self.assertEqual(sibling.read_bytes(), b"fictitious bundle of a live converge")

    def test_present_cached_fetched_and_red_run_restore(self) -> None:
        self.image.write_bytes(TAG_IMAGE)
        code, out, err = self.call_wrapper(self.tag)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("image: present", out)
        self.assert_closed(image=TAG_IMAGE)
        self.assertFalse((self.base / "wget-calls").exists())
        self.image.write_bytes(OLD_IMAGE)
        code, out, err = self.call_wrapper(self.tag)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("image: fetched", out)
        self.assert_closed()
        self.configure(code=7)
        code, out, err = self.call_wrapper(self.tag)
        self.assertEqual((code, err), (7, ""))
        self.assertIn("image: cached", out)
        self.assertEqual(len((self.base / "wget-calls").read_text().splitlines()), 1)
        self.assert_closed()

    def test_wrong_fetch_and_corrupt_cached_image_refuse(self) -> None:
        (self.base / "fetch-image").write_bytes(b"fictitious wrong image")
        code, _out, err = self.call_wrapper(self.tag)
        self.assertEqual(code, 1)
        self.assertIn("does not match", err)
        self.assertEqual(self.children, [])
        self.assertFalse(list(self.cache.iterdir()))
        self.assert_closed()
        path = self.cache / TAG_DIGEST
        path.write_bytes(OLD_IMAGE)
        path.chmod(0o600)
        code, _out, err = self.call_wrapper(self.tag)
        self.assertEqual(code, 1)
        self.assertIn("cached acceptance image does not match", err)
        self.assertEqual(len((self.base / "wget-calls").read_text().splitlines()), 1)
        self.assertEqual(self.children, [])
        self.assert_closed()

    def test_fetch_size_and_time_bounds(self) -> None:
        for timed in (False, True):
            with self.subTest(timed=timed):
                self.configure(fetch_mode="stop" if timed else "normal", skip_tool_log=True, size_probe=not timed)
                limit = max(len(OLD_IMAGE), len(TAG_IMAGE)) + 1
                (self.base / "fetch-image").write_bytes(b"X" * (limit + 1))
                if timed:
                    (self.base / "fetch-image").write_bytes(TAG_IMAGE)
                with patch.object(wrapper, "MAX_IMAGE_BYTES", limit):
                    code, _out, err = self.call_wrapper(self.tag, fetch_timeout=1)
                self.assertEqual(code, 1)
                self.assertIn("fetch", err)
                self.assertEqual(self.children, [])
                self.assertFalse(list(self.cache.iterdir()))
                if timed:
                    with self.assertRaises(ProcessLookupError):
                        os.kill(int((self.base / "fetch-pid").read_text()), 0)
                else:
                    self.assertTrue((self.base / "size-attempt").exists())
                self.assert_closed()

    def test_absent_shared_image_is_kept(self) -> None:
        self.image.unlink()
        code, out, err = self.call_wrapper(self.tag)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("image: fetched", out)
        self.assert_closed(image=TAG_IMAGE)

    def test_unsafe_pins(self) -> None:
        for url in ("http://example.invalid/example.img", "https://user@example.invalid/example.img",
                    "https://example.invalid:1234/example.img", "https://example.invalid/example.img?x",
                    "https://example.invalid/example.img#x", "https://example.invalid/.example.img",
                    "https://example.invalid/-example.img", "https://example.invalid/example.img/",
                    "https://example.invalid/white space.img", "https://example.invalid/ex\nample.img"):
            with self.subTest(url=url):
                self.retag({"acceptance_vm_image": {"url": url, "sha256": TAG_DIGEST}})
                code, _out, err = self.call_wrapper(self.tag)
                self.assertEqual(code, 2)
                self.assertIn("acceptance image pin", err)
                self.assertEqual(self.children, [])
                self.assertFalse((self.base / "wget-calls").exists())
                self.assert_closed()
        self.retag({"acceptance_vm_image": {"url": IMAGE_URL, "sha256": "A" * 64}})
        code, _out, err = self.call_wrapper(self.tag)
        self.assertEqual(code, 2, err)
        self.assert_closed()

    def test_proxy_and_cache_prune(self) -> None:
        proxy = "http://example-user:example-password@example.invalid:4321"
        self.site.write_text(json.dumps({"egress_proxy": proxy}))
        code, out, err = self.call_wrapper(self.tag)
        self.assertEqual((code, err), (0, ""))
        fetched = json.loads((self.base / "wget-calls").read_text())
        self.assertEqual(fetched["env"], dict(wrapper.CHILD_ENV, https_proxy=proxy, http_proxy=proxy))
        self.assertNotIn(proxy, " ".join(fetched["argv"]) + out + err)
        recent = []
        for index in range(wrapper.IMAGE_CACHE_RETENTION + 1):
            data = f"fictitious cached image {index}".encode()
            path = self.cache / hashlib.sha256(data).hexdigest()
            path.write_bytes(data)
            path.chmod(0o600)
            os.utime(path, (index + 1, index + 1))
            recent.append(path)
        current = self.cache / TAG_DIGEST
        os.utime(current, (1, 1))
        unrelated = self.cache / "unrelated"
        unrelated.touch()
        abandoned = self.cache / (wrapper._IMAGE_FETCH_PREFIX + "example")
        abandoned.touch(mode=0o600)
        abandoned.chmod(0o600)
        code, out, err = self.call_wrapper(self.tag)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("image: cached", out)
        self.assertEqual(set(self.cache.iterdir()), {current, unrelated, *recent[-(wrapper.IMAGE_CACHE_RETENTION-1):]})
        self.assertGreater(current.stat().st_mtime, 1)
        self.assert_closed()

    def seed_record(self, displaced: str | None = OLD_DIGEST, placed: str = TAG_DIGEST) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        self.state.chmod(0o755)
        self.home.chmod(0o700)
        self.record_path.write_text(json.dumps({"name": IMAGE_NAME, "displaced": displaced, "placed": placed}))
        self.record_path.chmod(0o600)

    def test_every_interrupted_swap_is_returned_before_intake(self) -> None:
        for point in ("record", "aside", "copy", "placed"):
            with self.subTest(point=point):
                self.seed_record()
                if point != "record":
                    self.image.rename(self.aside)
                if point == "copy":
                    self.temporary_image.write_bytes(b"fictitious partial copy")
                if point == "placed":
                    self.image.write_bytes(TAG_IMAGE)
                # An unknown tag must still return an earlier swap before its own intake refuses.
                code, _out, err = self.call_wrapper("v9876.0.0")
                self.assertEqual(code, 2, err)
                self.assertIn("bundle", err)
                self.assert_closed()

    def test_upgraded_installed_pin_kept_and_aside_dropped(self) -> None:
        self.seed_record()
        self.image.rename(self.aside)
        upgraded = b"fictitious upgraded image"
        self.image.write_bytes(upgraded)
        self.write_pin(self.release, hashlib.sha256(upgraded).hexdigest())
        code, _out, err = self.call_wrapper("v9876.0.0")
        self.assertEqual(code, 2, err)
        self.assert_closed(image=upgraded)

    def test_unexplained_replacement_and_aside_link_preserved(self) -> None:
        self.seed_record()
        self.image.rename(self.aside)
        unknown = b"fictitious unexplained replacement"
        self.image.write_bytes(unknown)
        self.temporary_image.write_bytes(b"fictitious partial copy")
        code, _out, err = self.call_wrapper(self.tag)
        self.assertEqual(code, 1)
        self.assertIn("unexplained acceptance image state", err)
        self.assertEqual(self.image.read_bytes(), unknown)
        self.assertEqual(self.aside.read_bytes(), OLD_IMAGE)
        self.assertTrue(self.record_path.exists())
        self.assertFalse(self.temporary_image.exists())
        self.assertEqual(self.calls, [])
        self.assert_repository_closed()
        self.image.write_bytes(TAG_IMAGE)
        self.aside.unlink()
        target = self.base / "example-preserved"
        target.write_bytes(OLD_IMAGE)
        self.aside.symlink_to(target)
        code, _out, err = self.call_wrapper(self.tag)
        self.assertEqual(code, 1, err)
        self.assertTrue(self.aside.is_symlink())
        self.assertEqual(target.read_bytes(), OLD_IMAGE)
        self.assertTrue(self.record_path.exists())
        self.assertEqual(self.image.read_bytes(), TAG_IMAGE)
        self.assert_repository_closed()

    def test_unrecorded_aside_and_shared_image_link_refuse(self) -> None:
        self.aside.write_bytes(b"fictitious unrecorded")
        code, _out, err = self.call_wrapper(self.tag)
        self.assertEqual(code, 1)
        self.assertIn("unrecorded", err)
        self.assertEqual(self.aside.read_bytes(), b"fictitious unrecorded")
        self.assert_repository_closed()
        self.aside.unlink()
        self.image.unlink()
        target = self.base / "image-target"
        target.write_bytes(OLD_IMAGE)
        self.image.symlink_to(target)
        code, _out, err = self.call_wrapper(self.tag)
        self.assertEqual(code, 1, err)
        self.assertTrue(self.image.is_symlink())
        self.assertEqual(target.read_bytes(), OLD_IMAGE)
        self.assertEqual(self.children, [])
        self.assert_repository_closed()

    def test_unreadable_record_and_missing_aside_refuse_before_intake(self) -> None:
        self.seed_record()
        self.image.rename(self.aside)
        self.image.write_bytes(TAG_IMAGE)
        self.temporary_image.write_bytes(b"fictitious partial copy")
        self.record_path.write_text("fictitious unreadable record")
        code, _out, err = self.call_wrapper(self.tag)
        self.assertEqual(code, 1)
        self.assertIn("unreadable acceptance image record", err)
        self.assertFalse(self.temporary_image.exists())
        self.assertEqual(self.aside.read_bytes(), OLD_IMAGE)
        self.assertEqual(self.image.read_bytes(), TAG_IMAGE)
        self.assertTrue(self.record_path.exists())
        self.assert_repository_closed()
        self.seed_record()
        self.aside.unlink()
        code, _out, err = self.call_wrapper(self.tag)
        self.assertEqual(code, 1)
        self.assertIn("unexplained acceptance image state", err)
        self.assertEqual(self.image.read_bytes(), TAG_IMAGE)
        self.assertTrue(self.record_path.exists())
        self.assertEqual(self.calls, [])
        self.assert_repository_closed()

    def test_installed_pin_unreadable_preserves_record_and_aside(self) -> None:
        self.seed_record()
        self.image.rename(self.aside)
        self.image.write_bytes(TAG_IMAGE)
        (self.release / "host.lock").unlink()
        code, _out, err = self.call_wrapper(self.tag)
        self.assertEqual(code, 1)
        self.assertIn("installed release's acceptance image pin", err)
        self.assertIn("host provision --only dev-wrappers", err)
        self.assertEqual(self.aside.read_bytes(), OLD_IMAGE)
        self.assertTrue(self.record_path.exists())
        self.assertEqual(self.calls, [])
        self.assert_repository_closed()

    def test_stop_during_fetch_reaps_and_removes_partial_file(self) -> None:
        self.configure(fetch_mode="stop")
        marker = self.base / "fetch-pid"

        def stop() -> None:
            wait_for(lambda: marker.exists() and bool(marker.read_text()))
            os.kill(os.getpid(), signal.SIGTERM)

        code, _out, err = self.during_run(stop, self.tag)
        self.assertEqual(code, 1)
        self.assertIn("interrupted", err)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(marker.read_text()), 0)
        self.assertEqual(self.children, [])
        self.assertFalse(list(self.cache.iterdir()))
        self.assert_closed()


class PublicationAndRetention(_AcceptanceFixture):
    def test_committed_transcript_names_are_all_admitted(self) -> None:
        assets = Path(".scratch/slice-4/assets")
        if absent_from_export(assets, ROOT):
            self.skipTest("the export omits the committed acceptance evidence")
        directories = sorted((ROOT / assets).glob("53-acceptance*-v0.5.0"))
        self.assertTrue(directories)
        names = sorted({path.name for directory in directories for path in directory.iterdir() if path.is_file()})
        self.assertTrue(names)
        self.configure(names=names)
        code, out, err = self.call_wrapper(self.tag)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"{len(names)} transcripts published, 0 held back", out)
        self.assertEqual({path.name for path in (self.published / self.run_id()).iterdir()}, {*names, "rows.txt"})
        self.assert_closed()

    def test_publication_holds_back_other_kinds_owners_and_sizes(self) -> None:
        settings: dict[str, Any] = {"private": True, "oversized": wrapper.MAX_TRANSCRIPT_BYTES + 1}
        if os.getuid() == 0:
            settings["foreign_uid"] = self.caller.uid
        self.configure(**settings)
        real_fstat = os.fstat

        def foreign(fd: int) -> os.stat_result:
            info = real_fstat(fd)
            if os.getuid() != 0 and os.readlink(f"/proc/self/fd/{fd}").endswith("/06-foreign.txt"):
                fields = list(info)
                fields[4] = self.root.uid + 100
                return os.stat_result(fields)
            return info

        with patch.object(wrapper.os, "fstat", side_effect=foreign):
            code, out, err = self.call_wrapper(self.tag)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"{len(NAMES)} transcripts published, 4 held back", out)
        private = self.private / self.run_id()
        self.assertTrue((private / "console.log").is_file())
        self.assertTrue((private / "mail/message").is_file())
        self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o700)
        published = self.published / self.run_id()
        self.assertEqual(stat.S_IMODE(published.stat().st_mode), 0o755)
        self.assertEqual({file.name for file in published.iterdir()}, {*NAMES, "rows.txt"})
        if os.getuid() == 0:
            reader = subprocess.run(
                ["/usr/bin/python3", "-c", """
from pathlib import Path
import sys
for name in sys.argv[1:]:
    try:
        Path(name).read_text()
    except PermissionError:
        print("private")
    else:
        print("readable")
""", str(published / NAMES[0]), str(published / "rows.txt"), str(private / "console.log"),
                 str(private / "mail/message")],
                user=self.caller.uid, group=self.caller.gid, extra_groups=(), env=dict(wrapper.CHILD_ENV),
                stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
            )
            self.assertEqual(reader.returncode, 0, reader.stderr)
            self.assertEqual(reader.stdout.splitlines(), ["readable", "readable", "private", "private"])
        self.assert_closed()

    def test_run_ceiling_holds_back_whole_transcripts(self) -> None:
        # Fit exactly one of the fictitious transcripts, whichever sorts first.
        limit = len(("fictitious transcript " + NAMES[0]).encode())
        with patch.object(wrapper, "MAX_PUBLISHED_BYTES", limit):
            code, out, err = self.call_wrapper(self.tag)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"1 transcripts published, {len(NAMES) - 1} held back", out)
        self.assertEqual({file.name for file in (self.published / self.run_id()).iterdir()}, {NAMES[0], "rows.txt"})
        self.assert_closed()

    def test_rows_are_live_and_disconnected_reader_does_not_stop_child(self) -> None:
        self.configure(mode="gate")
        run_id = self.run_id(next_run=True)

        def release() -> None:
            wait_for(lambda: BOOT in self.rows(run_id))
            self.assertFalse((self.observations / (run_id + ".done")).exists())
            self.release_gate("main-gate")

        code, out, err = self.during_run(release, self.tag)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(BOOT, out)
        self.assert_closed()
        self.configure(mode="normal", code=7)
        process = self.built_process(self.tag)
        assert process.stdout is not None and process.stderr is not None
        process.stdout.close()
        self.assertEqual(process.wait(timeout=10), 7, process.stderr.read())
        self.assertIn(BOOT, self.rows(self.run_id()))
        self.assert_closed()

    def test_narrow_output_encoding(self) -> None:
        buffer = io.BytesIO()
        stream = io.TextIOWrapper(buffer, encoding="ascii")
        try:
            code, _out, err = self.call_wrapper(self.tag, output=stream)
            self.assertEqual((code, err), (0, ""))
            self.assertIn(b"\\ufffd", buffer.getvalue())
            self.assertIn("\ufffd", self.rows(self.run_id()))
        finally:
            stream.close()
        self.assert_closed()

    def test_retention_takes_union_and_removes_older_sweep(self) -> None:
        self.home.mkdir(parents=True, mode=0o700)
        self.state.chmod(0o755)
        self.private.mkdir(mode=0o700)
        self.published.mkdir(mode=0o755)
        run_ids = []
        for index in range(wrapper.RUN_RETENTION + 2):
            stamp = (START - timedelta(days=wrapper.RUN_RETENTION + 2 - index)).strftime("%Y%m%dT%H%M%SZ")
            run_id = f"{self.tag}-install-{stamp}" if index % 2 else f"example-{index}-worktree-{stamp}"
            run_ids.append(run_id)
            (self.private / run_id if index % 2 else self.published / run_id).mkdir()
        old = run_ids[0]
        (self.private / old).mkdir()
        (self.private / (old + "-sweep")).mkdir()
        (self.private / "example-unrelated").mkdir()
        (self.published / "example-unrelated").symlink_to(self.private / "example-unrelated")
        code, _out, err = self.call_wrapper(self.tag)
        self.assertEqual((code, err), (0, ""))
        kept = {*run_ids[-(wrapper.RUN_RETENTION - 1):], self.run_id()}
        actual = {path.name for home in (self.private, self.published) for path in home.iterdir()
                  if path.name != "example-unrelated"}
        self.assertEqual(actual, kept)
        self.assertTrue((self.private / "example-unrelated").is_dir())
        self.assertTrue((self.published / "example-unrelated").is_symlink())
        self.assert_closed()


class StopsAndLock(_AcceptanceFixture):
    def stop_on_row(self, sig: int, *, row: str = BOOT, sweep_gate: bool = False,
                    ignored_int: bool = False, form: wrapper.AcceptanceForm = wrapper._ACCEPTANCE_FORMS[0],
                    words: tuple[str, ...] = (), **overrides: Any) -> tuple[int, str, str]:
        run_id = self.run_id(next_run=True, form=form)

        def stop() -> None:
            wait_for(lambda: row in self.rows(run_id))
            os.kill(os.getpid(), sig)
            if sweep_gate:
                wait_for(lambda: SWEEP in self.rows(run_id))
                # These reach the wrapper while it is waiting for its sweep child.
                for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                    os.kill(os.getpid(), signum)
                self.release_gate("sweep-gate")

        return self.during_run(stop, self.tag, *form.words, *words, ignored_int=ignored_int, **overrides)

    def assert_sweep(self, code: int, out: str, *, states: str, form: wrapper.AcceptanceForm = wrapper._ACCEPTANCE_FORMS[0],
                     optional: tuple[str, ...] = ()) -> None:
        self.assertEqual(code, 1, out)
        run_id = self.run_id(form=form)
        observation = self.observed(run_id + "-sweep")
        self.assertEqual(observation["argv"], [self.tag, *form.words, "--until", "preconditions", *optional, "--out",
                                              str(self.private / (run_id + "-sweep"))])
        self.assertEqual(observation["image"], TAG_DIGEST)
        self.assertIn(SWEEP, self.rows(run_id))
        self.assertIn(f"stopped: {states}", out)
        for name, words in (("virsh", ["list", "--all", "--name"]), ("ufw", ["show", "added"])):
            call = json.loads((self.base / f"{name}-calls").read_text().splitlines()[-1])
            self.assertEqual(call, {"argv": words, "env": wrapper.CHILD_ENV})
        self.assert_closed()

    def test_signals_stop_at_boot_and_during_teardown_and_sweep_is_deaf(self) -> None:
        for sig, mode, row, ignored in (
            (signal.SIGTERM, "interrupt", BOOT, False),
            (signal.SIGHUP, "teardown", TEARDOWN, False),
            (signal.SIGINT, "interrupt", BOOT, True),
        ):
            with self.subTest(sig=sig):
                self.configure(mode=mode, sweep_mode="gate")
                code, out, err = self.stop_on_row(sig, row=row, sweep_gate=True, ignored_int=ignored)
                self.assertEqual(err, "")
                self.assert_sweep(code, out, states="VM absent, run directory absent, firewall rule absent")
                self.assertTrue(self.observed(self.run_id())["initial_sigint"])
                self.assertEqual((self.base / "interrupts").read_text().splitlines().count(self.run_id()), 1)
                self.assertNotIn(self.run_id() + "-sweep", (self.base / "interrupts").read_text().splitlines())

    def test_sweep_preserves_pair_form_and_transcribe_tag(self) -> None:
        self.configure(mode="interrupt")
        form = wrapper._ACCEPTANCE_FORMS[-1]
        optional = ("--transcribe-tag", "v9876.1.2")
        code, out, err = self.stop_on_row(signal.SIGTERM, form=form, words=("--until", "boot", *optional))
        self.assertEqual(err, "")
        self.assert_sweep(code, out, form=form, optional=optional,
                          states="VM absent, run directory absent, firewall rule absent")

    def test_both_child_bounds_kill_and_reap(self) -> None:
        self.configure(mode="ignore", sweep_mode="stall")
        code, out, err = self.stop_on_row(signal.SIGTERM, teardown_timeout=0.25, sweep_timeout=0.25)
        self.assertIn("harness exit -9", out)
        self.assertIn("sweep exceeded its time bound", err)
        self.assertEqual([child.returncode for child in self.children], [-signal.SIGKILL, -signal.SIGKILL])
        self.assert_sweep(code, out, states="VM absent, run directory absent, firewall rule absent")

    def test_publication_failure_stops_a_live_child(self) -> None:
        self.configure(mode="interrupt", publication_failure=True)
        code, out, err = self.call_wrapper(self.tag)
        self.assertIn("cannot publish the acceptance transcripts", err)
        self.assertEqual((self.base / "interrupts").read_text().splitlines(), [self.run_id()])
        self.assert_sweep(code, out, states="VM absent, run directory absent, firewall rule absent")

    def test_stop_checks_each_listing_and_run_directory(self) -> None:
        name = wrapper._ACCEPTANCE_FORMS[0].vm_name
        directory = self.harness_root / name
        comment = services.ufw_comment(name)
        other = services.ufw_comment(wrapper._ACCEPTANCE_FORMS[1].vm_name)
        cases: tuple[tuple[dict[str, str], bool, str], ...] = (
            ({}, False, "VM absent, run directory absent, firewall rule absent"),
            ({"ufw_output": f"ufw allow 1234 comment '{other}'\n"}, True,
             "VM absent, run directory removed, firewall rule absent"),
            ({"virsh_output": name + "\n"}, True, "VM present, run directory present, firewall rule absent"),
            ({"ufw_output": f"ufw allow 1234 comment '{comment}'\n"}, False,
             "VM absent, run directory absent, firewall rule present"),
            ({"virsh_mode": "fail"}, True, "VM unreadable, run directory present, firewall rule absent"),
            ({"ufw_mode": "fail"}, False, "VM absent, run directory absent, firewall rule unreadable"),
            ({"virsh_mode": "stall"}, False, "VM unreadable, run directory absent, firewall rule absent"),
            ({"ufw_mode": "stall"}, False, "VM absent, run directory absent, firewall rule unreadable"),
            ({"ufw_output": f"ufw allow 1234 comment '{comment}"}, False,
             "VM absent, run directory absent, firewall rule unreadable"),
        )
        for settings, leftover, states in cases:
            with self.subTest(states=states):
                self.configure(mode="interrupt", virsh_mode="normal", ufw_mode="normal", virsh_output="", ufw_output="")
                self.configure(**settings)
                if directory.exists():
                    directory.rmdir()
                if leftover:
                    directory.mkdir()
                code, out, err = self.stop_on_row(signal.SIGINT, read_timeout=0.5 if "stall" in settings.values() else 2)
                self.assert_sweep(code, out, states=states)
                self.assertEqual(self.children[-1].returncode, 0)
                if "present" in states or "unreadable" in states:
                    self.assertIn("A person must", err)
                else:
                    self.assertEqual(err, "")

    def test_run_directory_link_is_not_removed(self) -> None:
        target = self.base / "example-directory"
        target.mkdir()
        name = wrapper._ACCEPTANCE_FORMS[0].vm_name
        directory = self.harness_root / name
        directory.symlink_to(target, target_is_directory=True)
        self.configure(mode="interrupt")
        code, out, err = self.stop_on_row(signal.SIGTERM)
        self.assert_sweep(code, out, states="VM absent, run directory present, firewall rule absent")
        self.assertIn("A person must", err)
        self.assertTrue(target.is_dir())
        self.assertTrue(directory.is_symlink())

    def test_harness_keeps_lock_when_its_wrapper_is_killed(self) -> None:
        self.configure(mode="gate")
        first = self.built_process(self.tag)
        run_id = self.run_id()
        wait_for(lambda: BOOT in self.rows(run_id))
        pid = self.observed(run_id)["pid"]

        def lock_free() -> bool:
            with self.lock.open("rb") as stream:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
                return True

        def cleanup_orphan() -> None:
            if not lock_free():
                with suppress(ProcessLookupError):
                    os.killpg(pid, signal.SIGKILL)
                wait_for(lock_free)

        self.addCleanup(cleanup_orphan)
        first.kill()
        first.wait(timeout=5)
        self.assertEqual(first.returncode, -signal.SIGKILL)
        self.assertFalse(lock_free())
        code, out, err = self.call_wrapper(self.tag)
        self.assertEqual((code, out), (1, ""), err)
        for word in (self.tag, "install", run_id, self.stamp(1).strftime("%Y%m%dT%H%M%SZ")):
            self.assertIn(word, err)
        self.assertEqual(self.calls, [])
        self.assertTrue(self.repository.is_dir())
        self.release_gate("main-gate")
        wait_for(lock_free)
        self.configure(mode="normal")
        code, _out, err = self.call_wrapper(self.tag)
        self.assertEqual((code, err), (0, ""))
        self.assert_closed()


class WrapperContracts(unittest.TestCase):
    def test_mirrored_vm_names_root_comment_and_image_path(self) -> None:
        names = (context.DEFAULT_VM_NAME, context.DEFAULT_RESTORE_VM_NAME,
                 context.DEFAULT_COTENANT_VM_NAMES["before"], context.DEFAULT_COTENANT_VM_NAMES["after"],
                 context.DEFAULT_PAIR_VM_NAMES["before"], context.DEFAULT_PAIR_VM_NAMES["after"])
        self.assertEqual(tuple(form.vm_name for form in wrapper._ACCEPTANCE_FORMS), names)
        self.assertEqual(wrapper.HARNESS_ROOT, context.HARNESS_ROOT)
        for name in names:
            self.assertEqual(wrapper.ufw_comment(name), services.ufw_comment(name))
        lock = load_host_lock(ROOT / "host.lock").lock
        assert lock is not None
        pin = wrapper._read_image_pin(ROOT)
        self.assertEqual(wrapper.IMAGE_DIR / pin.name, acceptance_image_path(lock))

    def test_worktree_stages_rows_and_listeners_match_the_harness(self) -> None:
        self.assertEqual(wrapper._BEFORE_BOOT, run.STAGE_IDENTIFIERS[:run.STAGE_IDENTIFIERS.index("boot")])
        self.assertNotIn(wrapper._WORKTREE_FORM, wrapper._ACCEPTANCE_FORMS)
        self.assertEqual(wrapper._WORKTREE_FORM.vm_name, context.DEFAULT_VM_NAME)
        self.assertEqual(wrapper.HOLD_START, stage_line(StageResult("hold", True, hold.HOLD_START, "")))
        self.assertEqual(wrapper.HOLD_END, stage_line(StageResult("hold", True, hold.HOLD_END, "")))
        self.assertEqual(wrapper.ACCEPTANCE_BRIDGE_ADDRESS, services.ACCEPTANCE_BRIDGE_ADDRESS)
        self.assertEqual(wrapper.ACCEPTANCE_SINK_PORT, services.ACCEPTANCE_SINK_PORT)
        self.assertEqual(wrapper.ACCEPTANCE_STANDIN_PORT, services.ACCEPTANCE_STANDIN_PORT)

    def test_standalone_imports_and_definitions(self) -> None:
        tree = ast.parse(Path(wrapper.__file__).read_text())
        sibling = ast.parse(Path(siblingtree.__file__).read_text())
        allowed = {*sys.stdlib_module_names, "yaml", "gideon.host.siblingtree"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertTrue(all(alias.name in allowed or alias.name.split(".")[0] in sys.stdlib_module_names
                                    for alias in node.names))
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                self.assertIn(module if module.startswith("gideon.") else module.split(".")[0], allowed)

        def definitions(module: ast.Module) -> set[str]:
            result = set()
            for node in module.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    result.add(node.name)
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    result.add(node.target.id)
                elif isinstance(node, ast.Assign):
                    result.update(name.id for target in node.targets for name in ast.walk(target)
                                  if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store))
            return result

        self.assertFalse(definitions(tree) & definitions(sibling))
