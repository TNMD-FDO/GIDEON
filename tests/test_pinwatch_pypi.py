"""Contracts for the PyPI Index API reader used by the pin watch."""

import json
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from tools.pinwatch import pypi
from tools.pinwatch.fetch import FetchError, Response

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "pinwatch" / "pypi" / "starlette.json"
DATEUTIL_FIXTURE = (
    ROOT / "tests" / "fixtures" / "pinwatch" / "pypi" / "python-dateutil.json"
)
REGEX_FIXTURE = ROOT / "tests" / "fixtures" / "pinwatch" / "pypi" / "regex.json"
PROJECT = "fictitious-project"


class DictFetcher:
    """Return recorded responses and retain every request made by the reader."""

    def __init__(self, responses: Mapping[str, Response]) -> None:
        self.responses = dict(responses)
        self.calls: list[tuple[str, Mapping[str, str] | None, str]] = []

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        method: str = "GET",
    ) -> Response:
        self.calls.append((url, headers, method))
        return self.responses[url]


def response(body: object, *, status: int = 200) -> Response:
    if isinstance(body, bytes):
        encoded = body
    elif isinstance(body, str):
        encoded = body.encode()
    else:
        encoded = json.dumps(body).encode()
    return Response(status, {}, encoded)


def file_entry(
    version: str,
    *,
    yanked: object = False,
    include_yanked: bool = True,
    suffix: str = ".tar.gz",
) -> dict[str, object]:
    entry: dict[str, object] = {"filename": f"{PROJECT}-{version}{suffix}"}
    if include_yanked:
        entry["yanked"] = yanked
    return entry


def index_reply(
    versions: list[object],
    files: list[object],
    *,
    api_version: object = "1.0",
    status: object | None = None,
) -> dict[str, object]:
    reply: dict[str, object] = {
        "meta": {"api-version": api_version},
        "versions": versions,
        "files": files,
    }
    if status is not None:
        reply["project-status"] = status
    return reply


class StableVersionContracts(unittest.TestCase):
    def test_order_and_pep_440_normalization(self) -> None:
        texts = ("1.0", "1.0.post1", "2.0", "1!0.0")
        parsed = [pypi.StableVersion.parse(text) for text in texts]
        self.assertTrue(all(version is not None for version in parsed))
        ordered = sorted(
            zip(texts, parsed, strict=True),
            key=lambda item: cast(pypi.StableVersion, item[1]),
        )
        self.assertEqual(
            [text for text, _version in ordered],
            ["1.0", "1.0.post1", "2.0", "1!0.0"],
        )
        self.assertEqual(
            pypi.StableVersion.parse("1.0"),
            pypi.StableVersion.parse("1.0.0"),
        )
        self.assertEqual(
            pypi.StableVersion.parse("V01.00"),
            pypi.StableVersion.parse("1.0"),
        )
        self.assertEqual(
            pypi.StableVersion.parse("1.0-post1"),
            pypi.StableVersion.parse("1.0.POST1"),
        )
        self.assertEqual(
            pypi.StableVersion.parse("1.0_rev1"),
            pypi.StableVersion.parse("1.0.post1"),
        )

    def test_pre_dev_local_post_pre_and_junk_are_not_stable(self) -> None:
        for text in (
            "1.0a1",
            "1.0b1",
            "1.0rc1",
            "1.0.dev1",
            "1.0+local",
            "1.0rc1.post1",
            "not-a-version",
        ):
            with self.subTest(version=text):
                self.assertIsNone(pypi.StableVersion.parse(text))


