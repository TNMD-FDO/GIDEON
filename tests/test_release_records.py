"""The public and private release indexes, README's tag, and unreleased record.

Each release file belongs to one index, with each linked line targeting its
release note and the public index following the export boundary. The release
derives the public index and README tag from `gideon.__version__` and the
release files. The unreleased record carries a plan or note reference beside
the ticket and review.
"""

from __future__ import annotations

import re
import tempfile
import unittest
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from gideon import __version__
from tools.exportboundary import absent_from_export, is_excluded

ROOT = Path(__file__).resolve().parent.parent
INDEX_PATH = Path("CHANGELOG.md")
README_PATH = Path("README.md")
CHANGELOG_ROOT = Path("docs/2-changelog")
PRIVATE_INDEX_PATH = CHANGELOG_ROOT / "index-before-v0.4.0.md"
RELEASE_NOTES_ROOT = Path("docs/release-notes")
PRIVATE_NOTE_LINK_PREFIX = f"../{RELEASE_NOTES_ROOT.name}/"
NOTE_LINK_BOUNDARY = (0, 2, 0)
_CHANGELOG_NAME = re.compile(r"^w\d+_v(?P<version>\d+\.\d+\.\d+)\.md$")
_TICKET_PHRASE = re.compile(r"(?:^|\s+)\((?:(?:[a-z][a-z0-9-]*|[A-Z]+)\s+)?\d+\)$")
_TITLE = re.compile(
    r"^# Changelog - Week [^,]+, (?P<date>\d{2}-\d{2}-\d{4}), V\. "
    r"(?P<version>\d+\.\d+\.\d+)$"
)
_UNRELEASED_LINE = re.compile(
    r"^- \*\*(?:(?P<effort>[a-z][a-z0-9-]*) ticket \d+|hotfix)\*\* — \S(?:.*\S)?"
    r" — (?:plan (?:`(?P<plan>docs/1-plans/[^`/]+\.plan\.md)`|none)"
    r"|note `(?P<note>\.scratch/[a-z][a-z0-9-]*/issues/[0-9]{2}-[^`/]+\.md)`)"
    r" — review (?:`(?P<review>docs/3-code-review/CR_w\d+_[^`/]+\.md)`|none)"
    r" \((?:Codex loop, (?:1 round|(?:[2-9]|[1-9]\d+) rounds|rounds unrecorded)"
    r" -> (?:APPROVED(?: with observations)?|NEEDS REVISION)|review skipped)\)$"
)


@dataclass(frozen=True, slots=True)
class Finding:
    """One actionable finding: the path, the line, the problem, the fix."""

    path: Path
    line: int
    problem: str
    fix: str


def _index_line_pattern(link_prefix: str) -> re.Pattern[str]:
    return re.compile(
        r"^- (?:\[v(?P<link_version>\d+\.\d+\.\d+)\]"
        rf"\((?P<target>{re.escape(link_prefix)}v"
        r"(?P<file_version>\d+\.\d+\.\d+)\.md)\)"
        r"|v(?P<text_version>\d+\.\d+\.\d+))"
        r" — (?P<date>\d{4}-\d{2}-\d{2}) — "
        r"(?P<phrase>\S(?:.*\S)?)$"
    )


def _release_files(root: Path) -> list[str]:
    directory = root / CHANGELOG_ROOT
    if not directory.is_dir():
        return []
    return [
        path.relative_to(root).as_posix()
        for path in sorted(directory.iterdir())
        if path.is_file() and _CHANGELOG_NAME.fullmatch(path.name) is not None
    ]


def _version_tuple(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.split("."))


def _title_date(root: Path, target: str) -> date | None:
    lines = (root / target).read_text(encoding="utf-8").splitlines()
    match = _TITLE.fullmatch(lines[0]) if lines else None
    if match is None:
        return None
    return datetime.strptime(match.group("date"), "%d-%m-%Y").replace(tzinfo=UTC).date()


def _index_for_version(version: str, *, linked: bool) -> Path:
    note = RELEASE_NOTES_ROOT / f"v{version}.md"
    return PRIVATE_INDEX_PATH if not linked or is_excluded(note.as_posix()) else INDEX_PATH


