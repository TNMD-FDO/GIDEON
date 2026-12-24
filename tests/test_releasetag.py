"""Checkout readings for upgrade and the release-installed wrappers."""

import os
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_host_steps import FakeHost, assert_no_host_mutation, completed
from test_upgrade import git

from gideon.host import releasetag, sysio

CHECKOUT = Path("/opt/example-release")
COMMIT = "a" * 40
TAG = "v9876.1.0-rc.1"
OTHER_TAG = "v9876.1.0"
OWNER = releasetag.CheckoutOwner("example-owner", 12345)
ROOT_OWNER = releasetag.CheckoutOwner("root", 0)
HEAD = ("rev-parse", "--verify", "HEAD^{commit}")
LIST_TAGS = ("for-each-ref", "--points-at", COMMIT, "--format=%(objecttype)%09%(refname:strip=2)", "refs/tags")
STATUS = ("status", "--porcelain", "--untracked-files=no")
SIGNERS = CHECKOUT / releasetag.RELEASE_SIGNERS
VERIFY = ("-c", f"gpg.ssh.allowedSignersFile={SIGNERS}", "verify-tag", TAG)


def git_as_owner(*arguments: str) -> tuple[str, ...]:
    return ("sudo", "-u", OWNER.name, "git", *arguments)


def owner_host(owner: releasetag.CheckoutOwner) -> FakeHost:
    uid = owner.uid
    passwd = ("getent", "passwd", str(uid))
    command = ("git", *STATUS) if uid == 0 else git_as_owner(*STATUS)
    return FakeHost(
        stats={str(CHECKOUT): os.stat_result((0o40755, 1, 0, 1, uid, uid, 0, 0, 0, 0))},
        commands={
            passwd: completed(passwd, f"{owner.name}:x:{uid}:{uid}::/home/example-owner:/bin/sh\n"),
            command: completed(command),
        },
    )


def tag_host(listing: str) -> FakeHost:
    return FakeHost(commands={
        git_as_owner(*HEAD): completed(git_as_owner(*HEAD), COMMIT + "\n"),
        git_as_owner(*LIST_TAGS): completed(git_as_owner(*LIST_TAGS), listing),
    })


class OwnerTests(unittest.TestCase):
    def test_git_runs_as_the_checkouts_owner(self) -> None:
        for owner, command in ((ROOT_OWNER, ("git", *STATUS)), (OWNER, git_as_owner(*STATUS))):
            with self.subTest(owner=owner):
                host = owner_host(owner)
                got = releasetag.checkout_owner(host, CHECKOUT)
                self.assertEqual(got, owner)
                assert isinstance(got, releasetag.CheckoutOwner)
                self.assertIs(releasetag.tracked_clean(host, CHECKOUT, got), True)
                self.assertEqual(host.runs, [
                    (("getent", "passwd", str(owner.uid)), None, None),
                    (command, CHECKOUT, None),
                ])
                assert_no_host_mutation(self, host, {("getent", "passwd", str(owner.uid)), command})

    def test_unknown_uid_and_failed_passwd_read(self) -> None:
        host = owner_host(OWNER)
        passwd = ("getent", "passwd", str(OWNER.uid))
        for code, stdout, stderr, detail in (
            (2, "", "", str(OWNER.uid)),
            (127, host.commands[passwd].stdout, "getent unavailable", "getent unavailable"),
            (0, "unrelated:x:54321:54321::/home/example:/bin/sh\n", "", str(OWNER.uid)),
        ):
            with self.subTest(code=code):
                host.commands[passwd] = subprocess.CompletedProcess(passwd, code, stdout, stderr)
                result = releasetag.checkout_owner(host, CHECKOUT)
                assert isinstance(result, str)
                self.assertIn(detail, result)
        with patch.object(host, "run", side_effect=OSError("example passwd read denied")):
            self.assertIn("example passwd read denied", str(releasetag.checkout_owner(host, CHECKOUT)))
        self.assertIsInstance(releasetag.checkout_owner(FakeHost(), CHECKOUT), str)