class VersionOrderContracts(unittest.TestCase):
    def test_pep_440_order_and_stable_version_agreement(self) -> None:
        """PEP 440's suffix-order summary defines the full version order."""

        example = (
            "1.dev0",
            "1.0.dev456",
            "1.0a1",
            "1.0a2.dev456",
            "1.0a12.dev456",
            "1.0a12",
            "1.0b1.dev456",
            "1.0b2",
            "1.0b2.post345.dev456",
            "1.0b2.post345",
            "1.0rc1.dev456",
            "1.0rc1",
            "1.0",
            "1.0+abc.5",
            "1.0+abc.7",
            "1.0+5",
            "1.0.post456.dev34",
            "1.0.post456",
            "1.0.15",
            "1.1.dev1",
            "1!0.0",
        )
        local_parts = (
            "9000.0",
            "9000.0+abc",
            "9000.0+abc.a",
            "9000.0+abc.b",
            "9000.0+abc.2",
            "9000.0+abc.10",
            "9000.0+def",
            "9000.0+2",
            "9000.0+10",
        )
        for texts in (example, local_parts):
            with self.subTest(versions=texts):
                for text in texts:
                    self.assertIsNotNone(pypi.version_order(text))
                self.assertEqual(
                    sorted(
                        texts[::2] + texts[1::2],
                        key=lambda text: cast(tuple, pypi.version_order(text)),
                    ),
                    list(texts),
                )
                for lower, upper in zip(texts[:-1], texts[1:], strict=True):
                    lower_order = pypi.version_order(lower)
                    upper_order = pypi.version_order(upper)
                    assert lower_order is not None
                    assert upper_order is not None
                    self.assertLess(lower_order, upper_order)

        for text in ("1.0.0", "v1.0"):
            with self.subTest(equal=text):
                self.assertEqual(pypi.version_order(text), pypi.version_order("1.0"))
        self.assertIsNone(pypi.version_order("not-a-version"))

        stable_texts = ("2.0", "1!0.0", "1.0.post1", "1.0")
        self.assertEqual(
            sorted(
                stable_texts,
                key=lambda text: cast(tuple, pypi.version_order(text)),
            ),
            sorted(
                stable_texts,
                key=lambda text: cast(pypi.StableVersion, pypi.StableVersion.parse(text)),
            ),
        )


class AttributionContracts(unittest.TestCase):
    def test_distribution_filename_attribution(self) -> None:
        cases = (
            ("two-word-9000.1.0-py3-none-any.whl", "9000.1.0"),
            ("two-word-9000.1.0-1-py3-none-any.whl", "9000.1.0"),
            ("two-word-9000.1.0.tar.gz", "9000.1.0"),
            ("two-word-9000.1.0.zip", "9000.1.0"),
            ("two-word-9000.1.tar.gz", "9000.1"),
            ("two-word-9000.10.tar.gz", "9000.10"),
            ("two_word-9000.1.0.tar.gz", "9000.1.0"),
            ("two.word-9000.1.0.tar.gz", "9000.1.0"),
            ("TWO_WORD-9000.1.0.TAR.GZ", "9000.1.0"),
            ("foreign-project-9000.1.0.tar.gz", None),
            ("two-word-9000.1.0.exe", None),
        )
        for filename, expected in cases:
            with self.subTest(filename=filename):
                self.assertEqual(
                    pypi.version_from_filename(filename, "two-word"), expected
                )


