"""The roots wall judges other bits and reports counts under trusted paths."""

import os
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_host_steps import HOST_LOCK, FakeHost

from gideon.host import backupset, restore
from gideon.host.acceptancewrap import HARNESS_ROOT
from gideon.host.gpus import GPU_RECORD_PATH
from gideon.host.nogpu import BUILD_BOX_PATH, NO_GPU_PATH
from gideon.host.owuiturn import PRODUCTION_RENDERED_DIR
from gideon.host.render import ARTIFACTS
from gideon.host.render.api import API_SERVICE_NAME
from gideon.host.render.ci import CI_OPENSEARCH_RENDERED_DIR, CI_ROOT, CI_SPOOL_ROOT
from gideon.host.render.owui import OwuiEnvArtifact
from gideon.host.siblingtree import CI_COMPOSE
from gideon.host.sshtarget import BACKUP_KNOWN_HOSTS
from gideon.host.steps import (
    STEPS,
    CheckResult,
    Disposition,
    ProvisionContext,
    rootswall,
)
from gideon.host.steps.disk import DATA_MOUNT, data_directory_modes
from gideon.host.steps.rootswall import (
    RESTORE_PREFIXES,
    ROOTS,
    Counts,
    Findings,
    RootsWallStep,
    entries,
    walk,
)
from gideon.host.steps.site_dirs import AGE_RECIPIENT_PATH, ETC_GIDEON
from gideon.host.sysio import PathLike, RealHost
from gideon.host.tls import CA_PATH, CERT_PATH
from gideon.host.weights import MODELS_ROOT
from tools.acceptance.domain import RUN_DIR_MODE
from tools.cistack import run as cistack_run


class RecordingHost(RealHost):
    """Confine reads to the temporary tree and record each directory entered."""

    def __init__(self, base: Path) -> None:
        super().__init__()
        self.base = base
        self.listed: set[Path] = set()
        self.denied: Path | None = None
        self.vanish: Path | None = None

    def listdir(self, path: PathLike) -> list[str]:
        directory = Path(path)
        directory.relative_to(self.base)
        self.listed.add(directory)
        if directory == self.denied:
            raise PermissionError(directory)
        names = super().listdir(directory)
        if self.vanish and self.vanish.parent == directory:
            self.vanish.unlink()
        return names

    def lstat(self, path: PathLike) -> os.stat_result:
        Path(path).relative_to(self.base)
        return super().lstat(path)


def directory(path: Path, mode: int = 0o755) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(mode)
    return path


def readable_file(path: Path) -> Path:
    directory(path.parent)
    path.touch()
    path.chmod(0o644)
    return path


class RootsWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.host = RecordingHost(self.base)
        self.roots = tuple(directory(self.local(root)) for root in ROOTS)
        self.data, self.config = self.roots
        self.layout = tuple((self.local(path), mode) for path, mode in data_directory_modes())
        self.listed = tuple(replace(entry, path=self.local(entry.path)) for entry in entries())
        self.prefixes = tuple(str(self.local(Path(prefix))) for prefix in RESTORE_PREFIXES)
        self.step = RootsWallStep()
        self.context = ProvisionContext(self.host, HOST_LOCK, site=None)
        self.enterContext(patch.multiple(
            rootswall, ROOTS=self.roots, DATA_MOUNT=self.data, ETC_GIDEON=self.config,
            RESTORE_PREFIXES=self.prefixes,
            data_directory_modes=lambda: self.layout, entries=lambda: self.listed,
        ))

    def local(self, path: Path) -> Path:
        return self.base / path.relative_to("/")

    def inspect(self) -> Findings:
        return walk(self.host, self.roots, self.layout, self.listed)

    def assert_private(self, name: str, findings: Findings, result: CheckResult) -> None:
        for text in (result.detail, result.fix, repr(findings), repr(result)):
            self.assertNotIn(name, text)

    def test_open_directory_and_its_file_count_under_the_layout_row(self) -> None:
        named = self.local(HARNESS_ROOT)
        planted = readable_file(named / "invented-matter-kiwi" / "invented-upload-mango")
        findings = self.inspect()
        self.assertEqual(findings.counts, {named: Counts(directories=1, files=1)})
        result = self.step.check(self.context)
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn(f"{named} open to others: 1 directories, 1 files", result.detail)
        self.assertNotIn("acceptance", result.fix)
        self.assertIn("sudo find <directory> -perm /o=rwx", result.fix)
        self.assertIn("host provision --only roots-wall", result.fix)
        self.assert_private(planted.name, findings, result)
        self.assert_private(planted.parent.name, findings, result)

    def test_closed_acceptance_run_hides_its_readable_disk_and_open_subdirectory(self) -> None:
        root = self.local(HARNESS_ROOT)
        run = root / "invented-vm"
        readable_file(run / "data.qcow2")
        directory(run / "open")
        run.chmod(RUN_DIR_MODE)

        self.assertEqual(self.inspect(), Findings())
        self.assertEqual(self.step.check(self.context).disposition, Disposition.CONVERGED)
        self.assertIn(root, self.host.listed)
        self.assertNotIn(run, self.host.listed)

    def test_closed_directory_is_never_listed(self) -> None:
        hidden = readable_file(self.config / "private-example" / "inside").parent
        hidden.chmod(0o750)
        self.assertEqual(self.inspect(), Findings())
        self.assertNotIn(hidden, self.host.listed)

    def test_public_and_held_trees_are_skipped(self) -> None:
        for tree in (MODELS_ROOT, Path(CI_ROOT) / "postgres"):
            with self.subTest(tree=tree):
                path = readable_file(self.local(tree) / "invented").parent
                self.assertEqual(self.inspect(), Findings())
                self.assertNotIn(path, self.host.listed)

    def test_layout_row_wider_than_declared_counts_and_is_still_walked(self) -> None:
        bulk = self.local(DATA_MOUNT / "bulk")
        readable_file(bulk / "invented")
        directory(bulk, 0o757)
        findings = self.inspect()
        self.assertEqual(
            findings.counts, {self.data: Counts(directories=1), bulk: Counts(files=1)},
        )
        self.assertIn(bulk, self.host.listed)
        directory(bulk, 0o755)
        self.assertEqual(self.inspect().counts, {bulk: Counts(files=1)})

    def test_passage_is_listed_and_only_its_open_child_counts(self) -> None:
        passage = self.local(Path(CI_SPOOL_ROOT))
        readable_file(passage / "invented")
        self.assertEqual(self.inspect().counts, {passage: Counts(files=1)})
        self.assertIn(passage, self.host.listed)

    def test_both_frontend_credentials_must_be_private_inside_public_trees(self) -> None:
        rendered = self.local(Path(PRODUCTION_RENDERED_DIR))
        sibling = self.local(Path(CI_ROOT) / Path(OwuiEnvArtifact.relative_path).parent)
        production_env = readable_file(rendered / OwuiEnvArtifact.relative_path)
        sibling_env = readable_file(sibling / "env")
        self.assertEqual(self.inspect().counts, {rendered: Counts(files=1), sibling: Counts(files=1)})
        for tree in (rendered, sibling):
            self.assertNotIn(tree, self.host.listed)
        for env in (production_env, sibling_env):
            env.chmod(0o600)
        self.assertEqual(self.inspect(), Findings())

    def test_open_restore_directories_count_once_each_and_are_never_entered(self) -> None:
        for prefix in self.prefixes:
            with self.subTest(prefix=prefix):
                tree = Path(prefix + "invented-run")
                readable_file(tree / "inside")
                findings = self.inspect()
                self.assertEqual(findings.counts, {self.data: Counts(directories=1)})
                self.assertEqual(findings.restores, 1)
                self.assertEqual(findings.co_tenants, 0)
                result = self.step.check(self.context)
                self.assertEqual(result.disposition, Disposition.UNFIXABLE)
                self.assertIn("restore", result.fix)
                self.assert_private(tree.name, findings, result)
                self.assertNotIn(tree, self.host.listed)
                tree.chmod(0o700)

    def test_closed_restore_directories_at_the_staging_mode_read_clean(self) -> None:
        mode = dict(data_directory_modes())[Path(backupset.STAGING)]
        for prefix in self.prefixes:
            with self.subTest(prefix=prefix):
                tree = Path(prefix + "invented-run")
                readable_file(tree / "inside")
                tree.chmod(mode)
                result = self.step.check(self.context)
                self.assertEqual(self.inspect(), Findings())
                self.assertEqual(result.disposition, Disposition.CONVERGED)
                self.assertNotIn(tree, self.host.listed)

    def test_link_to_open_tree_is_neither_counted_nor_followed(self) -> None:
        target = readable_file(self.base / "outside" / "example").parent
        link = self.config / "shortcut"
        link.symlink_to(target, target_is_directory=True)
        self.assertEqual(self.inspect(), Findings())
        self.assertEqual(self.host.listed, set(self.roots))

    def test_co_tenant_is_counted_and_left_alone(self) -> None:
        tenant = readable_file(self.data / "invented-neighbour" / "example").parent
        findings = self.inspect()
        self.assertEqual(findings, Findings(co_tenants=1))
        result = self.step.check(self.context)
        self.assertEqual(result.disposition, Disposition.CONVERGED)
        self.assertIn(f"{self.data}: 1", result.detail)
        self.assertNotIn(tenant, self.host.listed)
        self.assert_private(tenant.name, findings, result)

    def test_entry_removed_after_listing_is_skipped(self) -> None:
        path = readable_file(self.config / "fleeting")
        self.host.vanish = path
        self.assertEqual(self.inspect(), Findings())
        self.assertFalse(path.exists())

    def test_unreadable_tree_reports_only_the_deepest_named_directory(self) -> None:
        passage = self.local(Path(CERT_PATH).parent)
        denied = directory(passage / "invented-unreadable")
        self.host.denied = denied
        findings = self.inspect()
        self.assertEqual(findings.unreadable, {passage})
        result = self.step.check(self.context)
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn(f"cannot inspect entries under {passage}", result.detail)
        self.assert_private(denied.name, findings, result)

    def test_missing_root_is_named_and_skipped(self) -> None:
        self.config.rmdir()
        self.assertEqual(self.inspect().missing, [self.config])
        result = self.step.check(self.context)
        self.assertEqual(result.disposition, Disposition.CONVERGED)
        self.assertIn(f"{self.config} is absent", result.detail)
        self.assertEqual(self.host.listed, {self.data})


