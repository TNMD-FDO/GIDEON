"""List labels and note sequences over hand-written Word parts."""

import io
import unittest
import zipfile

from parse_type_cases import zip_bytes

from gideon.parse import word_numbers, word_styles
from gideon.parse.package import Package

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _level(index: int, pattern: str, fmt: str = "decimal", start: int = 1, extra: str = "") -> str:
    return f"""<w:lvl w:ilvl="{index}"><w:start w:val="{start}"/><w:numFmt w:val="{fmt}"/>
        <w:lvlText w:val="{pattern}"/>{extra}</w:lvl>"""


def _list(levels: str, instances: str = "", styles: str = "") -> word_numbers.Numbering:
    numbering = f"""<w:numbering xmlns:w="{_W}">
        <w:abstractNum w:abstractNumId="5">{levels}</w:abstractNum>
        <w:num w:numId="3"><w:abstractNumId w:val="5"/></w:num>{instances}</w:numbering>"""
    parts = {"lists.xml": numbering, "styles.xml": f'<w:styles xmlns:w="{_W}">{styles}</w:styles>'}
    with zipfile.ZipFile(io.BytesIO(zip_bytes(parts))) as archive:
        package = Package(archive)
        return word_numbers.read(package, "lists.xml", word_styles.read(package, "styles.xml"))