class WheelReaderContracts(unittest.TestCase):
    filename = "fictitious_project-1.0-py3-none-any.whl"
    url = f"{pypi.PYPI_INDEX_ROOT}/{PROJECT}/"

    def test_exact_filename_and_normalized_request(self) -> None:
        digest = "ab12" * 16
        wheel = {"filename": self.filename, "hashes": {"sha256": digest}}
        fetcher = DictFetcher({self.url: response(index_reply(["1.0"], [wheel]))})
        result = pypi.pypi_wheel(fetcher, "Fictitious._Project", self.filename)
        self.assertEqual(result, pypi.WheelDigest(True, False, digest))
        self.assertEqual(fetcher.calls, [(self.url, {"Accept": pypi.PYPI_ACCEPT}, "GET")])
        self.assertEqual(
            pypi.pypi_wheel(fetcher, PROJECT, self.filename.upper()),
            pypi.WheelDigest(False, False, None),
        )

    def test_yanked_flag_and_reason(self) -> None:
        for yanked in (True, "broken wheel"):
            with self.subTest(yanked=yanked):
                wheel = {"filename": self.filename, "yanked": yanked}
                fetcher = DictFetcher({self.url: response(index_reply(["1.0"], [wheel]))})
                self.assertEqual(
                    pypi.pypi_wheel(fetcher, PROJECT, self.filename),
                    pypi.WheelDigest(True, True, None),
                )

    def test_missing_or_malformed_digest_keeps_the_listing(self) -> None:
        cases: tuple[object, ...] = (
            None,
            [],
            {},
            {"sha256": 7},
            {"sha256": "abc"},
            {"sha256": "A" * 64},
            {"sha256": "g" * 64},
        )
        for hashes in cases:
            with self.subTest(hashes=hashes):
                wheel: dict[str, object] = {"filename": self.filename}
                if hashes is not None:
                    wheel["hashes"] = hashes
                fetcher = DictFetcher({self.url: response(index_reply(["1.0"], [wheel]))})
                self.assertEqual(
                    pypi.pypi_wheel(fetcher, PROJECT, self.filename),
                    pypi.WheelDigest(True, False, None),
                )

    def test_ambiguous_or_unusable_index_raises(self) -> None:
        wheel = {"filename": self.filename}
        for reply in (
            response(index_reply(["1.0"], [wheel, wheel])),
            response({}, status=503),
            response(index_reply([], [], api_version="2.0")),
            response(index_reply([], [], status={"status": "quarantined"})),
            response(index_reply([], [{}])),
        ):
            with self.subTest(reply=reply), self.assertRaises(FetchError):
                pypi.pypi_wheel(DictFetcher({self.url: reply}), PROJECT, self.filename)