class ListedEntries(unittest.TestCase):
    def test_every_path_has_one_kind_a_reason_and_a_root(self) -> None:
        listed = entries()
        self.assertEqual(len({entry.path for entry in listed}), len(listed))
        for entry in listed:
            with self.subTest(path=entry.path):
                self.assertTrue(entry.reason.strip())
                self.assertTrue(any(root in entry.path.parents for root in ROOTS))

    def test_paths_and_kinds_agree_with_the_owners(self) -> None:
        ci = Path(CI_ROOT)
        frontend = Path(OwuiEnvArtifact.relative_path)
        expected = {
            MODELS_ROOT: "public",
            DATA_MOUNT / "registry": "public",
            DATA_MOUNT / "fast" / "postgres": "held",
            CI_COMPOSE: "public",
            ci / frontend.parent: "public",
            ci / frontend: "closed member",
            ci / API_SERVICE_NAME: "public",
            Path(CI_OPENSEARCH_RENDERED_DIR): "public",
            ci / "openwebui": "public",
            ci / "postgres": "held",
            Path(CI_SPOOL_ROOT): "passage",
            Path(PRODUCTION_RENDERED_DIR): "public",
            ETC_GIDEON / "site.yaml": "public",
            GPU_RECORD_PATH: "public",
            NO_GPU_PATH: "public",
            BUILD_BOX_PATH: "public",
            AGE_RECIPIENT_PATH: "public",
            BACKUP_KNOWN_HOSTS: "public",
            Path(CA_PATH): "public",
            Path(CERT_PATH).parent: "passage",
            Path(CERT_PATH): "public",
        }
        for artifact in ARTIFACTS:
            if artifact.secret:
                expected[Path(PRODUCTION_RENDERED_DIR) / artifact.relative_path] = "closed member"
        self.assertEqual({entry.path: entry.kind for entry in entries()}, expected)

    def test_restore_prefixes_match_both_directories_made_by_restore(self) -> None:
        self.assertEqual(RESTORE_PREFIXES, (restore._FETCH_PREFIX, restore._REPLACED_PREFIX))

    def test_sibling_public_configuration_matches_the_writer(self) -> None:
        ci = Path(CI_ROOT)
        public = {
            entry.path.name for entry in entries()
            if entry.path.parent == ci and entry.kind == "public"
        }
        self.assertEqual(public - cistack_run._PERSISTENT_DIRECTORY_NAMES, cistack_run._RENDERED_NAMES)
        self.assertEqual(public & cistack_run._PERSISTENT_DIRECTORY_NAMES, {"openwebui"})
        env = Path(OwuiEnvArtifact.relative_path)
        self.assertIn(env.name, cistack_run._RENDERED_DIRECTORY_NAMES[str(env.parent)])


class RootsWallContract(unittest.TestCase):
    def test_last_on_every_host_and_runnable_alone(self) -> None:
        step = STEPS[-1]
        self.assertIsInstance(step, RootsWallStep)
        self.assertEqual(step.name, "roots-wall")
        self.assertFalse(step.gpu_host_only)
        self.assertFalse(step.build_box_only)
        self.assertFalse(step.needs_site)
        self.assertEqual(step.requires, ())

    def test_repeated_apply_leaves_the_host_untouched(self) -> None:
        host = FakeHost()
        context = ProvisionContext(host, HOST_LOCK, site=None)
        step = RootsWallStep()
        for _ in range(2):
            step.apply(context)
        self.assertEqual(host.calls, [])
