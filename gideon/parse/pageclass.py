"""Classify PDF pages from measured text and drawing signals."""

from collections.abc import Iterable
from typing import Final

from .pagewire import PageSpan

PAGE_CLASSES: Final = (
    "typed", "typed-picture", "scan-text-layer", "scan-no-text-layer", "stamp-only", "blank", "unread",
)

# E88 starting value: route scans, stamps over scans and failed decodes to OCR.
OCR_CLASSES: Final = frozenset({"scan-no-text-layer", "stamp-only", "unread"})

# E88 starting value: record the rule used when the anchor was written.
PAGE_CLASS_RULE: Final = 1
# E88 starting value: images covering half the page reach the scan band.
SCAN_IMAGE_SHARE: Final = 500
# E88 starting value: images covering a twentieth of the page reach the picture band.
PICTURE_IMAGE_SHARE: Final = 50
# E88 starting value: the census's first long hidden-text band, excluding whitespace.
LAYER_MIN_CHARS: Final = 100
# E88 starting value: the last short painted-text band on a scan.
STAMP_MAX_CHARS: Final = 99


def classify(page: PageSpan) -> str:
    """Apply the page rule in order, giving an unread page first claim.

    The signals cannot tell whether a layer's words are right, whether a small
    image is a logo or a photo, or whether a shape is ink or a white background.
    A sheet drawing its own white background therefore reads scan-no-text-layer.
    """

    if page.cause is not None:
        return "unread"
    signals = page.signals
    if signals.image_share >= SCAN_IMAGE_SHARE:
        if signals.hidden >= LAYER_MIN_CHARS:
            return "scan-text-layer"
        if not signals.painted:
            return "scan-no-text-layer"
        if signals.painted <= STAMP_MAX_CHARS:
            return "stamp-only"
        return "typed-picture"
    if not signals.painted and not signals.hidden:
        if not signals.images and not signals.shapes:
            return "blank"
        return "scan-no-text-layer"
    if signals.image_share >= PICTURE_IMAGE_SHARE:
        return "typed-picture"
    return "typed"


type Rectangle = tuple[float, float, float, float]


def area_share(boundary: Rectangle, rectangles: Iterable[Rectangle]) -> int:
    """Return thousandths covered inside the boundary, using left, bottom, right, top."""

    left, bottom, right, top = boundary
    if left >= right or bottom >= top:
        return 0
    # Sweep upward. Between consecutive edges the covered width is constant.
    events: list[tuple[float, int, tuple[float, float] | None]] = []
    for index, (x0, y0, x1, y1) in enumerate(rectangles):
        x0, y0 = max(left, x0), max(bottom, y0)
        x1, y1 = min(right, x1), min(top, y1)
        if x0 < x1 and y0 < y1:
            events.append((y0, index, (x0, x1)))
            events.append((y1, index, None))

    active: dict[int, tuple[float, float]] = {}
    previous = bottom
    area = 0.0
    for y, index, interval in sorted(events):
        if y > previous and active:
            width = 0.0
            end = left
            for start, stop in sorted(active.values()):
                if stop > end:
                    width += stop - max(start, end)
                    end = stop
            area += width * (y - previous)
        if interval is None:
            del active[index]
        else:
            active[index] = interval
        previous = y
    return min(1000, int(1000 * area / ((right - left) * (top - bottom))))