class IndexReaderContracts(unittest.TestCase):
    def _resolve(
        self,
        reply: object,
        current: str = "8999.0",
        *,
        status: int = 200,
    ) -> tuple[str | None, DictFetcher]:
        url = f"{pypi.PYPI_INDEX_ROOT}/{PROJECT}/"
        fetcher = DictFetcher({url: response(reply, status=status)})
        result = pypi.pypi_version(fetcher, PROJECT, current)
        return result, fetcher

    def test_fixture_replay_uses_the_recorded_shape_and_values(self) -> None:
        """Replay 2026-09-19's reply with its Accept header and kept keys.

        The header is ``application/vnd.pypi.simple.v1+json``; the kept keys
        are ``meta``, ``name``, ``project-status``, ``versions``, and
        ``files`` with ``filename``, ``yanked``, and ``upload-time``.
        """

        document = cast(dict[str, object], json.loads(FIXTURE.read_text()))
        project = cast(str, document["name"])
        versions = cast(list[str], document["versions"])
        files = cast(list[dict[str, object]], document["files"])
        yanks: dict[str, list[bool]] = {}
        for item in files:
            version = pypi.version_from_filename(cast(str, item["filename"]), project)
            assert version is not None, item["filename"]
            yanks.setdefault(version, []).append(bool(item["yanked"]))
        stable = {
            version: parsed
            for version in versions
            if (parsed := pypi.StableVersion.parse(version)) is not None
        }
        installable = [
            version
            for version in stable
            if any(not yanked for yanked in yanks.get(version, ()))
        ]
        excluded = [version for version in versions if version not in installable]
        self.assertTrue(any(version not in stable for version in excluded))
        self.assertTrue(any(version in stable for version in excluded))

        lowest = min(stable, key=lambda version: stable[version])
        expected = max(installable, key=lambda version: stable[version])
        url = f"{pypi.PYPI_INDEX_ROOT}/{project}/"
        fetcher = DictFetcher({url: response(document)})
        self.assertEqual(pypi.pypi_version(fetcher, project, lowest), expected)
        self.assertEqual(fetcher.calls, [(url, {"Accept": pypi.PYPI_ACCEPT}, "GET")])

        for current in stable:
            with self.subTest(current=current):
                answer = pypi.pypi_version(fetcher, project, current)
                self.assertNotIn(answer, excluded)
        self.assertIsNone(pypi.pypi_version(fetcher, project, expected))

    def test_dateutil_fixture_replay_derives_the_unlisted_threshold(self) -> None:
        """Replay 2026-10-10's reply with its Accept header and kept keys.

        The header is ``application/vnd.pypi.simple.v1+json``; the kept keys
        are ``meta``, ``name``, ``project-status``, ``versions``, and
        ``files`` with ``filename``, ``yanked``, and ``upload-time``.
        """

        document = cast(dict[str, object], json.loads(DATEUTIL_FIXTURE.read_text()))
        project = cast(str, document["name"])
        versions = cast(list[str], document["versions"])
        files = cast(list[dict[str, object]], document["files"])
        listed: dict[str, pypi.StableVersion] = {}
        for listed_text in versions:
            listed_stable = pypi.StableVersion.parse(listed_text)
            if listed_stable is not None:
                listed[listed_text] = listed_stable
        self.assertTrue(listed)
        newest = max(listed.values())

        file_versions: list[tuple[str, pypi.StableVersion, bool]] = []
        for item in files:
            filename = cast(str, item["filename"])
            file_text = pypi.version_from_filename(filename, project)
            assert file_text is not None, filename
            file_stable = pypi.StableVersion.parse(file_text)
            assert file_stable is not None, filename
            file_versions.append((filename, file_stable, bool(item["yanked"])))

        unlisted_versions = {
            observed_stable
            for _, observed_stable, _yanked in file_versions
            if all(
                observed_stable != candidate_stable
                for candidate_stable in listed.values()
            )
        }
        self.assertTrue(unlisted_versions)
        self.assertTrue(all(version <= newest for version in unlisted_versions))
        threshold = max(unlisted_versions)
        installable = [
            candidate_text
            for candidate_text, candidate_stable in listed.items()
            if any(
                observed_stable == candidate_stable and not yanked
                for _, observed_stable, yanked in file_versions
            )
        ]

        url = f"{pypi.PYPI_INDEX_ROOT}/{project}/"
        fetcher = DictFetcher({url: response(document)})
        for current_text, current_stable in listed.items():
            with self.subTest(current=current_text):
                if current_stable < threshold:
                    with self.assertRaises(FetchError) as caught:
                        pypi.pypi_version(fetcher, project, current_text)
                    self.assertTrue(
                        any(
                            filename in caught.exception.reason
                            for filename, observed_stable, _yanked in file_versions
                            if observed_stable in unlisted_versions
                            and observed_stable > current_stable
                        )
                    )
                else:
                    candidates = [
                        candidate_text
                        for candidate_text in installable
                        if listed[candidate_text] > current_stable
                    ]
                    expected = (
                        max(candidates, key=lambda candidate_text: listed[candidate_text])
                        if candidates
                        else None
                    )
                    answer = pypi.pypi_version(fetcher, project, current_text)
                    self.assertEqual(answer, expected)
                    if answer is not None:
                        self.assertIn(answer, listed)

        newest_text = max(listed, key=lambda candidate_text: listed[candidate_text])
        self.assertIsNone(pypi.pypi_version(fetcher, project, newest_text))
        self.assertEqual(
            fetcher.calls,
            [(url, {"Accept": pypi.PYPI_ACCEPT}, "GET")] * (len(listed) + 1),
        )

    def test_regex_fixture_replay_derives_the_unlisted_threshold(self) -> None:
        """Replay the reply read 2026-10-22 UTC with its Accept header and kept keys.

        The header is ``application/vnd.pypi.simple.v1+json``; the kept keys
        are ``meta``, ``name``, ``project-status``, ``versions``, and
        ``files`` with ``filename``, ``yanked``, and ``upload-time``.
        The window keeps versions ``2015.10.29``, ``2015.11.05``, and
        ``2018.06.20`` and the newest two listed releases, and the files of
        those five versions and of the legacy spellings ``2015.11.05b`` and
        ``2018.06.20a``.
        """

        document = cast(dict[str, object], json.loads(REGEX_FIXTURE.read_text()))
        project = cast(str, document["name"])
        versions = cast(list[str], document["versions"])
        files = cast(list[dict[str, object]], document["files"])
        listed: dict[str, pypi.StableVersion] = {}
        listed_orders: dict[str, tuple[tuple[object, ...], ...]] = {}
        for listed_text in versions:
            listed_order = pypi.version_order(listed_text)
            if listed_order is not None:
                listed_orders[listed_text] = listed_order
            listed_stable = pypi.StableVersion.parse(listed_text)
            if listed_stable is not None:
                listed[listed_text] = listed_stable
        self.assertTrue(listed)
        newest_text = max(listed, key=lambda candidate_text: listed[candidate_text])
        newest_order = listed_orders[newest_text]

        file_versions: list[
            tuple[str, str, tuple[tuple[object, ...], ...], bool]
        ] = []
        for item in files:
            filename = cast(str, item["filename"])
            file_text = pypi.version_from_filename(filename, project)
            assert file_text is not None, filename
            file_order = pypi.version_order(file_text)
            assert file_order is not None, filename
            file_versions.append((filename, file_text, file_order, bool(item["yanked"])))

        legacy_versions = {
            observed_text
            for _, observed_text, observed_order, _yanked in file_versions
            if observed_order not in listed_orders.values()
        }
        self.assertTrue(legacy_versions)
        for legacy_text in legacy_versions:
            with self.subTest(legacy=legacy_text):
                self.assertIsNone(pypi.StableVersion.parse(legacy_text))
                legacy_order = pypi.version_order(legacy_text)
                assert legacy_order is not None
                self.assertLess(legacy_order, newest_order)
        legacy_files = [
            (filename, observed_order)
            for filename, observed_text, observed_order, _yanked in file_versions
            if observed_text in legacy_versions
        ]
        installable = [
            candidate_text
            for candidate_text in listed
            if any(
                observed_order == listed_orders[candidate_text] and not yanked
                for _, _text, observed_order, yanked in file_versions
            )
        ]

        url = f"{pypi.PYPI_INDEX_ROOT}/{project}/"
        fetcher = DictFetcher({url: response(document)})
        refused = 0
        answered = 0
        for current_text, current_stable in listed.items():
            with self.subTest(current=current_text):
                current_order = listed_orders[current_text]
                first_above = next(
                    (
                        filename
                        for filename, observed_order in legacy_files
                        if observed_order > current_order
                    ),
                    None,
                )
                if first_above is not None:
                    with self.assertRaises(FetchError) as caught:
                        pypi.pypi_version(fetcher, project, current_text)
                    self.assertIn(first_above, caught.exception.reason)
                    for filename, _order in legacy_files:
                        if filename != first_above:
                            self.assertNotIn(filename, caught.exception.reason)
                    refused += 1
                else:
                    candidates = [
                        candidate_text
                        for candidate_text in installable
                        if listed[candidate_text] > current_stable
                    ]
                    expected = (
                        max(candidates, key=lambda candidate_text: listed[candidate_text])
                        if candidates
                        else None
                    )
                    answer = pypi.pypi_version(fetcher, project, current_text)
                    self.assertEqual(answer, expected)
                    if answer is not None:
                        self.assertIn(answer, listed)
                    answered += 1

        self.assertTrue(refused and answered)
        self.assertIsNone(pypi.pypi_version(fetcher, project, newest_text))
        self.assertEqual(
            fetcher.calls,
            [(url, {"Accept": pypi.PYPI_ACCEPT}, "GET")] * (len(listed) + 1),
        )

    def test_newest_prerelease_is_ignored(self) -> None:
        reply = index_reply(
            ["9000.0", "9001.0rc1"],
            [file_entry("9000.0"), file_entry("9001.0rc1")],
        )
        result, _fetcher = self._resolve(reply)
        self.assertEqual(result, "9000.0")

    def test_newest_post_release_wins(self) -> None:
        reply = index_reply(
            ["9000.0", "9000.0.post1"],
            [file_entry("9000.0"), file_entry("9000.0.post1")],
        )
        result, _fetcher = self._resolve(reply)
        self.assertEqual(result, "9000.0.post1")

    def test_yanked_releases_and_partly_yanked_files(self) -> None:
        for yanked in ("security reason", True):
            with self.subTest(yanked=yanked):
                reply = index_reply(
                    ["9000.0", "9000.1"],
                    [
                        file_entry("9000.0"),
                        file_entry("9000.1", yanked=yanked),
                    ],
                )
                result, _fetcher = self._resolve(reply)
                self.assertEqual(result, "9000.0")

        reply = index_reply(
            ["9000.0"],
            [
                file_entry("9000.0", yanked="one file"),
                file_entry("9000.0", yanked=False, suffix=".zip"),
            ],
        )
        result, _fetcher = self._resolve(reply)
        self.assertEqual(result, "9000.0")

    def test_missing_yanked_key_is_unyanked_and_missing_release_files_are_skipped(
        self,
    ) -> None:
        reply = index_reply(
            ["9000.0", "9000.1"],
            [file_entry("9000.0", include_yanked=False)],
        )
        result, _fetcher = self._resolve(reply)
        self.assertEqual(result, "9000.0")

    def test_unattributed_file_guards_a_pass_over_but_not_no_bump(self) -> None:
        unattributed = "fictitious-project-9000.1.exe"
        reply = index_reply(
            ["9000.0", "9000.1"],
            [file_entry("9000.0"), {"filename": unattributed, "yanked": False}],
        )
        with self.assertRaises(FetchError) as caught:
            self._resolve(reply)
        self.assertIn(unattributed, caught.exception.reason)

        answered = index_reply(
            ["9000.0", "9000.1"],
            [file_entry("9000.1"), {"filename": unattributed, "yanked": False}],
        )
        result, _fetcher = self._resolve(answered)
        self.assertEqual(result, "9000.1")

        no_bump = index_reply(
            ["9000.0"], [{"filename": unattributed, "yanked": False}]
        )
        result, _fetcher = self._resolve(no_bump, current="9000.0")
        self.assertIsNone(result)

    def test_unlisted_file_is_refused_before_an_older_candidate(self) -> None:
        reply = index_reply(
            ["9000.0"], [file_entry("9000.0"), file_entry("9000.1")]
        )
        with self.assertRaises(FetchError) as caught:
            self._resolve(reply)
        self.assertIn("9000.1", caught.exception.reason)

    def test_stable_files_at_or_below_current_are_set_aside(self) -> None:
        below_current = file_entry("8999.9")
        files: list[object] = [
            file_entry("9000.1"),
            below_current,
            file_entry("9000.0.0"),
        ]
        reply = index_reply(["9000.1", "9000.2"], files)
        result, _fetcher = self._resolve(reply, current="9000.0")
        self.assertEqual(result, "9000.1")

        above_current = file_entry("9000.1.post1")
        with self.assertRaises(FetchError) as caught:
            self._resolve(
                index_reply(["9000.1", "9000.2"], [*files, above_current]),
                current="9000.0",
            )
        self.assertIn(above_current["filename"], caught.exception.reason)
        self.assertNotIn(below_current["filename"], caught.exception.reason)

        result, _fetcher = self._resolve(reply, current="9000.1")
        self.assertIsNone(result)

    def test_non_stable_files_at_or_below_current_are_set_aside(self) -> None:
        """PEP 440's full order sets aside old pre/dev files before attribution."""

        below_current = file_entry("9000.0b1")
        current_dev = file_entry("9000.1.dev1")
        files: list[object] = [
            file_entry("9000.1"),
            below_current,
            current_dev,
            file_entry("9000.2"),
        ]
        reply = index_reply(["9000.1", "9000.2"], files)
        result, _fetcher = self._resolve(reply, current="9000.1")
        self.assertEqual(result, "9000.2")

        above_current = file_entry("9000.2rc1")
        upper_reply = index_reply(["9000.1", "9000.2"], [*files, above_current])
        with self.assertRaises(FetchError) as caught:
            self._resolve(upper_reply, current="9000.1")
        self.assertIn(above_current["filename"], caught.exception.reason)
        self.assertNotIn(below_current["filename"], caught.exception.reason)
        self.assertNotIn(current_dev["filename"], caught.exception.reason)

        result, _fetcher = self._resolve(upper_reply, current="9000.2")
        self.assertIsNone(result)

    def test_quarantine_and_api_version_rules(self) -> None:
        quarantined = index_reply(
            [], [], status={"status": "quarantined"}
        )
        with self.assertRaises(FetchError) as caught:
            self._resolve(quarantined)
        self.assertIn("quarantined", caught.exception.reason)

        unknown_major = index_reply(["9000.0"], [file_entry("9000.0")], api_version="2.0")
        with self.assertRaises(FetchError):
            self._resolve(unknown_major)
        greater_minor = index_reply(
            ["9000.0"], [file_entry("9000.0")], api_version="1.99"
        )
        result, _fetcher = self._resolve(greater_minor)
        self.assertEqual(result, "9000.0")

    def test_html_and_malformed_json_are_refused(self) -> None:
        for body in (b"<html>not JSON</html>", b"{not JSON"):
            with self.subTest(body=body), self.assertRaises(FetchError):
                self._resolve(body)

    def test_each_index_shape_type_is_refused(self) -> None:
        valid = index_reply(["9000.0"], [file_entry("9000.0")])
        cases: dict[str, object] = {
            "top level": [],
            "meta": {**valid, "meta": []},
            "api version": {**valid, "meta": {"api-version": 1}},
            "versions": {**valid, "versions": {}},
            "version item": {**valid, "versions": [9000]},
            "files": {**valid, "files": {}},
            "file item": {**valid, "files": [[]]},
            "filename": {**valid, "files": [{"filename": 9000}]},
            "yanked": {**valid, "files": [{"filename": "x", "yanked": []}]},
            "project status": {**valid, "project-status": []},
            "status value": {
                **valid,
                "project-status": {"status": []},
            },
        }
        for label, invalid in cases.items():
            with self.subTest(shape=label), self.assertRaises(FetchError):
                self._resolve(invalid)

    def test_404_duplicate_identity_invalid_current_and_equal_spelling(self) -> None:
        with self.assertRaises(FetchError) as caught:
            self._resolve({}, status=404)
        self.assertIn("404", caught.exception.reason)

        duplicate = index_reply(
            ["9000.1", "9000.1.0"],
            [file_entry("9000.1")],
        )
        with self.assertRaises(FetchError) as caught:
            self._resolve(duplicate)
        self.assertIn("duplicate", caught.exception.reason)

        fetcher = DictFetcher({})
        with self.assertRaises(ValueError):
            pypi.pypi_version(fetcher, PROJECT, "9000.0rc1")
        self.assertEqual(fetcher.calls, [])

        equal = index_reply(["9000.1.0"], [file_entry("9000.1.0")])
        result, _fetcher = self._resolve(equal, current="v9000.1")
        self.assertIsNone(result)
