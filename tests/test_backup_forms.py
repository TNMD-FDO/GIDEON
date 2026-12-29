"""Command forms in backup and restore fixes and next steps."""

import argparse
import contextlib
import io
import os
from dataclasses import asdict, replace
from datetime import timedelta

import test_backup
import test_backup_push
import test_backuproots
import test_backupset
import test_derivedstores
import test_drill
import test_restore
from forms_harness import (
    COMMAND_PREFIXES,
    PLAIN_COMMAND_PREFIXES,
    assert_logs_fix,
    command_form,
    run_entry,
)
from test_index_level import generation

from gideon.host import (
    backup,
    backuproots,
    backupset,
    cas,
    derivedstores,
    drill,
    install,
    pgbackrest,
    protectedcopy,
    report,
    restore,
    upgrade,
)
from gideon.host.render.pgbackrest import CIPHER_REPOSITORY_ROOT, REPOSITORY_PATH
from gideon.host.render.qdrant import QDRANT_SECRET_NAME
from gideon.host.render.stackroots import PRODUCTION_STACK
from gideon.host.report import Problem
from gideon.host.steps.site_dirs import AGE_IDENTITY_PATH, age_identity_fix

_ROOT_SENTENCE = "Run {prefix} {path} as root, for example with sudo."


class BackupForms(test_restore.RenderedRestoreCase):
    """A fix uses the form selected for the current CLI run."""

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(report.set_form_from_environment, os.environ.copy())

    def test_sentences_keep_their_long_form_words(self) -> None:
        def problem_fix(value: backupset.SetRef | Problem) -> str:
            assert isinstance(value, Problem)
            return value.fix

        def derived_missing_secret_fix() -> str:
            value = derivedstores.store_secret(
                test_derivedstores.FakeHost([], secrets_present=False), QDRANT_SECRET_NAME
            )
            assert isinstance(value, Problem)
            return value.fix

        root_prefix = PLAIN_COMMAND_PREFIXES[False]
        worker_phase = next(phase for phase in install._PHASES if phase.name == "worker-verify")
        tag = "v1.2.3-example.1"
        cases = (
            (
                "install worker verify",
                lambda: install._worker_result(worker_phase, 1, test_backup.RENDERED).fix,
                "Do not go live. Run sudo python3 -m gideon logs gideon-worker, "
                "then run sudo python3 -m gideon worker verify by hand. When it passes, re-run install.",
            ),
            (
                "upgrade worker verify",
                lambda: upgrade._worker_verify_fix(tag, test_backup.RENDERED),
                "Run sudo python3 -m gideon logs gideon-worker, then run sudo python3 -m gideon worker verify by hand. "
                f"When it passes, re-run sudo python3 -m gideon upgrade {tag}. "
                f"Run sudo python3 -m gideon upgrade --rollback {tag} only if that hand run fails again.",
            ),
            (
                "rollback worker verify",
                lambda: upgrade._rollback_worker_verify_fix(tag),
                "Do not go live. Follow the fix on worker verify's failed row above, "
                "then run sudo python3 -m gideon worker verify by hand. "
                f"When it passes, re-run sudo python3 -m gideon upgrade --rollback {tag}.",
            ),
            ("rehash", backupset._rehash_fix, "Re-run sudo python3 -m gideon backup run to regenerate the inventory hashes."),
            ("no set", lambda: problem_fix(backupset.select_set(backupset.list_sets(test_backupset.FakeHost()))), "Run sudo python3 -m gideon backup run, then retry."),
            ("unknown label", lambda: problem_fix(backupset.select_set_by_label(backupset.list_sets(test_backupset.FakeHost()), "pre-missing")), "Choose one of them, then retry sudo python3 -m gideon restore --from staging --set <label>."),
            ("root", restore._root_fix, _ROOT_SENTENCE.format(prefix=root_prefix, path="restore --from <staging|target>")),
            ("apply", restore._apply_fix, "Run sudo python3 -m gideon apply, then retry."),
            ("set", restore._set_fix, "Run sudo python3 -m gideon backup run, then retry."),
            ("archive fallback", restore._archive_fallback_fix, "Run sudo python3 -m gideon restore --from staging, then sudo python3 -m gideon apply, then sudo python3 -m gideon backup run --full."),
            ("at fallback", restore._at_fallback_fix, "Run sudo python3 -m gideon backup run --full, then retry with an --at after it or omit --at for the latest state; sudo python3 -m gideon restore --from staging --set <label> restores a passed-over set to its own boundary."),
            ("archive running", restore._archive_running_fix, "Use sudo python3 -m gideon restore --from staging --at <instant> (or omit --at) while Postgres answers. For a cluster that does not answer, stop the stack with docker compose -f /etc/gideon/rendered/compose.yaml down, then run sudo python3 -m gideon restore --from staging --archive-end."),
            ("account", restore._account_fix, "Run sudo python3 -m gideon host provision, then retry."),
            ("push", restore._push_fix, "Run sudo python3 -m gideon backup push, then retry."),
            ("stage", restore._stage_fix, "Run sudo python3 -m gideon apply, then retry."),
            ("seed Docker", restore._docker_fix, "Run sudo python3 -m gideon host provision --only docker-engine, then retry restore."),
            ("seed build", restore._build_fix, "Build and push the built images with python3 -m tools.imagebuild <name> per docs/runbooks/built-images.md §2, then retry restore."),
            ("seed tag", lambda: restore._seed_tag_fix(test_restore.manifest().release), f"Check out tag v{test_restore.manifest().release}, run sudo python3 -m gideon apply to render that tag's Compose file (a registry refusal naming the built images is expected), then retry restore; see docs/runbooks/backup-restore.md §5."),
            ("partial", restore._partial_fix, "Start the whole stack with sudo python3 -m gideon apply, or stop it with docker compose -f /etc/gideon/rendered/compose.yaml down, then retry restore."),
            ("incomplete staging", restore._incomplete_staging_fix, "Run sudo python3 -m gideon backup run to complete a set, or on a rebuilt box stop the stack with docker compose -f /etc/gideon/rendered/compose.yaml down, then retry restore."),
            ("backup root", backup._root_fix, _ROOT_SENTENCE.format(prefix=root_prefix, path="backup run")),
            ("backup apply", backup._apply_fix, "Run sudo python3 -m gideon apply, then retry."),
            ("backup tools", backup._tools_fix, "Run sudo python3 -m gideon host provision --only host-tools, then retry."),
            ("backup recipient", backup._recipient_fix, "Run sudo python3 -m gideon host provision --only age-recipient, then retry."),
            ("backup identity", backup._identity_fix, "Run sudo python3 -m gideon host provision --only age-identity, then retry."),
            ("backup account", backup._account_fix, "Run sudo python3 -m gideon host provision, then retry."),
            ("backup stage", backup._stage_fix, "Run sudo python3 -m gideon apply, then retry."),
            ("push root", backup._push_root_fix, _ROOT_SENTENCE.format(prefix=root_prefix, path="backup push")),
            ("push set", backup._push_set_fix, "Run sudo python3 -m gideon backup run, then retry."),
            ("push tools", backup._push_tools_fix, "Run sudo python3 -m gideon host provision --only host-tools, then retry."),
            ("push stage", backup._push_stage_fix, "Run sudo python3 -m gideon backup push, then retry."),
            ("push check", backup._push_check_fix, "Re-run sudo python3 -m gideon backup push --verify-all; if it fails again, the target's copy is corrupt — check the target's disk per docs/runbooks/office-services-setup.md §3."),
            ("protected push", lambda: protectedcopy.protected_fix("backup push"), "Check the target's protected copies and their schedule per docs/runbooks/office-services-setup.md §3, then re-run sudo python3 -m gideon backup push."),
            ("protected preflight", lambda: protectedcopy.protected_fix("preflight"), "Check the target's protected copies and their schedule per docs/runbooks/office-services-setup.md §3, then re-run sudo python3 -m gideon preflight."),
            ("drill root", drill._root_fix, _ROOT_SENTENCE.format(prefix=root_prefix, path="backup drill")),
            ("drill apply", drill._apply_fix, "Run sudo python3 -m gideon apply, then retry."),
            ("drill tools", drill._tools_fix, "Run sudo python3 -m gideon host provision --only host-tools, then retry."),
            ("drill set", drill._set_fix, "Run sudo python3 -m gideon backup run, then retry."),
            ("drill age", drill._age_fix, "Run sudo python3 -m gideon backup run, then retry."),
            ("drill walk", drill._walk_fix, "Remove the named object's path from the set's copy; where the live store's read refuses it, move that path aside and write its bytes again from their source (docs/runbooks/backup-restore.md §4); then run sudo python3 -m gideon backup run, then retry."),
            ("drill read", drill._read_fix, "Run sudo python3 -m gideon backup run, then retry."),
            ("physical", backuproots._physical_fix, "The fetched or restored tree does not match its manifest; re-run sudo python3 -m gideon backup push --verify-all on the source box, then retry restore."),
            ("store root", backuproots._store_root_fix, "Run sudo python3 -m gideon host provision --only disk-layout, then retry."),
            ("restore mode hold", cas.provision_fix, "Run sudo python3 -m gideon host provision --only disk-layout, then retry."),
            ("derived provision", derivedstores._provision_fix, "Run sudo python3 -m gideon host provision --only disk-layout, then retry."),
            ("derived apply", derived_missing_secret_fix, "Run sudo python3 -m gideon apply, then retry."),
            ("box identity", age_identity_fix, "Delete /etc/gideon/backup_age_identity, keeping no copy under /etc/gideon (only that exact path is excluded from a backup set), and run sudo python3 -m gideon host provision --only age-identity to mint a new one; every earlier set then opens on this box with the office identity alone."),
            ("stanza mismatch", pgbackrest._stanza_mismatch_fix, f"Run sudo python3 -m gideon restore --from staging to restore the cluster this repository belongs to, or move {REPOSITORY_PATH} aside, then re-run apply."),
        )
        for installed in (False, True):
            report.set_installed_form(installed)
            for name, render, long_sentence in cases:
                with self.subTest(installed=installed, sentence=name):
                    expected = (
                        long_sentence.replace(COMMAND_PREFIXES[False], COMMAND_PREFIXES[installed])
                        .replace(root_prefix, PLAIN_COMMAND_PREFIXES[installed])
                    )
                    self.assertEqual(render(), expected)

    def test_backup_identity_refusal_and_held_store_problem_follow_the_form(self) -> None:
        derive = ("age-keygen", "-y", os.fspath(AGE_IDENTITY_PATH))
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                command = "gideon" if installed else "sudo python3 -m gideon"
                identity_fix = (
                    "Delete /etc/gideon/backup_age_identity, keeping no copy under /etc/gideon "
                    "(only that exact path is excluded from a backup set), and run "
                    f"{command} host provision --only age-identity to mint a new one; "
                    "every earlier set then opens on this box with the office identity alone."
                )
                host = test_backup._host()
                host.commands[derive] = [
                    test_backup.result(derive, returncode=1, stderr="DERIVE-CHILD-ERROR")
                ]
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = backup.run_backup_run(
                        argparse.Namespace(), host=host, now=test_backup.NOW
                    )
                self.assertEqual(code, 1)
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(
                    err.getvalue(),
                    f"gideon backup run: box identity cannot be read as an age identity: {AGE_IDENTITY_PATH} (exit 1). Fix: {identity_fix}\n",
                )
                self.assertNotIn("DERIVE-CHILD-ERROR", err.getvalue())

                pin = backupset.ListingPin(f"{test_backuproots.ROOT}.listing", 0, "a" * 64, 0, 0)
                store_host = test_backuproots.FakeHost()
                root = test_backuproots.StoreRestore()._bound(store_host, pin)
                problem = root.put_back(backupset.AccountIds(2000, 2000))
                self.assertIsInstance(problem, Problem)
                assert isinstance(problem, Problem)
                self.assertEqual(
                    problem.problem,
                    f"content-addressed store root is missing: {test_backuproots.SOURCE}",
                )
                self.assertEqual(
                    problem.fix,
                    f"Run {command} host provision --only disk-layout, then retry.",
                )
                self.assertEqual(store_host.calls, [("exists", test_backuproots.SOURCE, {})])
                if installed:
                    self.assertNotIn("python3 -m gideon", err.getvalue() + problem.fix)

    def test_restore_entry_reads_both_forms_before_box_access(self) -> None:
        # The installed wrapper re-executes as root; its non-root refusal is
        # reachable only through this in-process entry test.
        for installed in (True, False):
            with self.subTest(installed=installed):
                code, out, err = run_entry(
                    self, ["restore", "--from", "staging"], installed=installed
                )
                fix = _ROOT_SENTENCE.format(
                    prefix=PLAIN_COMMAND_PREFIXES[installed], path="restore --from <staging|target>"
                )
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertEqual(
                    err,
                    f"gideon restore: root is required. Fix: {fix}\n",
                )

    def test_backup_entries_read_both_forms_before_box_access(self) -> None:
        # The installed wrapper re-executes as root, so these non-root
        # refusals are reachable in the installed form only in-process.
        cases = (
            (["backup", "run"], "backup run"),
            (["backup", "push"], "backup push"),
            (["backup", "drill"], "backup drill"),
        )
        for installed in (True, False):
            for argv, path in cases:
                with self.subTest(installed=installed, path=path):
                    code, out, err = run_entry(self, argv, installed=installed)
                    fix = _ROOT_SENTENCE.format(prefix=PLAIN_COMMAND_PREFIXES[installed], path=path)
                    self.assertEqual(code, 1)
                    self.assertEqual(out, "")
                    self.assertEqual(
                        err,
                        f"gideon {path}: root is required. Fix: {fix}\n",
                    )

    def test_backup_run_and_push_audit_log_reads_in_both_forms(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                backup_host = test_backup._host()
                audit_argv, = (argv for argv in backup_host.commands if "gideon_audit" in argv)
                backup_host.commands[audit_argv] = [test_backup.result(audit_argv, returncode=1)]
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = backup.run_backup_run(argparse.Namespace(), host=backup_host, now=test_backup.NOW)
                self.assertEqual((code, out.getvalue()), (1, ""))
                row, = err.getvalue().splitlines()
                self.assertTrue(row.startswith("gideon backup run: audit writer is unavailable:"), row)
                assert_logs_fix(self, row.partition(" Fix: ")[2], ("postgres",), PRODUCTION_STACK)

                push_host = test_backup_push.host(fail_audit=True)
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = backup.run_backup_push(
                        argparse.Namespace(verify_all=False), host=push_host, now=test_backup_push.NOW,
                        clock=push_host.clock, environ=push_host.environ,
                    )
                self.assertEqual((code, out.getvalue()), (1, ""))
                row, = err.getvalue().splitlines()
                self.assertTrue(row.startswith("gideon backup push: audit writer is unavailable:"), row)
                assert_logs_fix(self, row.partition(" Fix: ")[2], ("postgres",), PRODUCTION_STACK)

    def test_backup_run_push_and_drill_rows_follow_the_form(self) -> None:
        for installed in (False, True):
            report.set_installed_form(installed)
            command = "gideon" if installed else "sudo python3 -m gideon"

            with self.subTest(installed=installed, row="backup precondition"):
                backup_host = test_backup._host()
                backup_host.files.pop(f"{test_backup.RENDERED}/compose.yaml")
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = backup.run_backup_run(
                        argparse.Namespace(), host=backup_host, now=test_backup.NOW
                    )
                self.assertEqual(code, 1)
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(
                    err.getvalue(),
                    f"gideon backup run: rendered Compose file is missing: {test_backup.RENDERED}/compose.yaml. Fix: Run {command} apply, then retry.\n",
                )

            with self.subTest(installed=installed, row="push off-box check"):
                push_host = test_backup_push.host(check_output=f"{CIPHER_REPOSITORY_ROOT}/file: FAILED\n")
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = backup.run_backup_push(
                        argparse.Namespace(verify_all=False),
                        host=push_host,
                        now=test_backup_push.NOW,
                    )
                self.assertEqual(code, 1)
                check_row = next(
                    line for line in out.getvalue().splitlines() if line.startswith("check:")
                )
                self.assertIn("check: refuse —", check_row)
                self.assertIn(
                    f"Fix: Re-run {command} backup push --verify-all; if it fails again, the target's copy is corrupt — check the target's disk per docs/runbooks/office-services-setup.md §3.",
                    check_row,
                )
                if installed:
                    self.assertNotIn("python3 -m gideon", out.getvalue())
                else:
                    self.assertIn("sudo python3 -m gideon", out.getvalue())

            stale = backupset.nightly_label(
                test_drill.NOW - timedelta(hours=protectedcopy.PROTECTED_MAX_AGE_HOURS + 1)
            )
            for state, drill_host in (
                ("unreadable", test_drill.protected_host(None, code=1)),
                ("no-copy", test_drill.protected_host(None)),
                ("stale", test_drill.protected_host(stale)),
            ):
                with self.subTest(installed=installed, row=state):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        self.assertEqual(test_drill.run(drill_host), 1)
                    row, = (line for line in out.getvalue().splitlines() if line.startswith("protected:"))
                    self.assertIn(f"protected: refuse — {state}", row)
                    self.assertTrue(row.endswith(f"then re-run {command} backup drill."), row)

            with self.subTest(installed=installed, row="drill missing set"):
                drill_host = test_drill.FakeHost()
                drill_host.files.pop(
                    os.path.join(
                        backupset.set_dir(test_drill.SET_LABEL), backupset.MANIFEST_NAME
                    )
                )
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = test_drill.run(drill_host)
                self.assertEqual(code, 1)
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(
                    err.getvalue(),
                    f"gideon backup drill: no complete local backup set is available. Fix: Run {command} backup run, then retry.\n",
                )

    def test_index_build_and_promote_next_lines_follow_both_command_forms(self) -> None:
        row = generation("live")
        for installed in (False, True):
            report.set_installed_form(installed)
            command = COMMAND_PREFIXES[installed]
            for has_ids in (True, False):
                with self.subTest(installed=installed, has_ids=has_ids):
                    value = test_restore.manifest()
                    if has_ids:
                        value = replace(value, gideon_ids=test_restore.DEFAULT_GIDEON_IDS)
                    fake = test_restore.make_host(
                        manifest_value=value, generations=(asdict(row),),
                        index_counts={
                            "opensearch": {row.gen_id: row.counts["indexed"] + row.counts["present"]},
                            "qdrant": {row.gen_id: None},
                        },
                    )
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        code = restore.run_restore(
                            argparse.Namespace(source="staging", at=None),
                            host=fake, now=test_restore.NOW,
                        )
                    self.assertEqual(code, 0, out.getvalue())
                    commands = [
                        "apply",
                        f"index build {row.collection} --lockfile {row.corpus_lockfile}",
                        f"index promote {row.gen_id}",
                        "backup run --full",
                    ]
                    if not has_ids:
                        commands.insert(0, "host provision")
                    self.assertEqual(
                        [line for line in out.getvalue().splitlines() if line.startswith("Next:")],
                        [f"Next: {command} {path}" for path in commands],
                    )
                    if installed:
                        self.assertNotIn("python3 -m gideon", out.getvalue())

    def test_at_passed_over_clause_and_refusal_follow_both_command_forms(self) -> None:
        for installed in (False, True):
            report.set_installed_form(installed)
            command = "gideon" if installed else "sudo python3 -m gideon"
            for reaches in (True, False):
                with self.subTest(installed=installed, reaches=reaches):
                    fake = test_restore.forked_sets_host()
                    newer, older = backupset.list_sets(fake)
                    assert newer.manifest is not None and older.manifest is not None
                    assert newer.finished is not None
                    if not reaches:
                        fake.running = True
                        fake.backups[older.manifest.pgbackrest_label] = (1, "0/5000000")
                    code, output, errors = self.run_restore(fake, at=newer.finished.isoformat())
                    self.assertEqual(code, 0 if reaches else 1, output + errors)
                    self.assertEqual(errors, "")
                    passed = "; ".join(
                        f"set {ref.label}: backup {ref.manifest.pgbackrest_label} "
                        "on timeline 1 cannot reach timeline 2 — "
                        f"{command} restore --from staging --set {ref.label} "
                        "restores it to its own boundary"
                        for ref in ((newer,) if reaches else (newer, older))
                        if ref.manifest is not None
                    )
                    if reaches:
                        expected = (
                            f"select: ok — source=staging; set={older.label}; "
                            f"at={newer.finished.isoformat()}; backup={older.manifest.pgbackrest_label}; "
                            f"timeline=1; latest_timeline=2; passed over: {passed}"
                        )
                    else:
                        expected = (
                            "select: refuse — no complete backup set finished by --at "
                            f"reaches latest timeline 2; newest set={newer.label}; "
                            f"backup={newer.manifest.pgbackrest_label}; timeline=1; passed over: {passed} "
                            f"Fix: Run {command} backup run --full, then retry with an --at after it "
                            "or omit --at for the latest state; "
                            f"{command} restore --from staging --set <label> restores a "
                            "passed-over set to its own boundary."
                        )
                        self._assert_not_stopped(fake)
                    self.assertEqual(self._row(output, "select"), expected)
                    if installed:
                        self.assertNotIn("python3 -m gideon", output)

    def test_select_refusal_and_next_steps_follow_the_command_form(self) -> None:
        for installed in (False, True):
            report.set_installed_form(installed)
            command = COMMAND_PREFIXES[installed]
            with self.subTest(installed=installed, row="select"):
                fake = test_restore.make_host()
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = restore.run_restore(
                        argparse.Namespace(source="staging", at=None, set="pre-missing"),
                        host=fake,
                        now=test_restore.NOW,
                    )
                self.assertEqual(code, 1)
                self.assertEqual(
                    out.getvalue(),
                    f"select: refuse — No complete backup set is named pre-missing; the complete sets are: {test_restore.LOCAL_SET}. Fix: Choose one of them, then retry {command} restore --from staging --set <label>.\n",
                )
                self.assertFalse(any(call[0][-1] == "down" for call in fake.calls))
            for has_ids in (True, False):
                with self.subTest(installed=installed, has_ids=has_ids):
                    value = test_restore.manifest()
                    if has_ids:
                        value = replace(value, gideon_ids=test_restore.DEFAULT_GIDEON_IDS)
                    fake = test_restore.make_host(manifest_value=value)
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        code = restore.run_restore(
                            argparse.Namespace(source="staging", at=None),
                            host=fake,
                            now=test_restore.NOW,
                        )
                    self.assertEqual(code, 0, out.getvalue())
                    output = out.getvalue()
                    commands = ["apply", "backup run --full"]
                    if not has_ids:
                        commands.insert(0, "host provision")
                    self.assertEqual(
                        [line for line in output.splitlines() if line.startswith("Next:")],
                        [f"Next: {command} {path}" for path in commands],
                    )
                    if installed:
                        self.assertNotIn("python3 -m gideon", output)
                    else:
                        self.assertIn("sudo python3 -m gideon", output)
