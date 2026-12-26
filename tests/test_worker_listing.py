"""Canonical container text and path offsets over invented names and outcomes."""

import unittest

from gideon.parse import allowlist, limits, members
from gideon.worker import listing, room, upload

# The paths and document outcomes are invented.
_PATHS = ("Invented/cafe\u0301.txt", "🐝/private.txt", "Invented/café.txt")


class ContainerListing(unittest.TestCase):
    def test_opening_and_read_lines_use_normalized_character_offsets(self) -> None:
        manifest = "".join(path + "\n" for path in _PATHS)
        outcomes = [listing.Outcome(i, None, "ready", None) for i in range(len(_PATHS))]
        result = listing.build(manifest, outcomes)
        opening = "This zip archive holds 3 files. GIDEON read 3 and did not read 0."
        expected = ("Invented/café.txt", "🐝/private.txt", "Invented/café.txt")
        self.assertEqual(result.text, "\n".join((opening, *expected)))
        self.assertNotIn("private.txt", repr(result))
        previous = len(opening)
        for path, start, end in zip(expected, result.starts, result.ends, strict=True):
            self.assertEqual(start, previous + 1)
            self.assertEqual(result.text[start:end], path)
            assert end is not None
            previous = end
        self.assertEqual(previous, len(result.text))

    def test_words_cover_exactly_the_final_reasons(self) -> None:
        reasons = allowlist.REFUSAL_REASONS | members.MEMBER_REASONS | upload.ROW_FAILURE_REASONS
        self.assertEqual(set(listing.WORDS), reasons - {room.ROOM_REASON, "deadline", "interrupted"})
        for reason in limits.BOUND_REASONS:
            result = listing.build("leaf\n", [listing.Outcome(0, None, "failed", reason)])
            self.assertEqual(result.text.splitlines()[1], "leaf (not read: too large or too complex to read)")

    def test_mixed_lines_count_only_immediate_members_and_slice_only_paths(self) -> None:
        paths = ("a.txt", "b.zip", "", "c", "d", "e")
        result = listing.build("\n".join(paths) + "\n", [
            listing.Outcome(0, None, "ready", None),
            listing.Outcome(1, None, "ready", None, 6, 1),
            listing.Outcome(2, "path", None, None),
            listing.Outcome(3, "encrypted", None, None),
            listing.Outcome(4, None, "failed", "unparseable"),
            listing.Outcome(5, "nesting", None, None),
        ])
        self.assertEqual(result.text.splitlines(), [
            "This zip archive holds 6 files. GIDEON read 2 and did not read 4.",
            "a.txt",
            "b.zip (a zip archive of 6 files, 1 not read)",
            "File 3 of 6 (not read: its path inside the archive cannot be shown)",
            "c (not read: encrypted)",
            "d (not read: GIDEON could not read it)",
            "e (not read: an archive inside too many others to open)",
        ])
        for path, start, end in zip(paths, result.starts, result.ends, strict=True):
            if path:
                self.assertEqual(result.text[start:end], path)
            else:
                self.assertEqual((start, end), (None, None))

    def test_only_final_outcomes_in_manifest_order_produce_lines(self) -> None:
        for outcome in (
            listing.Outcome(1, None, "ready", None),
            listing.Outcome(0, "path", None, None),
            listing.Outcome(0, None, "processing", None),
            listing.Outcome(0, None, "failed", "interrupted"),
            listing.Outcome(0, None, "ready", "invented"),
        ):
            with self.subTest(outcome=outcome), self.assertRaises(ValueError) as raised:
                listing.build(_PATHS[0] + "\n", [outcome])
            self.assertEqual(raised.exception.args, ())

    def test_manifest_must_match_the_links(self) -> None:
        for data in ("", "\n", "one", "one\ntwo\n", "../invented\n"):
            with self.subTest(manifest=data), self.assertRaises(ValueError):
                listing.build(data, [listing.Outcome(0, None, "ready", None)])