class ListNumbers(unittest.TestCase):
    def test_formats_and_boundaries(self) -> None:
        for fmt, start, expected in (
            ("decimalZero", 9, ["09", "10"]),
            ("lowerLetter", 26, ["z", "aa", "bb"]),
            ("upperLetter", 52, ["ZZ", "AAA"]),
            ("upperRoman", 3999, ["MMMCMXCIX", None]),
            ("lowerRoman", 44, ["xliv", "xlv"]),
            ("chicago", 4, ["§", "**", "††"]),
            ("chicago", 116, ["§" * 29, None]),
            ("none", 1, [""]),
            ("bullet", 1, [""]),
            ("ordinal", 1, [None]),
        ):
            with self.subTest(fmt=fmt, start=start):
                numbers = _list(_level(0, "%1", fmt, start))
                for label in expected:
                    result = numbers.advance("3", "0")
                    if label is None:
                        self.assertIsNone(result)
                    else:
                        self.assertEqual(result, (label, " " if label else ""))

    def test_zero_and_unsupported_formats(self) -> None:
        for fmt in ("decimalZero", "upperRoman", "lowerLetter", "chicago", "hex", "custom", "cardinalText"):
            with self.subTest(fmt=fmt):
                numbers = _list(_level(0, "%1", fmt, 0))
                self.assertIsNone(numbers.advance("3", "0"))

    def test_language_and_legal_placeholders(self) -> None:
        for language, expected in (("en-GB", "IV(b)"), ("fr-FR", None)):
            defaults = f"""<w:docDefaults><w:rPrDefault><w:rPr><w:lang w:val="{language}"/>
                </w:rPr></w:rPrDefault></w:docDefaults>"""
            levels = (
                _level(0, "%1", "upperRoman", 4)
                + _level(1, "%1(%2)", "lowerLetter", 2)
                + _level(2, "%1.%2.%3", "upperRoman", 6, "<w:isLgl/>")
            )
            numbers = _list(levels, styles=defaults)
            self.assertEqual(numbers.advance("3", "0"), ("IV", " "))
            self.assertEqual(numbers.advance("3", "1"), (expected, " ") if expected else None)
            self.assertEqual(numbers.advance("3", "2"), ("4.2.6", " "))

    def test_legal_none_and_decimal_zero(self) -> None:
        for fmt, label in (("none", ("(1)", " ")), ("decimalZero", None)):
            numbers = _list(_level(0, "%1", fmt) + _level(1, "%1(%2)", extra="<w:isLgl/>"))
            numbers.advance("3", "0")
            self.assertEqual(numbers.advance("3", "1"), label)

    def test_pattern_limits(self) -> None:
        for pattern, expected in (
            ("%2", None), ("%1" * 10, None), ("%1" * 9, ("1" * 9, " ")),
            ("x" * 30 + "%1", ("x" * 30 + "1", " ")), ("x" * 31 + "%1", None),
        ):
            with self.subTest(pattern=pattern):
                self.assertEqual(_list(_level(0, pattern)).advance("3", "0"), expected)

    def test_restart_trigger_and_never(self) -> None:
        for trigger, expected in (
            (0, ["1", "2", "3"]), (1, ["1", "2", "1"]), (2, ["1", "1", "1"]), (3, ["1", "1", "1"]),
        ):
            with self.subTest(trigger=trigger):
                restart = f'<w:lvlRestart w:val="{trigger}"/>'
                levels = _level(0, "%1") + _level(1, "%2") + _level(2, "%3", extra=restart)
                numbers = _list(levels)
                labels = [numbers.advance("3", level) for level in "01212012"]
                self.assertEqual([labels[i] for i in (2, 4, 7)], [(value, " ") for value in expected])

    def test_shared_counter_and_first_use_of_override(self) -> None:
        for override, expected in (
            ("", ["1", "2", "3", "4", "5"]),
            ('<w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/></w:lvlOverride>', ["1", "2", "1", "2", "3"]),
        ):
            second = f'<w:num w:numId="8"><w:abstractNumId w:val="5"/>{override}</w:num>'
            numbers = _list(_level(0, "%1"), second)
            self.assertEqual([numbers.advance(item, "0") for item in "33838"], [(value, " ") for value in expected])

    def test_unseen_item_may_have_used_its_start_override(self) -> None:
        for override, expected in ((5, None), (1, ("2.1", " "))):
            with self.subTest(override=override):
                second = f"""<w:num w:numId="8"><w:abstractNumId w:val="5"/>
                    <w:lvlOverride w:ilvl="1"><w:startOverride w:val="{override}"/></w:lvlOverride></w:num>"""
                numbers = _list(_level(0, "%1.") + _level(1, "%1.%2"), second)
                self.assertEqual(numbers.advance("8", "0"), ("1.", " "))
                # A hidden item may or may not have taken the override before its parent restarts it.
                self.assertIsNone(numbers.advance("8", "1", uncertain=True))
                self.assertEqual(numbers.advance("8", "0"), ("2.", " "))
                self.assertEqual(numbers.advance("8", "1"), expected)

    def test_an_agreeing_override_keeps_another_instances_doubt(self) -> None:
        instances = """
            <w:num w:numId="8"><w:abstractNumId w:val="5"/>
              <w:lvlOverride w:ilvl="1"><w:startOverride w:val="5"/></w:lvlOverride></w:num>
            <w:num w:numId="9"><w:abstractNumId w:val="5"/>
              <w:lvlOverride w:ilvl="1"><w:startOverride w:val="1"/></w:lvlOverride></w:num>"""
        numbers = _list(_level(0, "%1.") + _level(1, "%1.%2"), instances)
        self.assertEqual(numbers.advance("8", "0"), ("1.", " "))
        self.assertIsNone(numbers.advance("8", "1", uncertain=True))
        # The second instance's own override sets its value outright, but settles nothing for the first.
        self.assertEqual(numbers.advance("9", "1"), ("1.1", " "))
        self.assertEqual(numbers.advance("8", "0"), ("2.", " "))
        self.assertIsNone(numbers.advance("8", "1"))

    def test_a_fresh_override_after_an_unseen_one_is_settled(self) -> None:
        instances = """
            <w:num w:numId="8"><w:abstractNumId w:val="5"/>
              <w:lvlOverride w:ilvl="1"><w:startOverride w:val="5"/></w:lvlOverride></w:num>
            <w:num w:numId="9"><w:abstractNumId w:val="5"/>
              <w:lvlOverride w:ilvl="1"><w:startOverride w:val="1"/></w:lvlOverride></w:num>"""
        numbers = _list(_level(0, "%1.") + _level(1, "%1.%2"), instances)
        self.assertEqual(numbers.advance("8", "0"), ("1.", " "))
        self.assertIsNone(numbers.advance("8", "1", uncertain=True))
        self.assertEqual(numbers.advance("8", "0"), ("2.", " "))
        self.assertEqual([numbers.advance("9", "1") for _ in range(2)], [("2.1", " "), ("2.2", " ")])

    def test_an_unseen_override_unsettles_the_shared_level_for_every_instance(self) -> None:
        instances = """
            <w:num w:numId="8"><w:abstractNumId w:val="5"/>
              <w:lvlOverride w:ilvl="1"><w:startOverride w:val="5"/></w:lvlOverride></w:num>
            <w:num w:numId="9"><w:abstractNumId w:val="5"/></w:num>"""
        numbers = _list(_level(0, "%1.") + _level(1, "%1.%2"), instances)
        self.assertEqual(numbers.advance("8", "0"), ("1.", " "))
        self.assertIsNone(numbers.advance("8", "1", uncertain=True))
        self.assertEqual(numbers.advance("8", "0"), ("2.", " "))
        # After the restart the shared level may return to the override or to the abstract start.
        self.assertIsNone(numbers.advance("9", "1"))

    def test_the_last_visible_override_names_the_restarts_candidates(self) -> None:
        instances = """
            <w:num w:numId="8"><w:abstractNumId w:val="5"/>
              <w:lvlOverride w:ilvl="1"><w:startOverride w:val="5"/></w:lvlOverride></w:num>
            <w:num w:numId="9"><w:abstractNumId w:val="5"/>
              <w:lvlOverride w:ilvl="1"><w:startOverride w:val="1"/></w:lvlOverride></w:num>"""
        numbers = _list(_level(0, "%1.") + _level(1, "%1.%2"), instances)
        self.assertEqual(
            [numbers.advance(identifier, level) for identifier, level in (("8", "0"), ("8", "1"), ("9", "1"), ("8", "0"))],
            [("1.", " "), ("1.5", " "), ("1.1", " "), ("2.", " ")],
        )
        # The last override to take effect agrees with the abstract start, so the restart is settled.
        self.assertEqual(numbers.advance("9", "1"), ("2.1", " "))

    def test_replacement_ignores_its_start(self) -> None:
        second = f"""<w:num w:numId="8"><w:abstractNumId w:val="5"/>
            <w:lvlOverride w:ilvl="0">{_level(0, "[%1]", start=7)}</w:lvlOverride></w:num>"""
        numbers = _list(_level(0, "%1", start=0), second)
        self.assertEqual(numbers.advance("8", "0"), ("[0]", " "))
        self.assertEqual(numbers.advance("3", "0"), ("1", " "))