class TrackedTreeTests(unittest.TestCase):
    def test_clean_and_dirty_are_answers_but_failure_is_a_detail(self) -> None:
        command = git_as_owner(*STATUS)
        for code, stdout, stderr, expected in (
            (0, "", "", True),
            (0, " M example.txt\n", "", False),
            (127, "", "git unavailable", "git unavailable"),
            (128, " M example.txt\n", "example index unreadable", "example index unreadable | M example.txt"),
        ):
            with self.subTest(code=code, stdout=stdout):
                host = FakeHost(commands={command: subprocess.CompletedProcess(command, code, stdout, stderr)})
                self.assertEqual(releasetag.tracked_clean(host, CHECKOUT, OWNER), expected)
                self.assertEqual(host.runs, [(command, CHECKOUT, None)])
                assert_no_host_mutation(self, host, {command})
        with patch.object(FakeHost, "run", side_effect=OSError("example git could not start")):
            self.assertEqual(releasetag.tracked_clean(FakeHost(), CHECKOUT, OWNER), "example git could not start")


class HeadTagTests(unittest.TestCase):
    def test_tag_must_be_annotated_and_match_the_release_grammar(self) -> None:
        for listing, expected in (
            ("", None),
            (f"commit\t{OTHER_TAG}\n", None),
            (f"tag\t{TAG}\n", TAG),
            (f"tag\tbuild-example\ntag\t{OTHER_TAG}\ncommit\t{TAG}\n", OTHER_TAG),
            (f"tag\t{OTHER_TAG}-rc.01\ntag\t{OTHER_TAG.removeprefix('v')}\n", None),
        ):
            with self.subTest(listing=listing):
                host = tag_host(listing)
                self.assertEqual(releasetag.tag_at_head(host, CHECKOUT, OWNER), releasetag.HeadTag(COMMIT, expected))
                self.assertEqual(host.runs, [(git_as_owner(*HEAD), CHECKOUT, None),
                                             (git_as_owner(*LIST_TAGS), CHECKOUT, None)])
                assert_no_host_mutation(self, host, {git_as_owner(*HEAD), git_as_owner(*LIST_TAGS)})

    def test_two_release_tags_are_ambiguous(self) -> None:
        result = releasetag.tag_at_head(tag_host(f"tag\t{OTHER_TAG}\ntag\t{TAG}\n"), CHECKOUT, OWNER)
        self.assertEqual(result, f"ambiguous release tags at {COMMIT}: {OTHER_TAG}, {TAG}")

    def test_head_and_tag_listing_failures_are_distinct_from_untagged(self) -> None:
        for arguments, stdout in ((HEAD, COMMIT + "\n"), (LIST_TAGS, f"tag\t{TAG}\n")):
            command = git_as_owner(*arguments)
            for code in (127, 128):
                with self.subTest(arguments=arguments, code=code):
                    host = tag_host("")
                    host.commands[command] = subprocess.CompletedProcess(command, code, stdout, "example git read failed")
                    result = releasetag.tag_at_head(host, CHECKOUT, OWNER)
                    assert isinstance(result, str)
                    self.assertIn("example git read failed", result)
                    if arguments == HEAD:
                        self.assertEqual(len(host.runs), 1)
        host = tag_host("")
        with patch.object(host, "run", side_effect=OSError("example git missing")):
            self.assertIn("example git missing", str(releasetag.tag_at_head(host, CHECKOUT, OWNER)))
        with patch.object(host, "run", side_effect=[completed(HEAD, COMMIT), OSError("example listing denied")]):
            self.assertIn("example listing denied", str(releasetag.tag_at_head(host, CHECKOUT, OWNER)))

    def test_malformed_successful_reads_are_problems(self) -> None:
        host = tag_host("")
        host.commands[git_as_owner(*HEAD)] = completed(HEAD, "example not a commit\n")
        self.assertEqual(releasetag.tag_at_head(host, CHECKOUT, OWNER), "git rev-parse returned no commit id")
        self.assertEqual(releasetag.tag_at_head(tag_host("example malformed\n"), CHECKOUT, OWNER),
                         "git tag listing is malformed")