def _check_index(
    root: Path,
    index: Path,
    link_prefix: str,
    changelog_by_version: dict[str, str] | None,
    seen: set[str],
) -> list[Finding]:
    path = root / index
    if index == PRIVATE_INDEX_PATH and not path.is_file():
        return [Finding(index, 1, "private index is missing", f"Restore {index}")]
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    pattern = _index_line_pattern(link_prefix)
    found: list[Finding] = []
    previous: tuple[int, ...] | None = None
    for number, line in enumerate(text.splitlines(), 1):
        if not line.startswith("- "):
            continue
        match = pattern.fullmatch(line)
        if match is None:
            found.append(
                Finding(
                    index,
                    number,
                    "index line does not match the fixed shape",
                    f"Write a dash, the tag linked as {link_prefix}v<version>.md from v0.2.0 "
                    "or as text below it, an ISO date, and a non-empty phrase",
                )
            )
            continue
        target = match.group("target")
        if _TICKET_PHRASE.search(match.group("phrase")) is not None:
            found.append(
                Finding(
                    index,
                    number,
                    "index phrase ends in a ticket citation",
                    "Drop the parenthetical; the release commit's subject keeps the ticket",
                )
            )
        linked = target is not None
        version = match.group("file_version") or match.group("text_version")
        assert version is not None
        if version in seen:
            found.append(
                Finding(
                    index,
                    number,
                    f"v{version} has a duplicate index line",
                    f"Keep one line for v{version} across the two indexes",
                )
            )
        seen.add(version)
        current = _version_tuple(version)
        expected_index = _index_for_version(version, linked=linked)
        if index != expected_index:
            found.append(
                Finding(
                    index,
                    number,
                    f"v{version} belongs in {expected_index}",
                    f"Move the line to {expected_index} using that index's entry form",
                )
            )
        if linked and match.group("link_version") != version:
            found.append(Finding(index, number, "linked tag version differs from its target filename", "Make the link text use the target filename's version"))
        if previous is not None and current >= previous:
            found.append(Finding(index, number, "index lines are not newest first by version tuple", "Sort the release lines in descending version order"))
        previous = current
        if target is not None:
            if current < NOTE_LINK_BOUNDARY:
                found.append(Finding(index, number, "linked index line is below the v0.2.0 release-note boundary", "Use the plain-text tag shape for releases before v0.2.0"))
            if not (path.parent / target).is_file():
                found.append(Finding(index, number, f"index target {target} does not exist", f"Create the release note or remove its index line for {target}"))
        elif current >= NOTE_LINK_BOUNDARY:
            expected_index = _index_for_version(version, linked=True)
            found.append(Finding(index, number, "plain-text index line is at or above the v0.2.0 release-note boundary", f"Link the tag to its release note in {expected_index}"))
        if changelog_by_version is None:
            continue
        changelog_target = changelog_by_version.get(version)
        if changelog_target is None:
            found.append(Finding(index, number, "no release file for this line", "Add the changelog file for the indexed version"))
            continue
        title_date = _title_date(root, changelog_target)
        if title_date is None:
            found.append(Finding(index, number, f"release file {changelog_target} has no title in the changelog shape", "Restore the release file's title line with its release date"))
        elif title_date != date.fromisoformat(match.group("date")):
            found.append(Finding(index, number, "index date differs from the target title date", "Copy the date derived from the target file's title"))
    if index == INDEX_PATH:
        preamble = text.partition("\n- ")[0]
        if "## Breaking" not in preamble or "upgrade" not in preamble:
            found.append(Finding(index, 1, "preamble does not name the Breaking section and upgrade command", "State that ## Breaking is printed by upgrade before a major refusal"))
    return found


def index_findings(root: Path) -> list[Finding]:
    """Check each index and account for each release file across both."""

    changelog_by_version: dict[str, str] | None = None
    if not absent_from_export(CHANGELOG_ROOT, root):
        changelog_by_version = {}
        for target in _release_files(root):
            match = _CHANGELOG_NAME.fullmatch(Path(target).name)
            assert match is not None
            changelog_by_version[match.group("version")] = target

    seen: set[str] = set()
    found = _check_index(root, INDEX_PATH, f"{RELEASE_NOTES_ROOT.as_posix()}/", changelog_by_version, seen)
    if changelog_by_version is None:
        return found
    found.extend(
        _check_index(root, PRIVATE_INDEX_PATH, PRIVATE_NOTE_LINK_PREFIX, changelog_by_version, seen)
    )
    for version, target in changelog_by_version.items():
        if version not in seen:
            index = _index_for_version(version, linked=_version_tuple(version) >= NOTE_LINK_BOUNDARY)
            found.append(
                Finding(
                    index,
                    1,
                    f"{target} has no index line",
                    f"Add one fixed-shape line for {target} to {index}",
                )
            )
    return found


def render(items: list[Finding]) -> str:
    """Render every finding as one actionable line."""

    return "\n".join(f"{item.path}:{item.line}: {item.problem}. Fix: {item.fix}" for item in items)


