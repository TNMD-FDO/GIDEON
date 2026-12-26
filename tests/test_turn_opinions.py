"""The turn's opinion and section reads, refusals, and connection cleanup."""

import asyncio
import tempfile
import unittest
from datetime import date, datetime
from functools import partial
from http import HTTPStatus
from pathlib import Path
from unittest.mock import AsyncMock, call

import anyio
from psycopg import DataError, OperationalError
from test_turn_canonical import FICTITIOUS_PIPELINE
from test_turn_citation import INVALID_FAMILY_NAMES
from test_turn_generation import record_with_rows

from gideon.api.settings import RecordCoordinates
from gideon.turn import citation
from gideon.turn.opinions import TYPED_BY, CaseFacts, OpinionHeader, read_opinions
from gideon.turn.states import State, TurnFailure
from gideon.worker import sectionauthors, sections

_DOCUMENT = "fixture-moonbell-opinion"
_CASE_NAME = "Moonbell v. Cobalt Harbor"
_AUTHOR = "Fictitiousauthor"
_ROW = (
    _DOCUMENT, _CASE_NAME, "fxcourt", date(2099, 3, 4), False, "99-900", "published", ["999 F.4th 900", "999 F.3d 800"], 99001,
    _AUTHOR, True, None, None,
)
_SLIP = "fixture-moonbell-slip"
_SLIP_CITES: list[str] = []
_SLIP_ROW = (_SLIP, "Moonbell v. Harbor", *_ROW[2:6], "unknown", _SLIP_CITES, _ROW[8] + 1, None, None, None, None)
_SIBLING_ROW = (_SLIP, _ROW[8], _CASE_NAME, _ROW[6], _ROW[7], 1000, None)
_OWN_ROW = (_SLIP, _SLIP_ROW[8], _SLIP_ROW[1], _SLIP_ROW[6], _SLIP_CITES, 800, None)
_VENDOR_CITES = ["2099 WL 99009"]
_SECTION = "fixture-footnote-section"
_OPINIONS_QUERY = (
    "SELECT doc_id, case_name, court, decided_date, decided_date_is_approximate, docket, precedential, "
    "reporter_cites, cluster_id, author, en_banc, decided_date_contradicted, caption_family_names "
    "FROM public.opinions WHERE doc_id = ANY(%s)"
)
_SIBLINGS_QUERY = (
    "SELECT o.doc_id, s.cluster_id, s.case_name, s.precedential, s.reporter_cites, "
    "(SELECT max(c.char_end) FROM public.chunks AS c WHERE c.doc_id = s.doc_id AND c.pipeline = %s), s.caption_family_names "
    "FROM public.opinions AS o "
    "JOIN public.documents AS d ON d.doc_id = o.doc_id "
    "JOIN public.opinions AS s ON s.court = o.court AND s.docket = o.docket AND s.decided_date = o.decided_date "
    "JOIN public.documents AS sd ON sd.doc_id = s.doc_id "
    "AND sd.source = d.source AND sd.source_snapshot = d.source_snapshot AND sd.status = 'ready' "
    "WHERE o.doc_id = ANY(%s) "
    "AND NOT o.decided_date_is_approximate AND o.decided_date_contradicted IS NOT TRUE "
    "AND NOT s.decided_date_is_approximate AND s.decided_date_contradicted IS NOT TRUE"
)
_SECTIONS_QUERY = (
    "SELECT s.section_id, s.label, s.typed_by, sa.author, sf.form, p.section_type, p.typed_by, pa.author, pf.form "
    "FROM public.sections AS s "
    "LEFT JOIN public.section_authors AS sa ON sa.section_id = s.section_id AND sa.pipeline = s.pipeline "
    "LEFT JOIN public.section_forms AS sf ON sf.section_id = s.section_id AND sf.pipeline = s.pipeline "
    "LEFT JOIN public.sections AS p ON p.section_id = s.parent_section_id AND p.pipeline = s.pipeline "
    "LEFT JOIN public.section_authors AS pa ON pa.section_id = p.section_id AND pa.pipeline = p.pipeline "
    "LEFT JOIN public.section_forms AS pf ON pf.section_id = p.section_id AND pf.pipeline = p.pipeline "
    "WHERE s.section_id = ANY(%s)"
)