class SignatureTests(unittest.TestCase):
    def test_verified_unsigned_and_unavailable_keep_their_status_and_detail(self) -> None:
        command = git_as_owner(*VERIFY)
        for code, stdout, stderr, status, detail in (
            (0, "example verified\n", "", "verified", "example verified"),
            (1, "example no principal\n", "example unsigned\n", "unverified", "example unsigned | example no principal"),
            (127, "example verified\n", "git unavailable", "unavailable", "git unavailable | example verified"),
            (128, "", "example bad object", "unavailable", "example bad object"),
        ):
            with self.subTest(code=code):
                host = FakeHost(files={str(SIGNERS): "fictitious signers"}, commands={
                    command: subprocess.CompletedProcess(command, code, stdout, stderr),
                })
                result = releasetag.verify_tag(host, CHECKOUT, OWNER, TAG)
                self.assertEqual((result.status, result.detail), (status, detail))
                self.assertEqual(host.runs, [(command, CHECKOUT, None)])
                assert_no_host_mutation(self, host, {command})

    def test_missing_signers_stops_before_git(self) -> None:
        host = FakeHost()
        self.assertEqual(releasetag.verify_tag(host, CHECKOUT, OWNER, TAG),
                         releasetag.Signature("missing-signers", f"release signers file {SIGNERS} is missing"))
        self.assertEqual(host.runs, [])

    def test_git_that_cannot_start_is_unavailable(self) -> None:
        host = FakeHost(files={str(SIGNERS): "fictitious signers"})
        for error in (OSError("example git missing"), subprocess.SubprocessError("example verifier unavailable")):
            with self.subTest(error=error), patch.object(host, "run", side_effect=error):
                self.assertEqual(releasetag.verify_tag(host, CHECKOUT, OWNER, TAG),
                                 releasetag.Signature("unavailable", str(error)))


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class RealGitHeadTagTests(unittest.TestCase):
    """Exact annotated release tags over a temporary repository, including detached HEAD."""

    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        config = root / "gitconfig"
        config.write_text(
            "[user]\nname = Fictitious Release Maintainer\nemail = release@example.invalid\n",
            encoding="utf-8",
        )
        environment = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"})
        environment.start()
        self.addCleanup(environment.stop)
        git(self.checkout, "init", "-q")
        git(self.checkout, "commit", "--allow-empty", "-qm", "fictitious previous release")
        git(self.checkout, "tag", "-a", "-m", "previous release", "v9876.0.0")
        git(self.checkout, "commit", "--allow-empty", "-qm", "fictitious current release")
        self.commit = git(self.checkout, "rev-parse", "HEAD")
        git(self.checkout, "checkout", "-q", "--detach", self.commit)

    def read_tag(self) -> releasetag.HeadTag | str:
        reading = releasetag.tag_at_head(sysio.RealHost(), self.checkout, ROOT_OWNER)
        self.assertEqual(git(self.checkout, "rev-parse", "HEAD"), self.commit)
        return reading

    def test_untagged_head_with_lightweight_and_non_release_tags(self) -> None:
        self.assertEqual(self.read_tag(), releasetag.HeadTag(self.commit, None))
        git(self.checkout, "tag", TAG)
        git(self.checkout, "tag", "-a", "-m", "example marker", "example-marker")
        self.assertEqual(self.read_tag(), releasetag.HeadTag(self.commit, None))

    def test_unique_annotated_release_tag_at_head(self) -> None:
        git(self.checkout, "tag", "-a", "-m", "example marker", "example-marker")
        git(self.checkout, "tag", OTHER_TAG)
        git(self.checkout, "tag", "-a", "-m", "example release", TAG)
        git(self.checkout, "branch", TAG)
        self.assertEqual(self.read_tag(), releasetag.HeadTag(self.commit, TAG))

    def test_two_annotated_release_tags_at_head_refuse(self) -> None:
        for tag in (TAG, OTHER_TAG):
            git(self.checkout, "tag", "-a", "-m", "example release", tag)
        self.assertEqual(self.read_tag(), f"ambiguous release tags at {self.commit}: {OTHER_TAG}, {TAG}")


