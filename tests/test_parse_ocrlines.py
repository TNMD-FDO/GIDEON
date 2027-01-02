"""OCR line assembly, confidence and page coordinates over invented boxes."""

import unittest

from gideon.parse import ocrlines
from gideon.parse.ocrlines import Item


class OcrLinesTests(unittest.TestCase):
    def test_reduction_counts_all_scores_and_keeps_the_lowest_in_order(self) -> None:
        scores = [910, None, 510, 0, 810, 510, 720, None]
        self.assertEqual(ocrlines.reduce_scores(iter(scores), 5), (6, [0, 510, 510, 720, 810]))
        self.assertEqual(ocrlines.reduce_scores([810, None, 510], 5), (2, [510, 810]))
        self.assertEqual(ocrlines.reduce_scores([None], 5), (0, []))

    def test_shipped_rule_marks_a_margin_line_only_below_the_cutoff(self) -> None:
        cutoff = ocrlines.OCR_MARK_CUTOFF
        self.assertTrue(ocrlines.mark(990, ocrlines.reduce_scores([990, cutoff - 1])))
        self.assertFalse(ocrlines.mark(990, ocrlines.reduce_scores([990, cutoff])))

    def test_each_family_marks_strictly_under_its_cutoff(self) -> None:
        cutoff = 713
        for score in (cutoff - 1, cutoff, cutoff + 1):
            with self.subTest(score=score):
                high = ocrlines.reduce_scores([990], 2)
                margin = ocrlines.reduce_scores([990, score], 2)
                pair = ocrlines.reduce_scores([score, None, 0, 990], 2)
                expected = score < cutoff
                self.assertEqual(ocrlines.mark(score, high, "confidence", cutoff, 0), expected)
                self.assertEqual(ocrlines.mark(990, margin, "lowest", cutoff, 0), expected)
                self.assertEqual(ocrlines.mark(None, pair, "lines", cutoff, 2), expected)

    def test_missing_confidence_and_no_scored_lines(self) -> None:
        self.assertFalse(ocrlines.mark(None, (1, [0]), "confidence", 713, 1))
        for family in ("confidence", "lowest", "lines"):
            with self.subTest(family=family):
                self.assertFalse(ocrlines.mark(0, (0, []), family, 713, 1))

    def test_lines_refuses_only_when_discarded_scores_can_decide_the_mark(self) -> None:
        self.assertFalse(ocrlines.mark(None, (2, [100]), "lines", 713, 3))
        self.assertFalse(ocrlines.mark(None, (4, [100, 713]), "lines", 713, 3))
        with self.assertRaises(ValueError):
            ocrlines.mark(None, (4, [100, 712]), "lines", 713, 3)

    def test_unknown_family_is_refused_even_without_scores(self) -> None:
        with self.assertRaises(ValueError):
            ocrlines.mark(None, (0, []), "unknown", 713, 1)

    def test_half_the_shorter_height_is_separate_and_more_joins(self) -> None:
        tall = Item("ash", (10, 0, 20, 10))
        half = Item("oak", (0, 8, 5, 12))
        more = Item("elm", (0, 7, 5, 11))
        self.assertEqual(ocrlines.assemble([half, tall]), [tall, half])
        self.assertEqual(ocrlines.assemble([more, tall]), [Item("elm ash", (0, 0, 20, 11))])

    def test_bridge_merges_lines_in_reading_order_with_weighted_score(self) -> None:
        items = [
            Item("end", (0, 20, 6, 24), 0.5),
            Item("red", (20, 0, 28, 10), 1),
            Item(" ", (0, 0, 40, 30), 1),
            Item("a", (0, 4, 4, 5), 0),
            Item("stamp", (6, 1, 17, 3)),
        ]
        self.assertEqual(ocrlines.assemble(items), [
            Item("a stamp red", (0, 0, 28, 10), 0.75), items[0],
        ])

    def test_page_confidence_counts_missing_and_invalid_scores(self) -> None:
        box = (0, 0, 8, 4)
        omitted = [Item("fog", box, score) for score in (None, True, -1, 1.1, float("nan"))]
        self.assertEqual(ocrlines.confidence(omitted), (None, None, len(omitted)))
        items = [*omitted, Item("ink", box, 0), Item("x", box, 1)]
        self.assertEqual(ocrlines.confidence(items), (0.25, 0.5, len(omitted)))

    def test_own_boxes_count_once_and_must_exceed_the_share(self) -> None:
        item = Item("stamp", (0, 0, 1000, 10))
        edge = ocrlines.OWN_LINE_SHARE
        for width in (edge - 1, edge, edge + 1):
            with self.subTest(width=width):
                boxes = [(0, 0, width - 1, 10), (1, 0, width, 10)]
                expected = [item] if width <= edge else []
                self.assertEqual(ocrlines.keep_recognised([item], boxes), expected)

    def test_image_and_pdf_boxes_meet_in_top_left_thousandths(self) -> None:
        expected = (250, 100, 750, 400)
        self.assertEqual(ocrlines.pixel_box((50, 40, 150, 160), 200, 400), expected)
        self.assertEqual(ocrlines.pdf_box((25, 120, 75, 180), 100, 200), expected)
        self.assertEqual(ocrlines.pixel_box((-1, -2, 201, 401), 200, 400), (0, 0, 1000, 1000))
