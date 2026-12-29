"""Discovery OCR measures over invented pages and engine items."""

import unittest

from gideon.evaluation import discovery_score
from gideon.evaluation.discovery_marks import UNREADABLE_WORD
from gideon.evaluation.discovery_score import Capture, Confidence, Item, TextScore


class Assembly(unittest.TestCase):
    def test_normalisation(self) -> None:
        for raw, expected in (
            ("\tS²⁺\u00a0ﬁ  End \n \n aa\tb\r\n", "S2+ fi End\naa b"),
            ("‘Ash’ “B”", "'Ash' \"B\""),
            ("a‐b‑c‒d–e—f―g−h", "a-b-c-d-e-f-g-h"),
            (" \t\n", ""),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(discovery_score.normalise(raw), expected)

    def test_overlap_must_exceed_half_the_shorter_height(self) -> None:
        items = [
            Item("last", (1, 9, 3, 13)),
            Item("hill", (20, 0, 30, 10)),
            Item("up  the", (0, 7, 10, 11)),
        ]
        self.assertEqual(discovery_score.assemble(items), "up  the hill\nlast")
        self.assertEqual(discovery_score.assemble([Item("oak\nash", (0, 0, 4, 4))]), "oak\nash")

    def test_columns_and_table(self) -> None:
        boxes = [
            Item("elm", (20, 15, 25, 19)),
            Item("sun", (0, 0, 5, 4)),
            Item("ice", (20, 0, 25, 4)),
            Item("sea", (0, 15, 5, 19)),
        ]
        page = discovery_score.assemble(boxes)
        self.assertEqual(page, "sun ice\nsea elm")
        for reference in ("sun\nsea\nice\nelm", "sun ice\nsea elm"):
            with self.subTest(reference=reference):
                self.assertEqual(discovery_score.score_text(reference, page).character_error, 0)


class Alignment(unittest.TestCase):
    def test_order_and_character_costs(self) -> None:
        reversed_cells = discovery_score.assemble([Item("a", (5, 0, 6, 2)), Item("b", (0, 0, 1, 2))])
        for reference, page, error, ordered in (
            ("a b", reversed_cells, 2 / 3, 2 / 3),
            ("cat\ndog", "dog\ncat", 0, 6 / 7),
            ("body\nZX", "ZX\nbody", 0, 6 / 7),
            ("aa bb\ncc dd", "cc dd\naa bb", 0, 8 / 11),
            ("white", "whte", 1 / 5, 1 / 5),
            ("leaf", "loaf", 1 / 4, 1 / 4),
            ("z", "xxxx", 1, 1),
            ("", "", 0, 0),
        ):
            with self.subTest(reference=reference):
                result = discovery_score.score_text(reference, page)
                self.assertEqual(result.character_error, error)
                self.assertEqual(result.ordered_error, ordered)

    def test_longest_first_and_no_reuse_or_join_across_a_consumed_span(self) -> None:
        self.assertEqual(discovery_score.score_text("owl\nowls", "owls").character_error, 3 / 8)
        self.assertEqual(discovery_score.score_text("owl\nowl", "owl").character_error, 3 / 7)
        self.assertGreater(discovery_score.score_text("owl\nac", "aowlc").character_error, 0)
        self.assertEqual(discovery_score.score_text("owl\na", "aowlbowl").character_error, 4 / 5)

    def test_invented_inside_and_outside(self) -> None:
        self.assertEqual(discovery_score.score_text("ZX046", "ZX8046"), TextScore(1 / 5, 1 / 5, 1 / 6, 0))
        self.assertEqual(discovery_score.score_text("ZX046", "ZX046!").invented, 1 / 6)
        self.assertEqual(discovery_score.score_text("ZX046", "ZX047").invented, 0)

    def test_unreadable_matches_at_most_one_word(self) -> None:
        for reference, page in (
            (f"see {UNREADABLE_WORD} bird", "see bird"),
            (f"see {UNREADABLE_WORD} bird", "see blue bird"),
            (f"{UNREADABLE_WORD} bird", "bird"),
            (f"{UNREADABLE_WORD} bird", "red bird"),
            (f"bird {UNREADABLE_WORD}", "bird"),
            (f"bird {UNREADABLE_WORD}", "bird flies"),
            (f"Q{UNREADABLE_WORD}", "Q673"),
            (UNREADABLE_WORD, ""),
        ):
            with self.subTest(page=page):
                self.assertEqual(discovery_score.score_text(reference, page), TextScore(0, 0, 0, 1))
        u = UNREADABLE_WORD
        for reference, page in (
            # A line of unreadable words alone claims as many words after the line before it.
            (f"{u} {u}\nfern moss", "xq zv fern moss"),
            (f"fern moss\n{u} {u} {u}\nreed", "fern moss aa bb cc reed"),
            # An edge token never takes the word another line needs.
            (f"alpha {u}\nbeta", "alpha beta"),
            # A word repeated on two lines is matched at its own line's place.
            (f"kite a {u}\nzz qq\nkite {u} {u}", f"kite a {u} zz qq kite {u} {u}"),
        ):
            with self.subTest(page=page):
                self.assertEqual(discovery_score.score_text(reference, page).character_error, 0)
        result = discovery_score.score_text(f"see {UNREADABLE_WORD} bird", "see two blue bird")
        self.assertGreater(result.character_error, 0)
        self.assertGreater(result.ordered_error, 0)
        self.assertGreater(result.invented, 0)

    def test_word_recall_counts_repeats_and_ignores_order(self) -> None:
        self.assertEqual(discovery_score.word_recall(f"ax ax {UNREADABLE_WORD} by", "by ax"), 2 / 3)
        self.assertEqual(discovery_score.word_recall("ax by", "by ax ax"), 1)
        self.assertEqual(discovery_score.word_recall(f"Q{UNREADABLE_WORD} by", "by Q673"), 1)


class Identifiers(unittest.TestCase):
    def test_whole_identifier_and_alternatives(self) -> None:
        for page in ("ZX0456", "ZX45", "aZX045", "ZX045b"):
            with self.subTest(page=page):
                self.assertEqual(discovery_score.capture(page, ["ZX045"]), Capture(False, False, True))
        stamp = discovery_score.assemble([Item("045", (4, 0, 7, 3)), Item("ZX", (0, 0, 2, 3))])
        self.assertEqual(discovery_score.capture(stamp, ["YY", "ZX 045"]), Capture(True, True, True))
        self.assertIsNone(discovery_score.capture(stamp, []))

    def test_spacing_preserves_outer_boundaries(self) -> None:
        for page, spaced in (("one ZX 045 two", True), ("oneZX 045 two", False), ("one ZX 045two", False)):
            with self.subTest(page=page):
                self.assertEqual(discovery_score.capture(page, ["ZX045"]), Capture(False, spaced, spaced))
        self.assertEqual(discovery_score.capture("ZX045", ["ZX 045"]), Capture(False, True, True))

    def test_near_allows_one_edit(self) -> None:
        self.assertEqual(discovery_score.capture("(ZXO45)", ["ZX045"]), Capture(False, False, True))
        self.assertEqual(discovery_score.capture("(ZXO46)", ["ZX045"]), Capture(False, False, False))


class PageMeasures(unittest.TestCase):
    def test_failure_reasons_and_failed_scores(self) -> None:
        for reason in ("error", "timeout"):
            with self.subTest(reason=reason):
                self.assertEqual(discovery_score.failure_reason("", failure=reason), reason)
        self.assertEqual(discovery_score.failure_reason(" \n"), "empty")
        self.assertEqual(
            discovery_score.failure_reason("ab", discovery_score.score_text("ax", "ab")), "unread"
        )
        self.assertIsNone(discovery_score.failure_reason("abc", discovery_score.score_text("axc", "abc")))
        self.assertIsNone(discovery_score.failure_reason("abc"))
        self.assertEqual(
            discovery_score.failed_score("ax", ["QR"]), (TextScore(1, 1, 0, 0), Capture(False, False, False))
        )
        self.assertIsNone(discovery_score.failed_score("", [])[1])

    def test_confidence(self) -> None:
        box = (0, 0, 4, 2)
        missing = [Item("ink", box), Item("bad", box, -1), Item("bad", box, float("nan"))]
        self.assertEqual(discovery_score.confidence(missing), Confidence(None, None, len(missing)))
        items = [Item("a", box, 0), Item("bcd", box, 1), *missing]
        self.assertEqual(discovery_score.confidence(items), Confidence(3 / 4, 1 / 2, len(missing)))

    def test_representations_hide_input(self) -> None:
        item = Item("fable ZX056", (0, 0, 7, 4), 0.71)
        for value in (
            item,
            discovery_score.score_text(item.text, ""),
            discovery_score.capture(item.text, ["ZX056"]),
            discovery_score.confidence([item]),
        ):
            self.assertNotIn("fable", repr(value))
            self.assertNotIn("ZX056", repr(value))
            self.assertNotIn("0.71", repr(value))