class SectionAuthorCasing(unittest.TestCase):
    def test_turn_and_worker_agree_on_cased_names(self) -> None:
        for name in (
            "", "Quillwhistle", "quillwhistle", "QUILLWHISTLE", "Q", "McQuillwhistle", "McQUILLWHISTLE",
            "DeMosswicket", "O’Quillwhistle", "O'Quillwhistle", "Fable-Quillwhistle", "Élanquill", "ÉLanternquill",
        ):
            with self.subTest(name=name):
                self.assertEqual(citation._is_cased(name), sectionauthors.is_cased(name))


class TurnOpinions(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        password = Path(self.enterContext(tempfile.TemporaryDirectory())) / "password"
        password.write_text("fixture-record-password\n", encoding="utf-8")
        self.record = RecordCoordinates("record.example.invalid", 6543, "fixture-db", "fixture-reader", password)
        self.connection, self.cursor = record_with_rows(())
        self.connect = AsyncMock(return_value=self.connection)

    async def test_one_bound_read_returns_headers_for_distinct_documents(self) -> None:
        doc_id, name, court, decided, approximate, docket, precedential, cites, cluster_id, author, en_banc, _, _ = _ROW
        unnamed, blank = "fixture-unnamed-opinion", "fixture-blank-opinion"
        other_cluster = cluster_id + 1
        self.cursor.fetchall.return_value = [
            (blank, "", court, decided, True, None, "unpublished", [], other_cluster, "", None, False, None),
            _ROW,
            (unnamed, None, court, decided, approximate, None, "unknown", cites, cluster_id, None, False, False, None),
        ]

        record = await read_opinions(self.record, (doc_id, unnamed, doc_id, blank), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)

        self.assertEqual(record.headers, {
            doc_id: OpinionHeader(
                name, court, decided.year, docket, precedential, tuple(cites), decided, cluster_id, author=author, en_banc=en_banc,
            ),
            unnamed: OpinionHeader(
                None, court, decided.year, None, "unknown", tuple(cites), decided, cluster_id, author=None, en_banc=False,
            ),
            blank: OpinionHeader(None, court, None, None, "unpublished", (), None, other_cluster, author=None, en_banc=None),
        })
        self.assertEqual(record.footnote_labels, {})
        self.assertEqual(record.section_authors, {})
        self.assertEqual(record.section_forms, {})
        self.assertEqual(record.parents, {})
        for value in (name, docket, author, *cites):
            self.assertNotIn(value, repr(record))
        self.assertNotIn(author, repr(record.headers[doc_id]))
        for header in record.headers.values():
            self.assertNotIn("en_banc", repr(header))
        self.connect.assert_awaited_once_with(
            host=self.record.host, port=self.record.port, dbname=self.record.database_name,
            user=self.record.role, password=self.record.password_file.read_text(encoding="utf-8").strip(), autocommit=True,
        )
        self.cursor.execute.assert_awaited_once_with(_OPINIONS_QUERY, ([doc_id, unnamed, blank],))
        self.cursor.fetchall.assert_awaited_once()
        self.connection.close.assert_awaited_once()

    async def test_header_year_and_date_follow_the_contradiction_mark(self) -> None:
        decided = _ROW[3]
        for mark, expected_year, expected_date in ((True, None, None), (False, decided.year, decided),
                                                   (None, decided.year, decided)):
            with self.subTest(mark=mark):
                self.cursor.fetchall.return_value = [(*_ROW[:-2], mark, None)]
                record = await read_opinions(self.record, (_DOCUMENT,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
                header = record.headers[_DOCUMENT]
                self.assertEqual((header.year, header.decided_date), (expected_year, expected_date))

    async def test_siblings_are_bound_to_qualifying_documents_in_the_same_ready_source_snapshot(self) -> None:
        other_slip = "fixture-moonbell-vendor-slip"
        vendor = (other_slip, *_SLIP_ROW[1:7], _VENDOR_CITES, _SLIP_ROW[8] + 1, *_SLIP_ROW[9:11], False, None)
        footnote = (_SECTION, "1", "markup", None, None, None, None, None, None)
        self.cursor.fetchall.side_effect = (
            [_SLIP_ROW, _ROW, vendor],
            [
                _OWN_ROW, _SIBLING_ROW, _SIBLING_ROW,
                (other_slip, vendor[8], vendor[1], vendor[6], vendor[7], _OWN_ROW[-2], None),
                (other_slip, *_SIBLING_ROW[1:]),
            ],
            [footnote],
        )

        record = await read_opinions(
            self.record, (_SLIP, _DOCUMENT, other_slip, _SLIP), (_SECTION,), pipeline=FICTITIOUS_PIPELINE, connect=self.connect,
        )

        _, cluster, name, status, cites, _, _ = _SIBLING_ROW
        reported = CaseFacts(str(cluster), cluster, name, status, tuple(cites), False)
        borrowed = CaseFacts(str(cluster), cluster, name, status, tuple(cites), True)
        self.assertEqual(record.cases, {_SLIP: borrowed, _DOCUMENT: reported, other_slip: borrowed})
        self.assertEqual(record.headers[_SLIP].case_name, _SLIP_ROW[1])
        self.assertEqual(record.headers[_SLIP].precedential, _SLIP_ROW[6])
        self.assertEqual(record.headers[_SLIP].reporter_cites, ())
        self.assertEqual(record.headers[other_slip].reporter_cites, tuple(_VENDOR_CITES))
        self.assertEqual(record.footnote_labels, {_SECTION: footnote[1]})
        for value in (name, *cites):
            self.assertNotIn(value, repr(borrowed))
            self.assertNotIn(value, repr(record))
        self.connect.assert_awaited_once()
        self.connection.cursor.assert_called_once_with()
        self.assertEqual(self.cursor.execute.await_args_list, [
            call(_OPINIONS_QUERY, ([_SLIP, _DOCUMENT, other_slip],)),
            call(_SIBLINGS_QUERY, (FICTITIOUS_PIPELINE, [_SLIP, other_slip])),
            call(_SECTIONS_QUERY, ([_SECTION],)),
        ])
        self.connection.close.assert_awaited_once()

    async def test_docket_and_exact_date_are_required_to_read_siblings(self) -> None:
        for index, value in ((4, True), (5, None), (5, ""), (5, " \t"), (11, True)):
            with self.subTest(index=index, value=value):
                row = (*_SLIP_ROW[:index], value, *_SLIP_ROW[index + 1:])
                self.cursor.fetchall.return_value = [row]
                self.cursor.execute.reset_mock()

                record = await read_opinions(self.record, (_SLIP,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)

                self.cursor.execute.assert_awaited_once_with(_OPINIONS_QUERY, ([_SLIP],))
                self.assertEqual(
                    record.cases[_SLIP],
                    CaseFacts(str(_SLIP_ROW[8]), _SLIP_ROW[8], _SLIP_ROW[1], _SLIP_ROW[6], (), False),
                )

    async def test_family_names_follow_the_case_including_a_borrowed_sibling(self) -> None:
        reported_names = ["Moonbell", "Harbor"]
        slip_names = ["Moonbell", None]
        reported = (*_ROW[:-1], reported_names)
        slip = (*_SLIP_ROW[:-1], slip_names)
        sibling = (*_SIBLING_ROW[:-1], reported_names)
        self.cursor.fetchall.side_effect = ([reported, slip], [(*_OWN_ROW[:-1], slip_names), sibling])
        record = await read_opinions(self.record, (_DOCUMENT, _SLIP), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
        self.assertEqual(record.headers[_DOCUMENT].family_names, ("Moonbell", "Harbor"))
        self.assertEqual(record.headers[_SLIP].family_names, ("Moonbell", None))
        self.assertEqual(record.cases[_DOCUMENT].family_names, ("Moonbell", "Harbor"))
        self.assertEqual(record.cases[_SLIP].family_names, ("Moonbell", "Harbor"))
        self.assertTrue(record.cases[_SLIP].borrowed)
        self.assertEqual(record.cases[_SLIP].case_name, _CASE_NAME)
        for value in (*reported_names, "family_names"):
            self.assertNotIn(value, repr(record))

        self.cursor.fetchall.side_effect = ([reported, slip], [(*_OWN_ROW[:-1], slip_names), sibling,
                                                               (*_SIBLING_ROW[:-1], [None, "Harbor"])])
        record = await read_opinions(self.record, (_DOCUMENT, _SLIP), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
        self.assertFalse(record.cases[_SLIP].borrowed)
        self.assertEqual(record.cases[_SLIP].family_names, ("Moonbell", None))

    async def test_only_one_cited_cluster_with_agreeing_rows_can_be_borrowed(self) -> None:
        slip, cluster, name, status, cites, length, _ = _SIBLING_ROW
        own_cluster = _SLIP_ROW[8]
        other_cluster = own_cluster + 1
        own = (slip, own_cluster, name, status, cites, length, None)
        vendor = (slip, other_cluster, None, "unknown", _VENDOR_CITES, length, None)
        another_cited = (slip, other_cluster, None, "unknown", cites, length, None)
        own_facts = CaseFacts(str(own_cluster), own_cluster, _SLIP_ROW[1], _SLIP_ROW[6], (), False)
        borrowed = CaseFacts(str(cluster), cluster, name, status, tuple(cites), True)
        for rows, expected in (
            ([], own_facts),
            ([own, vendor], own_facts),
            ([own, vendor, _SIBLING_ROW], borrowed),
            ([own, (slip, cluster, "", status, cites, length, None)], CaseFacts(str(cluster), cluster, None, status, tuple(cites), True)),
            ([own, another_cited, _SIBLING_ROW], own_facts),
            ([own, _SIBLING_ROW, (slip, cluster, None, status, cites, length, None)], own_facts),
            ([own, _SIBLING_ROW, (slip, cluster, name, "unpublished", cites, length, None)], own_facts),
            ([own, _SIBLING_ROW, (slip, cluster, name, status, cites[::-1], length, None)], own_facts),
            ([own, _SIBLING_ROW, (slip, cluster, name, status, _VENDOR_CITES, length, None)], own_facts),
            ([own, _SIBLING_ROW, (slip, cluster, name, status, _VENDOR_CITES, length, None), another_cited], own_facts),
        ):
            with self.subTest(rows=rows):
                self.cursor.fetchall.side_effect = ([_SLIP_ROW], rows)

                record = await read_opinions(self.record, (_SLIP,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)

                self.assertEqual(record.cases, {_SLIP: expected})

    async def test_join_requires_both_cluster_lengths_and_at_least_half_the_longer(self) -> None:
        _, own_cluster, own_name, own_status, own_cites, _, _ = _OWN_ROW
        _, cluster, name, status, cites, _, _ = _SIBLING_ROW
        own = CaseFacts(str(own_cluster), own_cluster, own_name, own_status, tuple(own_cites), False)
        borrowed = CaseFacts(str(cluster), cluster, name, status, tuple(cites), True)
        for own_lengths, sibling_lengths, expected in (
            ((501,), (1000,), borrowed),
            ((500,), (1000,), borrowed),
            ((499,), (1000,), own),
            ((1000,), (501,), borrowed),
            ((1000,), (500,), borrowed),
            ((1000,), (499,), own),
            ((None,), (1000,), own),
            ((1000,), (None,), own),
            ((300, 600, 400), (1000,), borrowed),
            ((1000,), (300, 600, 400), borrowed),
            ((1000,), (300, 2500, 400), own),
        ):
            with self.subTest(own_lengths=own_lengths, sibling_lengths=sibling_lengths):
                self.cursor.fetchall.side_effect = ([_SLIP_ROW], [
                    *((*_OWN_ROW[:-2], length, None) for length in own_lengths),
                    *((*_SIBLING_ROW[:-2], length, None) for length in sibling_lengths),
                ])

                record = await read_opinions(self.record, (_SLIP,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)

                self.assertEqual(record.cases, {_SLIP: expected})

    async def test_distinct_footnotes_use_a_second_statement_on_the_same_connection(self) -> None:
        unnumbered = "fixture-unnumbered-section"
        label = "Fictitious private label"
        parent_author = "Fictitiousquillwhistle"
        parent_form = "concurring in the judgment"
        parent = ("concurrence", "line", parent_author, parent_form)
        self.cursor.fetchall.side_effect = ([_ROW], [
            (unnumbered, None, "markup", None, None, None, None, None, None),
            (_SECTION, label, "markup", None, None, *parent),
        ])

        record = await read_opinions(self.record, (_DOCUMENT,), (_SECTION, unnumbered, _SECTION), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)

        self.assertEqual(set(record.headers), {_DOCUMENT})
        self.assertEqual(record.footnote_labels, {_SECTION: label, unnumbered: None})
        self.assertEqual(record.typed_by, dict.fromkeys((_SECTION, unnumbered), "markup"))
        self.assertEqual(record.parents, {_SECTION: parent})
        self.assertEqual(record.footnote_parent(_SECTION), (parent[0], parent_author, parent_form))
        self.assertEqual(record.footnote_parent(unnumbered), (None, None, None))
        self.assertNotIn(parent_author, repr(record))
        self.assertNotIn(parent_form, repr(record))
        self.assertNotIn(label, repr(record))
        self.connect.assert_awaited_once()
        self.assertEqual(self.cursor.execute.await_args_list, [
            call(_OPINIONS_QUERY, ([_DOCUMENT],)),
            call(_SECTIONS_QUERY, ([_SECTION, unnumbered],)),
        ])
        self.assertEqual(self.cursor.fetchall.await_count, 2)
        self.connection.close.assert_awaited_once()

    async def test_separate_section_authors_follow_the_typing_source(self) -> None:
        self.assertEqual(TYPED_BY, sections.TYPED_BY)
        section_sources = {f"fixture-separate-{source}": source for source in sections.TYPED_BY}
        empty = {f"fixture-empty-{source}-author": source for source in ("row", "line")}
        absent = {f"fixture-absent-{source}-author": source for source in ("row", "line")}
        section_sources.update(empty | absent)
        section_name = "Fictitiousquillwhistle"
        saved_authors = {f"fixture-separate-{source}": section_name for source in ("row", "line", "element")}
        self.cursor.fetchall.side_effect = ([_ROW], [
            (section_id, None, source, "" if section_id in empty else saved_authors.get(section_id),
             None, None, None, None, None)
            for section_id, source in section_sources.items()
        ])

        record = await read_opinions(self.record, (_DOCUMENT,), section_sources, pipeline=FICTITIOUS_PIPELINE, connect=self.connect)

        self.assertEqual(record.typed_by, section_sources)
        self.assertEqual(record.section_authors, saved_authors)
        self.assertEqual(record.headers[_DOCUMENT].author, _AUTHOR)
        self.assertNotIn(section_name, repr(record))
        self.assertEqual(self.cursor.execute.await_args_list, [
            call(_OPINIONS_QUERY, ([_DOCUMENT],)),
            call(_SECTIONS_QUERY, (list(section_sources),)),
        ])
        for section_type, named in (
            ("concurrence", True), ("dissent", True), ("concurrence_dissent", True),
            ("majority", False), ("footnote", False),
        ):
            for section_id, source in section_sources.items():
                with self.subTest(section_type=section_type, section_id=section_id):
                    expected = saved_authors.get(section_id) if named and source in ("row", "line") else None
                    self.assertEqual(record.section_author(_DOCUMENT, section_id, section_type), expected)

    async def test_forms_follow_the_named_type_regardless_of_typing_source(self) -> None:
        rows = [
            (f"fixture-{source}-{index}", None, source, None, form, None, None, None, None)
            for source in sections.TYPED_BY
            for index, form in enumerate((*citation.SECTION_FORMS, None))
        ]
        self.cursor.fetchall.side_effect = ([_ROW], rows)
        record = await read_opinions(
            self.record, (_DOCUMENT,), (row[0] for row in rows), pipeline=FICTITIOUS_PIPELINE, connect=self.connect,
        )
        self.assertEqual(record.section_forms, {row[0]: row[4] for row in rows if row[4] is not None})
        for section_id, _, source, _, form, *_ in rows:
            for section_type in sections.SECTION_TYPES:
                with self.subTest(section_type=section_type, source=source, form=form):
                    expected = form if section_type in citation.NAMED_SECTIONS else None
                    self.assertEqual(record.section_form(section_id, section_type), expected)
        self.assertIsNone(record.section_form("fixture-absent-section", "concurrence"))
        for form in citation.SECTION_FORMS:
            self.assertNotIn(form, repr(record))

    async def test_footnote_parent_authors_follow_the_parent_typing_source(self) -> None:
        author = "Fictitiousmosswicket"
        form = "dissenting in part"
        rows = [
            (f"fixture-{section_type}-{source}-{index}", None, "markup", None, None,
             section_type, source, stored, parent_form)
            for section_type in sections.SECTION_TYPES
            for source in sections.TYPED_BY
            for index, (stored, parent_form) in enumerate(((author, form), (None, form), ("", None)))
        ]
        self.cursor.fetchall.side_effect = ([_ROW], rows)
        record = await read_opinions(
            self.record, (_DOCUMENT,), (row[0] for row in rows), pipeline=FICTITIOUS_PIPELINE, connect=self.connect,
        )
        for section_id, _, _, _, _, section_type, source, stored, parent_form in rows:
            with self.subTest(section_type=section_type, source=source, author=stored):
                self.assertEqual(record.parents[section_id], (section_type, source, stored or None, parent_form))
                named = section_type in citation.NAMED_SECTIONS
                eligible = named and source in ("row", "line")
                self.assertEqual(record.footnote_parent(section_id), (
                    section_type, (stored or None) if eligible else None, parent_form if named else None,
                ))
        self.assertEqual(record.footnote_parent("fixture-absent-section"), (None, None, None))
        self.assertNotIn(author, repr(record))
        self.assertNotIn(form, repr(record))

    def assert_refusal(self, failure: TurnFailure, state: State, status: HTTPStatus) -> None:
        self.assertEqual((failure.state, failure.word, failure.status), (state, "opinions", status))
        self.assertEqual(failure.to_body()["error"]["param"], "opinions")
        for name in (_CASE_NAME, _AUTHOR, _DOCUMENT):
            self.assertNotIn(name, str(failure.to_body()))

    async def test_missing_duplicate_extra_and_malformed_rows_all_refuse(self) -> None:
        malformed_fields = (
            (0, 123), (1, 123), (2, None), (2, " "),
            (3, _ROW[3].isoformat()), (3, datetime.combine(_ROW[3], datetime.min.time())), (4, 1),
            (5, 123), (6, None), (6, "fictitious status"),
            (7, None), (7, tuple(_ROW[7])), (7, [123]), (7, [""]), (7, ["\t "]),
            (8, None), (8, str(_ROW[8])), (8, True),
            (9, 123), (10, 1), (10, 0), (10, "true"), (11, 1), (11, 0), (11, "true"),
            *((12, value) for value in INVALID_FAMILY_NAMES),
        )
        bad_rows = [(*_ROW[:index], value, *_ROW[index + 1:]) for index, value in malformed_fields]
        row_sets = (
            [], [_ROW, _ROW], [_ROW, ("fixture-extra-opinion", *_ROW[1:])], [_ROW[:-1]], *([row] for row in bad_rows),
        )
        for rows in row_sets:
            with self.subTest(rows=rows):
                self.cursor.fetchall.return_value = rows
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_opinions(self.record, (_DOCUMENT,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID, HTTPStatus.BAD_GATEWAY)
                self.connection.close.assert_awaited_once()

    async def test_missing_duplicate_extra_and_malformed_section_rows_all_refuse(self) -> None:
        footnote = (_SECTION, "1", "markup", None, None, None, None, None, None)
        for rows in (
            [], [footnote, footnote], [footnote, ("fixture-extra-section", *footnote[1:])],
            [list(footnote)], [footnote[:-1]], [(*footnote, None)], [(123, *footnote[1:])],
            [(_SECTION, 1, *footnote[2:])], [(_SECTION, "1", "fictitious source", *footnote[3:])],
            [(_SECTION, "1", None, *footnote[3:])], [(_SECTION, None, "line", 123, *footnote[4:])],
        ):
            with self.subTest(rows=rows):
                self.cursor.fetchall.side_effect = ([_ROW], rows)
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_opinions(self.record, (_DOCUMENT,), (_SECTION,), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID, HTTPStatus.BAD_GATEWAY)
                self.connection.close.assert_awaited_once()

    async def test_malformed_parent_columns_refuse_without_record_text(self) -> None:
        private = "Fictitious private parent value"
        for parent in (
            (private, "line", None), (123, "line", None),
            ("dissent", private, None), ("dissent", 123, None), ("dissent", None, None),
            ("dissent", "row", 123), (None, None, private), (None, "row", None),
        ):
            with self.subTest(parent=parent):
                self.cursor.fetchall.side_effect = ([_ROW], [(_SECTION, "1", "markup", None, None, *parent, None)])
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_opinions(self.record, (_DOCUMENT,), (_SECTION,), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID, HTTPStatus.BAD_GATEWAY)
                self.assertNotIn(private, str(caught.exception.to_body()))
                self.assertNotIn(private, repr(caught.exception))
                self.connection.close.assert_awaited_once()

    async def test_bad_section_and_parent_forms_refuse_without_record_text(self) -> None:
        private = "Fictitious private form"
        footnote = (_SECTION, "1", "markup", None, None, "concurrence", "row", None, None)
        bad_values: tuple[object, ...] = (private, "", " ", "CONCURRING", 123, True, [], {})
        for index in (4, 8):
            for value in bad_values:
                with self.subTest(index=index, value=value):
                    self.cursor.fetchall.side_effect = ([_ROW], [(*footnote[:index], value, *footnote[index + 1:])])
                    self.connection.close.reset_mock()
                    with self.assertRaises(TurnFailure) as caught:
                        await read_opinions(self.record, (_DOCUMENT,), (_SECTION,), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
                    self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID, HTTPStatus.BAD_GATEWAY)
                    self.assertNotIn(private, str(caught.exception.to_body()))
                    self.assertNotIn(private, repr(caught.exception))
                    self.connection.close.assert_awaited_once()
        self.cursor.fetchall.side_effect = ([_ROW], [(*footnote[:5], None, None, None, "concurring")])
        self.connection.close.reset_mock()
        with self.assertRaises(TurnFailure) as caught:
            await read_opinions(self.record, (_DOCUMENT,), (_SECTION,), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
        self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID, HTTPStatus.BAD_GATEWAY)
        self.connection.close.assert_awaited_once()

    async def test_malformed_sibling_rows_refuse_even_after_a_valid_candidate(self) -> None:
        invalid_fields = (
            (0, _DOCUMENT), (0, 0), (1, True), (1, str(_SIBLING_ROW[1])), (2, 0),
            (3, None), (3, "fictitious status"), (4, None), (4, tuple(_SIBLING_ROW[4])),
            (4, [0]), (4, [" \t"]), (5, 0), (5, -1), (5, True), (5, "1000"),
            *((6, value) for value in INVALID_FAMILY_NAMES),
        )
        malformed = [(*_SIBLING_ROW[:index], value, *_SIBLING_ROW[index + 1:]) for index, value in invalid_fields]
        for row in (list(_SIBLING_ROW), _SIBLING_ROW[:-1], (*_SIBLING_ROW, None), *malformed):
            with self.subTest(row=row):
                self.cursor.fetchall.side_effect = ([_SLIP_ROW, _ROW], [_SIBLING_ROW, row])
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_opinions(self.record, (_SLIP, _DOCUMENT), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID, HTTPStatus.BAD_GATEWAY)
                self.connection.close.assert_awaited_once()

    async def test_footnote_statement_and_decoding_failures_use_the_opinions_word(self) -> None:
        for execute, rows, state, status in (
            ((None, OperationalError(_CASE_NAME)), ([_ROW],), State.RECORD_UNAVAILABLE, HTTPStatus.SERVICE_UNAVAILABLE),
            ((None, None), ([_ROW], DataError(_CASE_NAME)), State.RECORD_REPLY_INVALID, HTTPStatus.BAD_GATEWAY),
        ):
            with self.subTest(state=state):
                self.cursor.execute.side_effect = execute
                self.cursor.fetchall.side_effect = rows
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_opinions(self.record, (_DOCUMENT,), (_SECTION,), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
                self.assert_refusal(caught.exception, state, status)
                self.connection.close.assert_awaited_once()

    async def test_failed_connect_or_statement_refuses_with_no_driver_detail(self) -> None:
        for operation in (self.connect, self.cursor.execute):
            with self.subTest(operation=operation):
                operation.side_effect = OperationalError(_CASE_NAME)
                with self.assertRaises(TurnFailure) as caught:
                    await read_opinions(self.record, (_DOCUMENT,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_UNAVAILABLE, HTTPStatus.SERVICE_UNAVAILABLE)
                operation.side_effect = None
        self.connection.close.assert_awaited_once()

    async def test_unreadable_or_empty_password_refuses_before_connect(self) -> None:
        for password in (" \n", None):
            with self.subTest(password=password):
                if password is None:
                    self.record.password_file.unlink()
                else:
                    self.record.password_file.write_text(password, encoding="utf-8")
                with self.assertRaises(TurnFailure) as caught:
                    await read_opinions(self.record, (_DOCUMENT,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_UNAVAILABLE, HTTPStatus.SERVICE_UNAVAILABLE)
        self.connect.assert_not_awaited()

    async def test_undecodable_record_data_is_an_invalid_reply(self) -> None:
        self.cursor.fetchall.side_effect = DataError(_CASE_NAME)
        with self.assertRaises(TurnFailure) as caught:
            await read_opinions(self.record, (_DOCUMENT,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
        self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID, HTTPStatus.BAD_GATEWAY)
        self.connection.close.assert_awaited_once()

    async def test_deadline_covers_connect_and_each_statement(self) -> None:
        cancelled: list[bool] = []

        async def stall(*args: object, **kwargs: object) -> None:
            try:
                await asyncio.Future()
            finally:
                cancelled.append(self.connection.close.await_count == 1)

        async def stall_at(expected: str, query: str, _: object) -> None:
            if query == expected:
                await stall()

        for stage, connect, execute, connected in (
            ("connect", stall, None, False), ("opinions", None, stall, True),
            ("siblings", None, partial(stall_at, _SIBLINGS_QUERY), True),
            ("footnotes", None, partial(stall_at, _SECTIONS_QUERY), True),
        ):
            with self.subTest(stage=stage):
                self.connect.side_effect = connect
                self.cursor.execute.side_effect = execute
                self.cursor.fetchall.side_effect = ([_SLIP_ROW], [])
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_opinions(self.record, (_SLIP,), (_SECTION,), pipeline=FICTITIOUS_PIPELINE, connect=self.connect, timeout=0)
                self.assert_refusal(caught.exception, State.RETRIEVAL_TIMEOUT, HTTPStatus.GATEWAY_TIMEOUT)
                self.assertEqual(cancelled.pop(), connected)
                self.assertEqual(self.connection.close.await_count, int(connected))

    async def test_disconnect_closes_before_waiting_for_the_driver(self) -> None:
        reading = asyncio.Event()
        closed = asyncio.Event()
        cancelled = asyncio.Event()

        async def stall(*args: object) -> None:
            reading.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.wait_for(closed.wait(), timeout=1)
                cancelled.set()

        async def close() -> None:
            await asyncio.sleep(0)
            closed.set()

        self.cursor.execute.side_effect = stall
        self.connection.close.side_effect = close
        async with anyio.create_task_group() as group:
            group.start_soon(partial(read_opinions, self.record, (_DOCUMENT,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect))
            await reading.wait()
            group.cancel_scope.cancel()

        self.connection.close.assert_awaited_once()
        self.assertTrue(closed.is_set())
        self.assertTrue(cancelled.is_set())
