"""File metadata rules and the parse child's property wire."""

import json
import unittest
from datetime import UTC, date, datetime, timedelta, timezone

from gideon.parse import propertywire as wire


class CreationDayTest(unittest.TestCase):
    def test_package_day_and_whole_second(self) -> None:
        day = date(2024, 2, 29)
        self.assertEqual(wire.package_day("2024-02-29"), (day, None))
        self.assertEqual(wire.package_day("2024-02-29T12:34Z"),
                         (day, datetime(2024, 2, 29, 12, 34, tzinfo=UTC)))
        self.assertEqual(wire.package_day("2024-02-29T00:15:23.9876543+05:30"),
                         (day, datetime(2024, 2, 28, 18, 45, 23, tzinfo=UTC)))

    def test_pdf_partial_time_and_zone(self) -> None:
        day = date(2024, 2, 29)
        for text in ("20240229", "D:2024022901", "202402290102", "D:20240229010203"):
            self.assertEqual(wire.pdf_day(text), (day, None))
        moment = datetime(2024, 2, 29, 1, 2, 3, tzinfo=UTC)
        for zone in ("Z", "Z00'00'", "Z00'00", "+00", "+00'", "-00'00"):
            with self.subTest(zone=zone):
                self.assertEqual(wire.pdf_day("D:20240229010203" + zone), (day, moment))
        self.assertEqual(wire.pdf_day("D:20240229010203+05"), (day, moment - timedelta(hours=5)))
        self.assertEqual(wire.pdf_day("D:20240229235903-03'30'"),
                         (day, datetime(2024, 3, 1, 3, 29, 3, tzinfo=UTC)))

    def test_floor_and_zones(self) -> None:
        day = wire.DAY_FLOOR + timedelta(days=1)
        for parse, compact in ((wire.package_day, False), (wire.pdf_day, True)):
            for candidate in (wire.DAY_FLOOR - timedelta(days=1), wire.DAY_FLOOR, day):
                text = candidate.isoformat().replace("-", "") if compact else candidate.isoformat()
                self.assertEqual(parse(text), (day, None) if candidate == day else None)
            for hours in (-12, 14):
                suffix = f"{hours:+03d}'00'" if compact else f"{hours:+03d}:00"
                stamp = "20240506010000" if compact else "2024-05-06T01:00:00"
                moment = datetime(2024, 5, 6, 1, tzinfo=UTC)
                self.assertEqual(parse(stamp + suffix), (moment.date(), moment - timedelta(hours=hours)))

    def test_invalid_package(self) -> None:
        for text in ("2024", "2024-02", "2023-02-29", "20240229", "2024-02-29Z",
                     "2024-02-29T11:12", "2024-02-29T24:00Z", "2024-02-29T11:12.3Z",
                     "2024-02-29T11:12+14:01", "2024-02-29T11:12-12:01",
                     "2024-02-29T11:12+01:60", "2024-02-29T11:12Z\n"):
            with self.subTest(text=text):
                self.assertIsNone(wire.package_day(text))

    def test_invalid_pdf(self) -> None:
        for text in ("D:2024", "202401", "2024010", "20230229", "202401011",
                     "20240101240000", "20240101125960", "20240101120000+01:00",
                     "20240101120000+14'01'", "20240101120000-12'01'",
                     "20240101120000+00'60'", "20240101120000Zextra", "20240101\n",
                     "202401011200Z", "2024010112+01'00'", "20240101120000Z01'00'",
                     "20240101120000+01''", "20240101120000+1'00'"):
            with self.subTest(text=text):
                self.assertIsNone(wire.pdf_day(text))

    def test_upload_by_instant(self) -> None:
        start = datetime(2024, 5, 1, 23, tzinfo=UTC)
        value = wire.Properties(date(2024, 5, 2), start, "Aster")
        self.assertEqual(wire.at_upload(value, start), value)
        self.assertEqual(wire.at_upload(value, start - timedelta(seconds=1)),
                         wire.Properties(None, None, value.author))

    def test_upload_by_utc_day(self) -> None:
        start = datetime(2024, 5, 2, 1, tzinfo=timezone(timedelta(hours=2)))
        value = wire.Properties(date(2024, 5, 2), None, "Aster")
        self.assertEqual(wire.at_upload(value, start), value)
        later = wire.Properties(date(2024, 5, 3), None, value.author)
        self.assertEqual(wire.at_upload(later, start), wire.Properties(None, None, value.author))