def _settings(content: str) -> word_numbers.NoteSection:
    parts = {"prefs.xml": f'<w:settings xmlns:w="{_W}">{content}</w:settings>'}
    with zipfile.ZipFile(io.BytesIO(zip_bytes(parts))) as archive:
        return word_numbers.read_settings(Package(archive), "prefs.xml")


class NoteMarks(unittest.TestCase):
    def test_independent_defaults_custom_and_unreferenced(self) -> None:
        references = {
            "footnotes": [
                word_numbers.NoteReference(4, 0), word_numbers.NoteReference(2, 0, custom=True),
                word_numbers.NoteReference(8, 0),
            ],
            "endnotes": [word_numbers.NoteReference(2, 0), word_numbers.NoteReference(4, 0)],
        }
        marks = word_numbers.note_marks(references, [word_numbers.NoteSection()], word_numbers.NoteSection())
        self.assertEqual(marks, {
            ("footnotes", 4): "1", ("footnotes", 2): None, ("footnotes", 8): "2",
            ("endnotes", 2): "i", ("endnotes", 4): "ii",
        })
        self.assertIsNone(marks.get(("endnotes", 8)))

    def test_section_properties_inherit_one_at_a_time(self) -> None:
        settings = _settings("""
            <w:footnotePr><w:numFmt w:val="upperRoman"/><w:numStart w:val="4"/>
              <w:numRestart w:val="eachSect"/></w:footnotePr>
            <w:endnotePr><w:numStart w:val="9"/><w:numFmt w:val="decimalZero"/></w:endnotePr>""")
        sections = [word_numbers.NoteSection() for _ in range(3)]
        sections[1].set_property("footnotes", "numFmt", "bullet")
        sections[2].set_property("footnotes", "numStart", "6")
        sections[1].set_property("endnotes", "numFmt", "lowerRoman")
        references = {story: [word_numbers.NoteReference(i + 1, i) for i in range(3)]
                      for story in ("footnotes", "endnotes")}
        self.assertEqual(word_numbers.note_marks(references, sections, settings), {
            ("footnotes", 1): "IV", ("footnotes", 2): "4", ("footnotes", 3): "VI",
            ("endnotes", 1): "09", ("endnotes", 2): "x", ("endnotes", 3): "11",
        })

    def test_format_miss_consumes_one_value(self) -> None:
        for fmt, language, expected in (
            ("ordinal", None, None), ("lowerLetter", "fr-FR", None),
            ("lowerLetter", "en-CA", "a"), ("chicago", None, "*"),
        ):
            with self.subTest(fmt=fmt, language=language):
                first = word_numbers.NoteSection()
                first.set_property("footnotes", "numFmt", fmt)
                references = {"footnotes": [word_numbers.NoteReference(1, 0), word_numbers.NoteReference(2, 1)]}
                marks = word_numbers.note_marks(
                    references, [first, word_numbers.NoteSection()], word_numbers.NoteSection(), language,
                )
                self.assertEqual(marks, {("footnotes", 1): expected, ("footnotes", 2): "2"})

    def test_page_restart_and_restart_rule_changes(self) -> None:
        sections = [word_numbers.NoteSection() for _ in range(6)]
        rules = ("eachPage", "eachPage", "continuous", "continuous", "eachSect", "eachSect")
        for index, rule in enumerate(rules):
            for kind in ("footnotes", "endnotes"):
                sections[index].set_property(kind, "numRestart", rule)
        references = {story: [word_numbers.NoteReference(i + 1, i) for i in range(len(rules))]
                      for story in ("footnotes", "endnotes")}
        marks = word_numbers.note_marks(references, sections, word_numbers.NoteSection())
        for story in references:
            self.assertEqual([marks[story, i] for i in range(1, 6)], [None] * 5)
        self.assertEqual(marks["footnotes", 6], "1")
        self.assertEqual(marks["endnotes", 6], "i")

    def test_continuous_start_on_later_section_loses_certainty_even_if_empty(self) -> None:
        sections = [word_numbers.NoteSection() for _ in range(3)]
        sections[1].set_property("footnotes", "numStart", "8")
        references = {"footnotes": [word_numbers.NoteReference(1, 0), word_numbers.NoteReference(2, 2)]}
        marks = word_numbers.note_marks(references, sections, word_numbers.NoteSection())
        self.assertEqual(marks, {("footnotes", 1): "1", ("footnotes", 2): None})

    def test_hidden_or_repeated_reference_loses_only_one_count_until_restart(self) -> None:
        settings = _settings('<w:footnotePr><w:numRestart w:val="eachSect"/></w:footnotePr>')
        for event in (word_numbers.NoteReference(2, 0, certain=False), word_numbers.NoteReference(1, 0)):
            with self.subTest(event=event):
                references = {
                    "footnotes": [word_numbers.NoteReference(1, 0), event, word_numbers.NoteReference(3, 0),
                                  word_numbers.NoteReference(4, 1)],
                    "endnotes": [word_numbers.NoteReference(1, 0)],
                }
                marks = word_numbers.note_marks(references, [word_numbers.NoteSection(), word_numbers.NoteSection()], settings)
                self.assertEqual(marks["footnotes", 1], "1")
                self.assertIsNone(marks.get(("footnotes", 2)))
                self.assertIsNone(marks["footnotes", 3])
                self.assertEqual(marks["footnotes", 4], "1")
                self.assertEqual(marks["endnotes", 1], "i")

    def test_unseen_content_after_last_reference_and_settled_restart(self) -> None:
        sections = [word_numbers.NoteSection(), word_numbers.NoteSection()]
        sections[0].uncertain.update(("footnotes", "endnotes"))
        settings = _settings('<w:endnotePr><w:numRestart w:val="eachSect"/></w:endnotePr>')
        references = {story: [word_numbers.NoteReference(1, 0), word_numbers.NoteReference(2, 1)]
                      for story in ("footnotes", "endnotes")}
        self.assertEqual(word_numbers.note_marks(references, sections, settings), {
            ("footnotes", 1): "1", ("footnotes", 2): None, ("endnotes", 1): "i", ("endnotes", 2): "i",
        })

    def test_top_level_alternate_content_blocks_both_kinds_through_restarts(self) -> None:
        settings = _settings("""
            <mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"/>
            <w:footnotePr><w:numRestart w:val="eachSect"/></w:footnotePr>""")
        references = {story: [word_numbers.NoteReference(1, 0), word_numbers.NoteReference(2, 1)]
                      for story in ("footnotes", "endnotes")}
        sections = [word_numbers.NoteSection(), word_numbers.NoteSection()]
        marks = word_numbers.note_marks(references, sections, settings)
        self.assertEqual(len(marks), 4)
        self.assertTrue(all(value is None for value in marks.values()))
