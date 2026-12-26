"""A heading naming a bare section or rule is held by its paragraph's passages under the eased types."""

import unittest
from dataclasses import replace

from test_turn_citation import fictitious_hit
from test_turn_hold import citation_inputs

from gideon.turn import citation, freeform, hold, notice
from gideon.turn.research import RELEASE_UNIT, RESEARCH_CONFIG


class BareHeadingHold(unittest.TestCase):
    def test_bare_section_and_rule_headings_pass_by_their_number_at_every_split(self) -> None:
        self.assertEqual(freeform.EASED_TYPES, ("bare_section", "bare_rule"))
        base = fictitious_hit()
        section = "The register cites 18 U.S.C. § 9999(a)."
        cases: tuple[tuple[str, str, notice.RemovalReason | None], ...] = (
            ("## § 9999(a)", section, None),
            ("## Rule 99(b)", "The register cites Fed. R. Civ. P. 99(b).", None),
            ("## § 9998(a)", section, "cited_without_passage"),
        )
        body = "The fictitious lantern glows."
        tagged = body.replace(".", " [SRC:1].")
        for heading, passage, reason in cases:
            hit = replace(base, span=citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(passage), passage))
            draft = f"{heading}\n{tagged}"
            expected = heading if reason is None else notice.REMOVAL_NOTICE
            for unit in ("paragraph", "sentence"):
                for split in range(len(draft) + 1):
                    with self.subTest(heading=heading, unit=unit, split=split):
                        reader = citation.TagReader((hit,))
                        gate = hold.ParagraphHold[object](
                            (hit,), {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, open_screen=hold.OpenScreen(0, 0, lambda *_: ()),
                            **citation_inputs(hits=((hit, ()),)),
                        )
                        releases = gate.feed(reader.feed(draft[:split])) + gate.feed(reader.feed(draft[split:]))
                        releases += gate.finish(reader.finish())
                        self.assertEqual(gate.held_sentences, ())
                        final = gate.resolve()
                        assert final is not None
                        self.assertEqual(final.text, f"{expected}\n{body}")
                        self.assertEqual(final.report.headings, hold.HeadingCounts(shown=int(reason is None), removed=int(reason is not None)))
                        self.assertEqual("".join(release.text for release in releases + final.releases), final.text)
                        self.assertEqual(final.sentences[0].reason, reason)
                        if reason is not None:
                            entry = final.report.entries[0]
                            self.assertEqual(notice.removal_reason(entry.check, entry.reason), reason)


if __name__ == "__main__":
    unittest.main()