_PREAMBLE = "The release record.\n\nA major release has a ## Breaking section, and gideon upgrade reads it.\n"


def _version(offset: int = 0) -> str:
    return f"91.82.{73 - offset}"


def _release(root: Path, version: str, when: date) -> str:
    week = when.isocalendar().week
    path = root / CHANGELOG_ROOT / f"w{week}_v{version}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# Changelog - Week {week}, {when:%d-%m-%Y}, V. {version}\n", encoding="utf-8")
    return path.relative_to(root).as_posix()


def _note(root: Path, version: str) -> str:
    path = root / RELEASE_NOTES_ROOT / f"v{version}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("synthetic release note\n", encoding="utf-8")
    return path.relative_to(root).as_posix()


def _line(version: str, target: str, when: date) -> str:
    return f"- [v{version}]({target}) — {when:%Y-%m-%d} — synthetic release"


def _index(
    root: Path, lines: list[str], preamble: str | None = None, *, index: Path = INDEX_PATH
) -> None:
    if preamble is None:
        preamble = _PREAMBLE if index == INDEX_PATH else "# Fictitious private index\n\n"
    (root / index).write_text(preamble + "\n".join(lines) + "\n", encoding="utf-8")


class ReleaseRecords(unittest.TestCase):
    """The committed tree is clean, and each index rule fires on a seeded tree."""

    def test_committed_index_is_derived_from_the_release_files(self) -> None:
        self.assertEqual(render(index_findings(ROOT)), "")

    def test_committed_readme_tag_equals_the_version(self) -> None:
        text = (ROOT / README_PATH).read_text(encoding="utf-8")
        self.assertEqual(text.count(f"this tree is `v{__version__}`"), 1)

    def test_unreleased_record_shape_and_index_exclusion(self) -> None:
        if absent_from_export(CHANGELOG_ROOT, ROOT):
            self.skipTest("The changelog directory is absent from the export")
        relative = CHANGELOG_ROOT / "unreleased.md"
        targets = re.findall(r"\]\(([^)]+)\)", (ROOT / INDEX_PATH).read_text(encoding="utf-8"))
        self.assertNotIn(relative.as_posix(), targets)
        self.assertNotIn(relative.as_posix(), _release_files(ROOT))
        self.assert_unreleased_bullets(ROOT)

    def assert_unreleased_bullets(self, root: Path) -> None:
        """Validate real and seeded records with the same path-existence rule."""

        relative = CHANGELOG_ROOT / "unreleased.md"
        path = root / relative
        if not path.is_file():
            return
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertTrue(lines, f"{relative}: write # Unreleased as the title")
        self.assertEqual(lines[0], "# Unreleased")
        for number, line in enumerate(lines[1:], 2):
            if not line.lstrip().startswith(("- ", "* ", "+ ")):
                continue
            match = _UNRELEASED_LINE.fullmatch(line)
            self.assertIsNotNone(match, f"{relative}:{number}: malformed unreleased bullet")
            assert match is not None
            for target in (match.group("plan") or match.group("note"), match.group("review")):
                if target is not None:
                    self.assertTrue((root / target).is_file(), f"{relative}:{number}: missing {target}")

    def test_seeded_unreleased_none_fields_pass_without_files(self) -> None:
        plan = "docs/1-plans/fixture.plan.md"
        review = "docs/3-code-review/CR_w7_fixture.md"
        cases = [
            ("hotfix", "none", "none", "review skipped"),
            ("fiction ticket 01", "none", "none", "review skipped"),
            ("fiction ticket 01", f"`{plan}`", "none", "review skipped"),
            ("fiction ticket 01", "none", f"`{review}`", "Codex loop, 1 round -> APPROVED"),
            ("fiction ticket 01", f"`{plan}`", f"`{review}`", "Codex loop, 2 rounds -> APPROVED"),
        ]
        for label, plan_field, review_field, verdict in cases:
            with self.subTest(plan=plan_field, review=review_field), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / CHANGELOG_ROOT / "unreleased.md"
                path.parent.mkdir(parents=True)
                path.write_text(
                    f"# Unreleased\n\n- **{label}** — fictitious correction; nothing recreated"
                    f" — plan {plan_field} — review {review_field} ({verdict})\n",
                    encoding="utf-8",
                )
                for field in (plan_field, review_field):
                    if field != "none":
                        target = root / field.strip("`")
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text("Fictitious document.\n", encoding="utf-8")
                self.assert_unreleased_bullets(root)
                self.assertFalse((root / "none").exists())

    def test_seeded_unreleased_malformed_none_bullets_fail(self) -> None:
        valid = "- **hotfix** — fictitious correction — plan none — review none (review skipped)"
        cases = [
            valid.replace("plan none", "plan `none`"),
            valid.replace("review none", "review `none`"),
            valid.replace("plan none", "plan missing"),
            valid.replace("review none", "review missing"),
            valid.replace(" — plan none", ""),
            valid.replace(" — review none", ""),
            valid.replace(" (review skipped)", ""),
            valid.replace("review skipped", "approved"),
            valid.replace("**hotfix**", "**fiction**"),
            valid.replace("**hotfix**", "**fiction ticket**"),
        ]
        for bullet in cases:
            with self.subTest(bullet=bullet), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / CHANGELOG_ROOT / "unreleased.md"
                path.parent.mkdir(parents=True)
                path.write_text(f"# Unreleased\n\n{bullet}\n", encoding="utf-8")
                with self.assertRaisesRegex(AssertionError, "malformed unreleased bullet"):
                    self.assert_unreleased_bullets(root)

    def test_seeded_unreleased_paths_still_have_to_exist(self) -> None:
        for field, target in [
            ("plan", "docs/1-plans/missing.plan.md"),
            ("review", "docs/3-code-review/CR_w7_missing.md"),
        ]:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                bullet = "- **hotfix** — fictitious correction — plan none — review none (review skipped)"
                bullet = bullet.replace(f"{field} none", f"{field} `{target}`")
                path = root / CHANGELOG_ROOT / "unreleased.md"
                path.parent.mkdir(parents=True)
                path.write_text(f"# Unreleased\n\n{bullet}\n", encoding="utf-8")
                with self.assertRaisesRegex(AssertionError, "missing " + re.escape(target)):
                    self.assert_unreleased_bullets(root)

    def test_unreleased_grammar_accepts_a_plan_or_ticket_note(self) -> None:
        prefix = "- **fixture ticket 01** — Fictitious change"
        suffix = " — review `docs/3-code-review/CR_w1_fictitious-change.md` (review skipped)"
        plan = "docs/1-plans/fictitious-change.plan.md"
        note = ".scratch/fixture/issues/01-fictitious-change.md"
        for field, target, unset in (("plan", plan, "note"), ("note", note, "plan")):
            with self.subTest(reference=field):
                match = _UNRELEASED_LINE.fullmatch(f"{prefix} — {field} `{target}`{suffix}")
                self.assertIsNotNone(match)
                assert match is not None
                self.assertEqual(match.group(field), target)
                self.assertIsNone(match.group(unset))

        for reference in ("", " — note `docs/1-plans/01-fictitious-change.md`"):
            with self.subTest(invalid_reference=reference):
                self.assertIsNone(_UNRELEASED_LINE.fullmatch(f"{prefix}{reference}{suffix}"))

    def test_each_index_rule_fires_on_a_seeded_tree(self) -> None:
        today = datetime.now(UTC).date()
        newest, older = _version(), _version(1)
        cases: list[tuple[str, list[str], str]] = [
            ("missing line", [], "has no index line"),
            ("duplicate line", ["same", "same"], "has a duplicate index line"),
            ("malformed line", ["- docs/2-changelog/nothing.md"], "does not match the fixed shape"),
            ("worded ticket phrase", [_line(newest, "newest", today).replace("synthetic release", "fictitious update (example 23)")], "index phrase ends in a ticket citation"),
            ("abbreviated ticket phrase", [_line(newest, "newest", today).replace("synthetic release", "fictitious update (GT 23)")], "index phrase ends in a ticket citation"),
            ("bare ticket phrase", [_line(newest, "newest", today).replace("synthetic release", "fictitious update (23)")], "index phrase ends in a ticket citation"),
            ("missing target", [_line(older, f"docs/release-notes/v{older}.md", today)], "does not exist"),
            ("link version", [_line(older, "newest", today)], "differs from its target filename"),
            ("order", ["older-line", "same"], "not newest first"),
            ("stale date", [_line(newest, "newest", today + timedelta(days=1))], "differs from the target title date"),
            ("preamble", ["same"], "does not name the Breaking section"),
        ]
        for name, lines, expected in cases:
            with self.subTest(rule=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                _release(root, newest, today)
                if name == "order":
                    _release(root, older, today)
                note_target = _note(root, newest)
                older_note_target = _note(root, older) if name == "order" else ""
                filled = [
                    _line(newest, note_target, today) if line == "same"
                    else _line(older, older_note_target, today) if line == "older-line"
                    else line.replace("newest", note_target)
                    for line in lines
                ]
                _index(root, filled, "The release record.\n" if name == "preamble" else _PREAMBLE)
                _index(root, [], index=PRIVATE_INDEX_PATH)
                rendered = render(index_findings(root))
                self.assertIn(expected, rendered, rendered)
                self.assertTrue(all(". Fix: " in line for line in rendered.splitlines()), rendered)

        omitted, early = "0.3.701", "0.1.901"
        omitted_public = _line(omitted, f"{RELEASE_NOTES_ROOT}/v{omitted}.md", today)
        omitted_private = _line(omitted, f"{PRIVATE_NOTE_LINK_PREFIX}v{omitted}.md", today)
        newest_public = _line(newest, f"{RELEASE_NOTES_ROOT}/v{newest}.md", today)
        newest_private = _line(newest, f"{PRIVATE_NOTE_LINK_PREFIX}v{newest}.md", today)
        early_line = f"- v{early} — {today:%Y-%m-%d} — synthetic release"
        private_cases: list[tuple[str, str, list[str], list[str] | None, Path, str]] = [
            ("omitted note named in public", omitted, [omitted_public], [],
             INDEX_PATH, f"belongs in {PRIVATE_INDEX_PATH}"),
            ("kept note named in private", newest, [], [newest_private],
             PRIVATE_INDEX_PATH, f"belongs in {INDEX_PATH}"),
            ("plain-text line in public", early, [early_line], [],
             INDEX_PATH, f"belongs in {PRIVATE_INDEX_PATH}"),
            ("duplicate across indexes", newest, [newest_public], [newest_private],
             PRIVATE_INDEX_PATH, "has a duplicate index line"),
            ("missing private target", omitted, [], [omitted_private],
             PRIVATE_INDEX_PATH, "does not exist"),
            ("public link form in private", omitted, [], [omitted_public],
             PRIVATE_INDEX_PATH, "does not match the fixed shape"),
            ("private link form in public", omitted, [omitted_private], [],
             INDEX_PATH, "does not match the fixed shape"),
            ("missing private index", newest, [newest_public], None,
             PRIVATE_INDEX_PATH, "private index is missing"),
        ]
        for name, version, public_lines, private_lines, index, expected in private_cases:
            with self.subTest(rule=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                _release(root, version, today)
                if name != "missing private target":
                    _note(root, version)
                _index(root, public_lines)
                if private_lines is not None:
                    _index(root, private_lines, index=PRIVATE_INDEX_PATH)
                items = index_findings(root)
                self.assertTrue(
                    any(item.path == index and expected in item.problem for item in items),
                    render(items),
                )

    def test_pre_0_2_0_text_shape_is_accepted(self) -> None:
        today = datetime.now(UTC).date()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _release(root, "0.1.9", today)
            _index(root, [])
            _index(root, [f"- v0.1.9 — {today:%Y-%m-%d} — synthetic release"], index=PRIVATE_INDEX_PATH)
            self.assertEqual(index_findings(root), [])

    def test_linked_note_and_shape_boundaries_are_enforced(self) -> None:
        today = datetime.now(UTC).date()
        with self.subTest(case="linked note missing"), tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _release(root, "0.2.0", today)
            _index(root, [_line("0.2.0", "docs/release-notes/v0.2.0.md", today)])
            self.assertIn("index target docs/release-notes/v0.2.0.md does not exist", render(index_findings(root)))

        with self.subTest(case="linked line below boundary"), tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _release(root, "0.1.9", today)
            note = _note(root, "0.1.9")
            _index(root, [_line("0.1.9", note, today)])
            self.assertIn("linked index line is below", render(index_findings(root)))

        with self.subTest(case="text line at boundary"), tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _release(root, "0.2.0", today)
            _index(root, [f"- v0.2.0 — {today:%Y-%m-%d} — synthetic release"])
            self.assertIn("plain-text index line is at or above", render(index_findings(root)))

    def test_export_tree_skips_absent_changelog_reads(self) -> None:
        today = datetime.now(UTC).date()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            note = _note(root, "0.2.0")
            _index(root, [_line("0.2.0", note, today)])
            self.assertTrue(absent_from_export(CHANGELOG_ROOT, root))
            self.assertEqual(index_findings(root), [])
            omitted = "0.3.701"
            _index(root, [_line(omitted, f"{RELEASE_NOTES_ROOT}/v{omitted}.md", today)])
            self.assertIn(f"belongs in {PRIVATE_INDEX_PATH}", render(index_findings(root)))


if __name__ == "__main__":
    unittest.main()
