"""The PDF page class rule and its area measurements."""

from unittest import TestCase

from gideon.parse import pageclass, pagewire


def _page(
    *, painted: int = 0, hidden: int = 0, share: int = 0, images: int = 0, shapes: int = 0,
    cause: str | None = None, warned: bool = False,
) -> pagewire.PageSpan:
    signals = pagewire.Signals(painted, hidden, 0, 0, share, images, shapes)
    return pagewire.PageSpan(1, 0, painted + hidden + 1, signals, warned, cause)


class PageClasses(TestCase):
    def test_ocr_routes_only_known_classes(self) -> None:
        """Keep OCR routing inside the page classifier's vocabulary."""
        self.assertLessEqual(pageclass.OCR_CLASSES, set(pageclass.PAGE_CLASSES))

    def test_cause_precedes_even_a_full_scan_with_a_layer(self) -> None:
        for cause in ("load", "decode", "doubt"):
            with self.subTest(cause=cause):
                page = _page(images=1, share=1000, hidden=pageclass.LAYER_MIN_CHARS, cause=cause)
                self.assertEqual(pageclass.classify(page), "unread")

    def test_scan_picture_and_character_edges(self) -> None:
        scan = pageclass.SCAN_IMAGE_SHARE
        picture = pageclass.PICTURE_IMAGE_SHARE
        layer = pageclass.LAYER_MIN_CHARS
        stamp = pageclass.STAMP_MAX_CHARS
        for share, painted, hidden, expected in (
            (scan - 1, 1, 0, "typed-picture"),
            (scan, 1, 0, "stamp-only"),
            (scan, 0, layer - 1, "scan-no-text-layer"),
            (scan, 0, layer, "scan-text-layer"),
            (scan, 1, layer, "scan-text-layer"),
            (scan, stamp + 1, layer, "scan-text-layer"),
            (scan, 0, 0, "scan-no-text-layer"),
            (scan, stamp, layer - 1, "stamp-only"),
            (scan, stamp + 1, layer - 1, "typed-picture"),
            (picture - 1, 1, 0, "typed"),
            (picture, 1, 0, "typed-picture"),
            (picture, 0, 1, "typed-picture"),
            (picture - 1, 0, 1, "typed"),
        ):
            with self.subTest(share=share, painted=painted, hidden=hidden):
                page = _page(painted=painted, hidden=hidden, share=share, images=1)
                self.assertEqual(pageclass.classify(page), expected)

    def test_only_an_empty_page_without_drawings_is_blank(self) -> None:
        self.assertEqual(pageclass.classify(_page()), "blank")
        for page in (_page(images=1), _page(images=1, share=1), _page(shapes=1)):
            with self.subTest(page=page):
                self.assertEqual(pageclass.classify(page), "scan-no-text-layer")
        self.assertEqual(pageclass.classify(_page(painted=1, warned=True)), "typed")

    def test_short_wholly_hidden_words_are_no_stamp(self) -> None:
        hidden = sum(map(len, ("Invented", "small", "layer")))
        self.assertLess(hidden, pageclass.LAYER_MIN_CHARS)
        page = _page(hidden=hidden, share=1000, images=1)
        self.assertEqual(pageclass.classify(page), "scan-no-text-layer")


class AreaShare(TestCase):
    def test_overlap_nesting_duplicates_and_tiles_cover_each_point_once(self) -> None:
        boundary = (0, 0, 10, 10)
        for rectangles, expected in (
            ([], 0),
            ([(0, 0, 6, 6), (4, 4, 10, 10)], 680),
            ([(2, 2, 4, 4), (1, 1, 9, 9), (1, 1, 9, 9)], 640),
            ([(0, 0, 5, 5), (0, 5, 5, 10), (5, 0, 10, 10)], 1000),
            ([(0, 0, 1, 10), (8, 0, 10, 10)], 300),
        ):
            with self.subTest(rectangles=rectangles):
                self.assertEqual(pageclass.area_share(boundary, reversed(rectangles)), expected)

    def test_clipping_to_offset_boundary_and_zero_area(self) -> None:
        rectangles = [(0, 0, 15, 40), (25, 30, 40, 42), (12, 23, 12, 29)]
        self.assertEqual(pageclass.area_share((10, 20, 20, 40), rectangles), 500)
        self.assertEqual(pageclass.area_share((10, 20, 10, 40), rectangles), 0)