class PropertyWireTest(unittest.TestCase):
    def setUp(self) -> None:
        self.day = date(2024, 3, 2)
        self.instant = datetime(2024, 3, 1, 23, tzinfo=UTC)
        self.value = wire.Properties(self.day, self.instant, "Aster Quill")
        self.data = wire.write_wire(wire.PACKAGE_KIND, self.value)

    def test_author(self) -> None:
        self.assertEqual(wire.clean_author(" \tA\u0301\x00ster\n\u2003 Quill\x7f "), "Áster Quill")
        self.assertIsNone(wire.clean_author("\x00 \t\x81"))
        for text in ("Aster \x00 Quill", "Aster\ud800 Quill", " Aster\x1f\x1fQuill "):
            with self.subTest(text=text):
                cleaned = wire.clean_author(text)
                self.assertEqual(cleaned, "Aster Quill")
                self.assertEqual(wire.write_wire(wire.PDF_KIND, wire.Properties(None, None, cleaned)).count(b"\n"), 1)
        prefix = "🌙" * (wire.AUTHOR_LIMIT - 1)
        self.assertEqual(wire.clean_author(prefix + " X"), prefix)
        self.assertEqual(wire.clean_author(prefix + "XY"), prefix + "X")

    def test_hidden_repr(self) -> None:
        self.assertEqual(repr(self.value), repr(wire.Properties(None, None, None)))

    def test_round_trip(self) -> None:
        for kind in (wire.PACKAGE_KIND, wire.PDF_KIND):
            for value in (self.value, wire.Properties(None, None, None),
                          wire.Properties(self.day, None, None),
                          wire.Properties(None, None, "🌙" * wire.AUTHOR_LIMIT)):
                data = wire.write_wire(kind, value)
                self.assertLessEqual(len(data), wire.MAX_WIRE_BYTES)
                self.assertEqual(wire.read_wire(data, kind), value)
        self.assertEqual(json.loads(self.data), {
            "kind": wire.PACKAGE_KIND, "version": wire.WIRE_VERSION,
            "day": "2024-03-02", "instant": "2024-03-01T23:00:00Z", "author": "Aster Quill",
        })

    def refuse(self, data: bytes) -> None:
        with self.assertRaises(wire.PropertyWireError) as caught:
            wire.read_wire(data, wire.PACKAGE_KIND)
        self.assertEqual(caught.exception.args, ())

    def test_shape_and_ceiling(self) -> None:
        self.assertEqual(wire.read_wire(self.data.rjust(wire.MAX_WIRE_BYTES), wire.PACKAGE_KIND), self.value)
        for data in (self.data.rjust(wire.MAX_WIRE_BYTES + 1), self.data.rstrip(), self.data * 2,
                     b"\xff\n", b"{Aster Quill\n", b"[]\n", b'{"day":null,' + self.data[1:],
                     self.data.replace(b", ", b",\n"), b"[" * 1100 + b"\n"):
            self.refuse(data)
        record = json.loads(self.data)
        for key in record:
            self.refuse(json.dumps({k: v for k, v in record.items() if k != key}).encode() + b"\n")

    def test_bad_fields(self) -> None:
        invalid: dict[str, list[object]] = {
            "extra": [None], "kind": [wire.PDF_KIND, "other"],
            "version": [True, float(wire.WIRE_VERSION), wire.WIRE_VERSION + 1],
            "day": [None, False, "20240302", "2024-02-30", wire.DAY_FLOOR.isoformat(), "2024-03-03"],
            "instant": [[], "2024-03-01T23:00:00", "2024-03-01T23:00:00+01:00",
                        "2024-03-01T23:00:00.5Z", "2024-03-01T25:00:00Z"],
            "author": [1, "", " Aster", "A  B", "A\x00B", "A\u0301", "\ud800", "A" * (wire.AUTHOR_LIMIT + 1)],
        }
        for key, values in invalid.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    record = json.loads(self.data)
                    record[key] = value
                    self.refuse(json.dumps(record).encode() + b"\n")

    def test_writer_refuses_unusable_values(self) -> None:
        for value in (wire.Properties(None, self.instant, None),
                      wire.Properties(wire.DAY_FLOOR, None, None),
                      wire.Properties(self.day, self.instant.replace(microsecond=1), None),
                      wire.Properties(self.day, self.instant.replace(tzinfo=None), None),
                      wire.Properties(self.day, self.instant - timedelta(days=1), None),
                      wire.Properties(None, None, " Aster ")):
            with self.assertRaises(wire.PropertyWireError):
                wire.write_wire(wire.PDF_KIND, value)
        with self.assertRaises(wire.PropertyWireError):
            wire.write_wire("unknown", self.value)