class BundleTests(unittest.TestCase):
    def test_bundle_is_opened_privately_and_only_the_tag_is_sent(self) -> None:
        target = Path("/example/staging/fictional-bundle")
        for owner in (OWNER, ROOT_OWNER):
            prefix = ("sudo", "-u", owner.name) if owner.uid else ()
            argv = (
                "/bin/sh", "-c", 'umask 077; bundle=$1; shift; exec "$@" > "$bundle"',
                "git-bundle", str(target), *prefix,
                "/usr/bin/prlimit", f"--fsize={releasetag.MAX_BUNDLE_BYTES}:{releasetag.MAX_BUNDLE_BYTES}",
                "--", "git", "bundle", "create", "-", f"refs/tags/{TAG}",
            )
            host = FakeHost(commands={argv: completed(argv)})
            result = releasetag.bundle_tag(host, CHECKOUT, owner, TAG, target)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(host.runs, [(argv, CHECKOUT, releasetag.ROOT_GIT_ENV)])


class MarkerTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tree = Path(temporary.name)
        self.marker = self.tree / releasetag.MARKER
        self.uid = os.getuid()

    def test_absent_and_valid(self) -> None:
        self.assertIsNone(releasetag.read_marker(self.tree, root=self.uid))
        for commit in (COMMIT, "b" * 64):
            with self.subTest(commit=commit):
                self.marker.write_text(f"{TAG}\n{commit}\n")
                self.marker.chmod(0o644)
                self.assertEqual(releasetag.read_marker(self.tree, root=self.uid), releasetag.ReleaseMarker(TAG, commit))

    def test_malformed_markers(self) -> None:
        from gideon.host.report import Problem

        for data in (b"", b"fictitious secret", f"{TAG}\n{COMMIT}\nextra\n".encode(),
                     f"{TAG[1:]}\n{COMMIT}\n".encode(), f"{TAG}\nfictional\n".encode(),
                     f"{TAG}\n{COMMIT.upper()}\n".encode(), b"\xff\n"):
            with self.subTest(data=data):
                self.marker.write_bytes(data)
                result = releasetag.read_marker(self.tree, root=self.uid)
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                self.assertIn("host provision --only dev-wrappers", result.fix)

    def test_unsafe_marker_or_tree(self) -> None:
        from gideon.host.report import Problem

        target = self.tree / "fictional"
        target.write_text(f"{TAG}\n{COMMIT}\n")
        self.marker.symlink_to(target)
        self.assertIsInstance(releasetag.read_marker(self.tree, root=self.uid), Problem)
        self.marker.unlink()
        self.marker.mkdir()
        self.assertIsInstance(releasetag.read_marker(self.tree, root=self.uid), Problem)
        self.marker.rmdir()
        self.marker.write_text(target.read_text())
        self.marker.chmod(0o666)
        self.assertIsInstance(releasetag.read_marker(self.tree, root=self.uid), Problem)
        self.marker.chmod(0o644)
        self.tree.chmod(0o777)
        self.assertIsInstance(releasetag.read_marker(self.tree, root=self.uid), Problem)
        self.tree.chmod(0o755)
        self.assertIsInstance(releasetag.read_marker(self.tree, root=self.uid + 1), Problem)
