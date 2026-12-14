"""The segmenter gate's image entry, run in a one-off container.

Run as ``python -m gideon.worker.segmenter_leg`` in a one-off container of the
service image; the worker's process never imports it.
"""

import hashlib
import json
import sys

from gideon.worker import anchors, opiniontext, sections, segmenter_wire


def main() -> int:
    """Read originals on stdin and write content-free candidate readings."""

    for line_number, line in enumerate(sys.stdin, start=1):
        case_id: str | None = None
        try:
            value = json.loads(line)
            if not isinstance(value, dict) or tuple(value) != segmenter_wire.REQUEST_KEYS:
                raise ValueError("invalid input shape")
            raw_id = value["id"]
            if not isinstance(raw_id, str) or segmenter_wire.CASE_ID_PATTERN.fullmatch(raw_id) is None:
                raise ValueError("invalid id")
            case_id = raw_id
            column, opinion_type = value["column"], value["opinion_type"]
            if (
                column not in opiniontext.TEXT_SOURCES
                or not isinstance(opinion_type, str)
                or type(value["per_curiam"]) is not bool
                or not isinstance(value["original"], str)
            ):
                raise ValueError("invalid input fields")
            parsed = opiniontext.walk(column, value["original"])
            segmented = sections.segment(
                parsed, opinion_type=opinion_type,
                per_curiam=value["per_curiam"], column=column,
            )
            anchored = anchors.anchor(parsed, segmented)
            reply_values = (
                case_id,
                hashlib.sha256(parsed.text.encode("utf-8")).hexdigest(),
                len(parsed.text),
                [
                    [item.char_start, item.char_end, item.section_type, item.typed_by]
                    for item in segmented
                ],
                [[item.kind, item.label, item.offset] for item in parsed.markers],
                anchored.pgmap_checked,
                anchored.pgmap_disagreeing,
            )
            answer = dict(zip(segmenter_wire.REPLY_KEYS, reply_values, strict=True))
            print(json.dumps(answer, ensure_ascii=False))
        except Exception as error:  # noqa: BLE001 - the image entry must emit no opinion text
            location = case_id or f"line {line_number}"
            print(f"segmenter leg: {location}: {type(error).__name__}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
