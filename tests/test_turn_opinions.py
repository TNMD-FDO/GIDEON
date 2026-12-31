"""The turn's opinion and section reads, refusals, and connection cleanup."""

import asyncio
import tempfile
import unittest
from dataclasses import replace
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
from gideon.turn import citation, opinions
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
_NO_DOCKET = (*_ROW[:5], None, *_ROW[6:])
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
    "JOIN public.opinions AS s ON s.court = o.court AND s.decided_date = o.decided_date "
    "AND regexp_replace(COALESCE(s.docket, ''), '[^0-9]', '', 'g') "
    "= regexp_replace(COALESCE(o.docket, ''), '[^0-9]', '', 'g') "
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
        self.cursor.fetchall.side_effect = ([
            (blank, "", court, decided, True, None, "unpublished", [], other_cluster, "", None, False, None),
            _ROW,
            (unnamed, None, court, decided, approximate, None, "unknown", cites, cluster_id, None, False, False, None),
        ], [])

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
        self.assertEqual(self.cursor.execute.await_args_list, [
            call(_OPINIONS_QUERY, ([doc_id, unnamed, blank],)),
            call(_SIBLINGS_QUERY, (FICTITIOUS_PIPELINE, [doc_id])),
        ])
        self.assertEqual(self.cursor.fetchall.await_count, 2)
        self.connection.close.assert_awaited_once()

    async def test_header_year_and_date_follow_the_contradiction_mark(self) -> None:
        decided = _ROW[3]
        for mark, expected_year, expected_date in ((True, None, None), (False, decided.year, decided),
                                                   (None, decided.year, decided)):
            with self.subTest(mark=mark):
                self.cursor.fetchall.side_effect = ([(*_ROW[:-2], mark, None)], [])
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
        reported = CaseFacts(str(cluster), cluster, name, status, tuple(cites), False, (cluster,))
        borrowed = replace(reported, borrowed=True, cluster_ids=(cluster, _SLIP_ROW[8]))
        self.assertEqual(record.cases, {
            _SLIP: borrowed, _DOCUMENT: reported, other_slip: replace(borrowed, cluster_ids=(cluster, vendor[8])),
        })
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
            call(_SIBLINGS_QUERY, (FICTITIOUS_PIPELINE, [_SLIP, _DOCUMENT, other_slip])),
            call(_SECTIONS_QUERY, ([_SECTION],)),
        ])
        self.connection.close.assert_awaited_once()

    async def test_docket_and_exact_date_are_required_to_read_siblings(self) -> None:
        for index, value in ((4, True), (5, None), (5, ""), (5, " \t"), (5, "No. ABC"), (5, "９"), (11, True)):
            with self.subTest(index=index, value=value):
                row = (*_SLIP_ROW[:index], value, *_SLIP_ROW[index + 1:])
                self.cursor.fetchall.return_value = [row]
                self.cursor.execute.reset_mock()

                record = await read_opinions(self.record, (_SLIP,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)

                self.cursor.execute.assert_awaited_once_with(_OPINIONS_QUERY, ([_SLIP],))
                self.assertEqual(
                    record.cases[_SLIP],
                    CaseFacts(str(_SLIP_ROW[8]), _SLIP_ROW[8], _SLIP_ROW[1], _SLIP_ROW[6], (), False, (_SLIP_ROW[8],)),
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

    def test_sibling_join_uses_the_index_expression_on_both_dockets(self) -> None:
        migration = Path(__file__).resolve().parents[1] / "migrations/0103_opinions_case_digits_index.sql"
        expression = migration.read_text(encoding="utf-8").split("(court, decided_date, ")[1].removesuffix(");\n")
        self.assertIn(
            expression.replace("docket", "s.docket") + " = " + expression.replace("docket", "o.docket"),
            opinions._SIBLINGS_SQL,
        )
        for condition in (
            "s.court = o.court", "s.decided_date = o.decided_date", "sd.source = d.source",
            "sd.source_snapshot = d.source_snapshot", "sd.status = 'ready'",
            "NOT s.decided_date_is_approximate", "s.decided_date_contradicted IS NOT TRUE",
            "NOT o.decided_date_is_approximate", "o.decided_date_contradicted IS NOT TRUE",
        ):
            with self.subTest(condition=condition):
                self.assertIn(condition, opinions._SIBLINGS_SQL)

    async def test_shared_cites_link_a_chain_and_the_preferred_cluster_renders_for_every_document(self) -> None:
        bridge = "fixture-moonbell-bridge"
        last = "fixture-moonbell-last"
        first_id = _ROW[8]
        preferred = "999 U.S. 901"
        parallel = "999 S. Ct. 902"
        names = ["Moonbell", "Harbor"]
        headers = [
            _ROW,
            (bridge, "Moonbell v. Harbor", *_ROW[2:5], "No. 99900", _ROW[6],
             [parallel, " 999   F.3d\t800 ", preferred], first_id + 2, *_ROW[9:]),
            (last, "Moonbell v. Cobalt", *_ROW[2:5], "No. 99 / 900", _ROW[6],
             [preferred, parallel], first_id + 1, *_ROW[9:-1], names),
        ]
        ids = [last, _DOCUMENT, bridge]
        self.cursor.fetchall.side_effect = (headers, [
            (doc, row[8], row[1], row[6], row[7], None, row[12]) for doc in ids for row in reversed(headers)
        ])
        record = await read_opinions(self.record, ids, (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
        self.assertEqual(self.cursor.execute.await_args_list[-1], call(_SIBLINGS_QUERY, (FICTITIOUS_PIPELINE, ids)))
        expected = CaseFacts(
            str(first_id + 1), first_id + 1, headers[2][1], _ROW[6], (preferred, parallel), False,
            (first_id, first_id + 1, first_id + 2), ("Moonbell", "Harbor"),
        )
        self.assertEqual(record.cases, {last: expected, bridge: expected, _DOCUMENT: replace(expected, borrowed=True)})
        self.assertEqual(record.headers[_DOCUMENT].reporter_cites, tuple(_ROW[7]))

    async def test_a_shared_parallel_cite_can_render_another_cluster_without_borrowing(self) -> None:
        cluster = _ROW[8]
        other = cluster - 1
        shown = "999  F.4th 900"
        self.cursor.fetchall.side_effect = ([_ROW], [
            (_DOCUMENT, other, "Moonbell v. Harbor", _ROW[6], [shown], None, None),
            (_DOCUMENT, cluster + 1, "Moonbell v. Cobalt", _ROW[6], ["999 U.S. 901"], None, None),
        ])
        record = await read_opinions(self.record, (_DOCUMENT,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
        self.assertEqual(record.cases[_DOCUMENT], CaseFacts(
            str(other), other, "Moonbell v. Harbor", _ROW[6], (shown,), False, (other, cluster),
        ))

    async def test_status_or_no_shared_non_vendor_cite_keeps_cited_clusters_apart(self) -> None:
        cluster = _ROW[8]
        own = (*_ROW[:7], [*_ROW[7], *_VENDOR_CITES], *_ROW[8:])
        for status, cites in (
            ("unpublished", _ROW[7]), ("published", ["999 F.3d 801"]),
            ("published", ["999 F.3d 801", *_VENDOR_CITES]), ("published", ["999 f.3d 800"]),
        ):
            with self.subTest(status=status, cites=cites):
                self.cursor.fetchall.side_effect = ([own], [
                    (_DOCUMENT, cluster, _CASE_NAME, _ROW[6], own[7], 800, None),
                    (_DOCUMENT, cluster + 1, "Moonbell v. Harbor", status, cites, 800, None),
                ])
                record = await read_opinions(self.record, (_DOCUMENT,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
                self.assertEqual(record.cases[_DOCUMENT], CaseFacts(
                    str(cluster), cluster, _CASE_NAME, _ROW[6], tuple(own[7]), False, (cluster,),
                ))

    async def test_disagreeing_rows_cannot_lend_or_borrow_even_in_the_requested_cluster(self) -> None:
        cluster = _ROW[8]
        own = (_DOCUMENT, cluster, _CASE_NAME, _ROW[6], _ROW[7], 1000, None)
        sibling = (_DOCUMENT, cluster + 1, "Moonbell v. Harbor", _ROW[6], _ROW[7], 1000, None)
        for row in (own, sibling):
            for index, value in ((2, None), (3, "unpublished"), (4, _ROW[7][::-1]), (6, ["Moonbell", None])):
                with self.subTest(cluster=row[1], field=index):
                    conflict = (*row[:index], value, *row[index + 1:])
                    self.cursor.fetchall.side_effect = ([_ROW], [own, sibling, conflict])
                    record = await read_opinions(self.record, (_DOCUMENT,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
                    self.assertEqual(record.cases[_DOCUMENT], CaseFacts(
                        str(cluster), cluster, _CASE_NAME, _ROW[6], tuple(_ROW[7]), False, (cluster,),
                    ))

    async def test_slip_requires_one_cited_case_with_agreeing_rows(self) -> None:
        slip, cluster, name, status, cites, length, _ = _SIBLING_ROW
        own_cluster = _SLIP_ROW[8]
        other_cluster = own_cluster + 1
        vendor = (slip, other_cluster, None, "unknown", _VENDOR_CITES, length, None)
        another_cited = (slip, other_cluster, None, "unknown", cites, length, None)
        own_facts = CaseFacts(str(own_cluster), own_cluster, _SLIP_ROW[1], _SLIP_ROW[6], (), False, (own_cluster,))
        borrowed = CaseFacts(str(cluster), cluster, name, status, tuple(cites), True, (cluster, own_cluster))
        for rows, expected in (
            ([], own_facts),
            ([_OWN_ROW, vendor], replace(own_facts, cluster_ids=(own_cluster, other_cluster))),
            ([_OWN_ROW, vendor, _SIBLING_ROW], replace(borrowed, cluster_ids=(cluster, own_cluster, other_cluster))),
            ([_OWN_ROW, (slip, cluster, "", status, cites, length, None)], replace(borrowed, case_name=None)),
            ([_OWN_ROW, another_cited, _SIBLING_ROW], own_facts),
            ([_OWN_ROW, _SIBLING_ROW, (slip, cluster, None, status, cites, length, None)], own_facts),
            ([_OWN_ROW, _SIBLING_ROW, (slip, cluster, name, "unpublished", cites, length, None)], own_facts),
            ([_OWN_ROW, _SIBLING_ROW, (slip, cluster, name, status, cites[::-1], length, None)], own_facts),
            ([_OWN_ROW, _SIBLING_ROW, (slip, cluster, name, status, _VENDOR_CITES, length, None)], own_facts),
            ([_OWN_ROW, _SIBLING_ROW, (slip, other_cluster, name, status, cites, length, None),
              (slip, other_cluster, None, status, cites, length, None)], own_facts),
        ):
            with self.subTest(rows=rows):
                self.cursor.fetchall.side_effect = ([_SLIP_ROW], rows)
                record = await read_opinions(self.record, (_SLIP,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
                self.assertEqual(record.cases, {_SLIP: expected})

    async def test_slip_and_cited_sibling_share_a_case_across_docket_forms(self) -> None:
        slip = (*_SLIP_ROW[:5], "No. 99900", *_SLIP_ROW[6:])
        ids = [_SLIP, _DOCUMENT]
        self.cursor.fetchall.side_effect = ([slip, _ROW], [
            (doc, *row[1:]) for doc in ids for row in (_OWN_ROW, _SIBLING_ROW)
        ])
        record = await read_opinions(self.record, ids, (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
        self.assertEqual(self.cursor.execute.await_args_list[-1], call(_SIBLINGS_QUERY, (FICTITIOUS_PIPELINE, ids)))
        self.assertEqual(tuple(record.headers[doc].docket for doc in ids), (slip[5], _ROW[5]))
        cluster = _ROW[8]
        rendered = CaseFacts(
            str(cluster), cluster, _CASE_NAME, _ROW[6], tuple(_ROW[7]), False, (cluster, _SLIP_ROW[8]),
        )
        self.assertEqual(record.cases, {_DOCUMENT: rendered, _SLIP: replace(rendered, borrowed=True)})

    async def test_slip_compares_length_only_with_the_rendered_cluster_of_the_sole_cited_case(self) -> None:
        slip, cluster, _, status, cites, _, _ = _SIBLING_ROW
        own = _SLIP_ROW[8]
        preferred = own + 1
        name = "Moonbell v. Fictitious Wharf"
        parallel = ["999 U.S. 901", cites[0]]
        own_facts = CaseFacts(str(own), own, _SLIP_ROW[1], _SLIP_ROW[6], (), False, (own,))
        joined = CaseFacts(str(preferred), preferred, name, status, tuple(parallel), True, (cluster, own, preferred))
        for rendered_length, other_length, expected in (
            (1000, 2000, joined),
            (2000, 1000, own_facts),
            (None, 1000, own_facts),
        ):
            with self.subTest(rendered_length=rendered_length, other_length=other_length):
                self.cursor.fetchall.side_effect = ([_SLIP_ROW], [
                    _OWN_ROW, (*_SIBLING_ROW[:5], other_length, None),
                    (slip, preferred, name, status, parallel, rendered_length, None),
                ])
                record = await read_opinions(self.record, (_SLIP,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
                self.assertEqual(record.cases[_SLIP], expected)

    async def test_two_separate_cited_cases_on_the_key_cannot_lend_to_a_slip(self) -> None:
        own = _SLIP_ROW[8]
        self.cursor.fetchall.side_effect = ([_SLIP_ROW], [
            _OWN_ROW, _SIBLING_ROW, (_SLIP, own + 1, None, _ROW[6], ["999 U.S. 901"], _OWN_ROW[5], None),
        ])
        record = await read_opinions(self.record, (_SLIP,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
        self.assertEqual(record.cases[_SLIP], CaseFacts(str(own), own, _SLIP_ROW[1], _SLIP_ROW[6], (), False, (own,)))

    async def test_uncited_pair_needs_equal_status_and_both_lengths_within_the_share(self) -> None:
        own = _SLIP_ROW[8]
        lower = own - 1
        name = "Moonbell v. Fictitious Wharf"
        status = _SLIP_ROW[6]
        separate = CaseFacts(str(own), own, _SLIP_ROW[1], status, (), False, (own,))
        joined = CaseFacts(str(lower), lower, name, status, tuple(_VENDOR_CITES), False, (lower, own))
        for other_status, length, expected in (
            (status, 400, joined),
            (status, 399, separate),
            (status, None, separate),
            ("unpublished", 800, separate),
        ):
            with self.subTest(status=other_status, length=length):
                self.cursor.fetchall.side_effect = ([_SLIP_ROW], [
                    _OWN_ROW, (_SLIP, lower, name, other_status, _VENDOR_CITES, length, None),
                ])
                record = await read_opinions(self.record, (_SLIP,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
                self.assertEqual(record.cases[_SLIP], expected)
                self.assertFalse(record.cases[_SLIP].borrowed)

    async def test_uncited_chain_renders_the_lowest_cluster_for_every_member(self) -> None:
        low = _SLIP_ROW[8]
        bridge, high = "fixture-moonbell-middle", "fixture-moonbell-last"
        headers = [
            (high, "Moonbell v. Fictitious Quay", *_SLIP_ROW[2:8], low + 2, *_SLIP_ROW[9:]),
            _SLIP_ROW,
            (bridge, "Moonbell v. Fictitious Wharf", *_SLIP_ROW[2:8], low + 1, *_SLIP_ROW[9:]),
        ]
        ids = [high, _SLIP, bridge]
        lengths = {high: 400, _SLIP: 1600, bridge: 800}
        self.cursor.fetchall.side_effect = (headers, [
            (doc, row[8], row[1], row[6], row[7], lengths[row[0]], None) for doc in ids for row in headers
        ])
        record = await read_opinions(self.record, ids, (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
        expected = CaseFacts(str(low), low, _SLIP_ROW[1], _SLIP_ROW[6], (), False, (low, low + 1, low + 2))
        self.assertEqual(record.cases, dict.fromkeys(ids, expected))

    async def test_remaining_uncited_clusters_cannot_link_back_through_a_slip_that_joined(self) -> None:
        own = _SLIP_ROW[8]
        self.cursor.fetchall.side_effect = ([_SLIP_ROW], [
            (*_OWN_ROW[:5], 400, None), _SIBLING_ROW,
            (_SLIP, own - 2, None, _SLIP_ROW[6], [], 600, None),
            (_SLIP, own + 1, None, _SLIP_ROW[6], [], 300, None),
        ])
        record = await read_opinions(self.record, (_SLIP,), (), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
        self.assertEqual(record.cases[_SLIP], CaseFacts(
            str(own), own, _SLIP_ROW[1], _SLIP_ROW[6], (), False, (own, own + 1),
        ))

    async def test_join_requires_both_cluster_lengths_and_at_least_half_the_longer(self) -> None:
        _, own_cluster, own_name, own_status, own_cites, _, _ = _OWN_ROW
        _, cluster, name, status, cites, _, _ = _SIBLING_ROW
        own = CaseFacts(str(own_cluster), own_cluster, own_name, own_status, tuple(own_cites), False, (own_cluster,))
        borrowed = CaseFacts(str(cluster), cluster, name, status, tuple(cites), True, (cluster, own_cluster))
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
        self.cursor.fetchall.side_effect = ([_NO_DOCKET], [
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
        self.cursor.fetchall.side_effect = ([_NO_DOCKET], [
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
        self.cursor.fetchall.side_effect = ([_NO_DOCKET], rows)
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
        self.cursor.fetchall.side_effect = ([_NO_DOCKET], rows)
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
                self.cursor.fetchall.side_effect = ([_NO_DOCKET], rows)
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
                self.cursor.fetchall.side_effect = ([_NO_DOCKET], [(_SECTION, "1", "markup", None, None, *parent, None)])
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
                    self.cursor.fetchall.side_effect = ([_NO_DOCKET], [(*footnote[:index], value, *footnote[index + 1:])])
                    self.connection.close.reset_mock()
                    with self.assertRaises(TurnFailure) as caught:
                        await read_opinions(self.record, (_DOCUMENT,), (_SECTION,), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
                    self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID, HTTPStatus.BAD_GATEWAY)
                    self.assertNotIn(private, str(caught.exception.to_body()))
                    self.assertNotIn(private, repr(caught.exception))
                    self.connection.close.assert_awaited_once()
        self.cursor.fetchall.side_effect = ([_NO_DOCKET], [(*footnote[:5], None, None, None, "concurring")])
        self.connection.close.reset_mock()
        with self.assertRaises(TurnFailure) as caught:
            await read_opinions(self.record, (_DOCUMENT,), (_SECTION,), pipeline=FICTITIOUS_PIPELINE, connect=self.connect)
        self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID, HTTPStatus.BAD_GATEWAY)
        self.connection.close.assert_awaited_once()

    async def test_malformed_sibling_rows_refuse_even_after_a_valid_candidate(self) -> None:
        invalid_fields = (
            (0, "fixture-unrequested"), (0, 0), (1, True), (1, str(_SIBLING_ROW[1])), (2, 0),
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
            ((None, OperationalError(_CASE_NAME)), ([_NO_DOCKET],), State.RECORD_UNAVAILABLE, HTTPStatus.SERVICE_UNAVAILABLE),
            ((None, None), ([_NO_DOCKET], DataError(_CASE_NAME)), State.RECORD_REPLY_INVALID, HTTPStatus.BAD_GATEWAY),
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
