"""Spreadsheet number displays from invented decimals and hand-written readings.

Section references are to spreadsheet-number-formats.md.
"""

import unittest
from decimal import Decimal

from gideon.parse import sheet_values
from gideon.parse.sheet_formats import FormatKind, compile_format, render


class NumberFormats(unittest.TestCase):
    """The cell's own format determines its shown text."""

    def check_three(self, code: str | int, value: str, positive: str, negative: str, zero: str) -> None:
        compiled = compile_format(code) if isinstance(code, int) else compile_format(201, code)
        amount = Decimal(value)
        for number, expected in ((amount, positive), (amount.copy_negate(), negative), (Decimal(0), zero)):
            with self.subTest(code=code, number=number):
                self.assertEqual(render(compiled, number), expected)

    def test_digits_grouping_and_scaling(self) -> None:
        # section 1.2: grouping continues to the left of the placeholders.
        self.check_three("#,##0", "12200000", "12,200,000", "-12,200,000", "0")
        # section 1.2: fixed zeros survive, optional zeros drop.
        self.check_three("#,##0.00", "1234.5", "1,234.50", "-1,234.50", "0.00")
        self.check_three("0.00##", "12.375", "12.375", "-12.375", "0.00")
        # section 1.2: a space for each absent ? is visible between literals.
        self.check_three('"["??0.0??"]"', "12.34", "[ 12.34 ]", "-[ 12.34 ]", "[  0.0  ]")
        # section 1.2: a # before the point suppresses an insignificant integer zero.
        self.check_three("#.00", "0.47", ".47", "-.47", ".00")
        # section 1.2: literals divide the digits from the right.
        self.check_three("000-00-0000", "12345678", "012-34-5678", "-012-34-5678", "000-00-0000")
        # section 1.2: grouping and scaling commas in the same format, then two scales after the point.
        self.check_three("#,##0.0,", "12200000", "12,200.0", "-12,200.0", "0.0")
        self.check_three("0.0,,", "12200000", "12.2", "-12.2", "0.0")
        # section 4: scale once and show the sign in place.
        self.check_three("0.0%", "0.125", "12.5%", "-12.5%", "0.0%")
        self.check_three("%0", "0.24", "%24", "-%24", "%0")

    def test_currency_and_accounting(self) -> None:
        # sections 6, 2, 8: the one-section leading minus, as a desktop Excel showed it.
        self.check_three('"$"#,##0.00', "1234.5", "$1,234.50", "-$1,234.50", "$0.00")
        # sections 6, 1.4: show the bracket's currency before its first hyphen, including short locale ids.
        self.check_three("[$$-409]#,##0.00", "1234.5", "$1,234.50", "-$1,234.50", "$0.00")
        self.check_three("[$€-2] #,##0.00", "1234.5", "€ 1,234.50", "-€ 1,234.50", "€ 0.00")
        self.check_three("[$USD] #,##0.00", "1234.5", "USD 1,234.50", "-USD 1,234.50", "USD 0.00")
        self.check_three("[$USD-en-US]0", "7", "USD7", "-USD7", "USD0")
        self.check_three("[$-409]0", "7", "7", "-7", "0")
        # sections 6, 1.3, 8: colour, padding and fill add no characters, Excel's padding space ruled out. Escaped parentheses enclose the amount.
        self.check_three(r'"$"#,##0.00_);[Red]\("$"#,##0.00\)', "1234.5", "$1,234.50", "($1,234.50)", "$0.00")
        # sections 5.2, 6: the two symbol-free presets and the file-carried accounting code for 44.
        self.check_three(41, "1234.6", "1,235", "(1,235)", "-")
        self.check_three(43, "1234.5", "1,234.50", "(1,234.50)", "-")
        code = r'_("$"* #,##0.00_);_("$"* \(#,##0.00\);_("$"* "-"??_);_(@_)'
        compiled = compile_format(44, code)
        for value, expected in (("1234.5", "$1,234.50"), ("-1234.5", "$(1,234.50)"), ("0", "$-")):
            with self.subTest(value=value):
                self.assertEqual(render(compiled, Decimal(value)), expected)

    def test_sections_by_position_and_text_placeholder(self) -> None:
        # sections 1.1, 2: one, two or three numeric sections before a final text section.
        self.check_three("0;@", "3", "3", "-3", "0")
        self.check_three("0;(0);@", "3", "3", "(3)", "0")
        self.check_three('0.00;(0.00);"-";"text"', "3", "3.00", "(3.00)", "-")
        self.check_three('0.00;(0.00);"-";', "3", "3.00", "(3.00)", "-")
        # sections 1.1, 1.3: quoted and escaped semicolons stay literal.
        self.check_three(r'0";";(0)\;;"zero"', "3", "3;", "(3);", "zero")
        # sections 1.3, 1.4: bare currency, escaped letters, ignored fill and padding and mixed-case colour.
        self.check_three(r'[bLuE]£0\m_);[cOlOr56](£0\m);*x0', "7", "£7m", "(£7m)", "0")

    def test_rounding_and_sign_inferences(self) -> None:
        for value, code, expected in (
            # sections 3, 8, checked in a desktop Excel: a positive hundredth tie rounds away from zero.
            ("0.125", "0.00", "0.13"),
            # sections 3, 8, checked in a desktop Excel: a positive integer tie.
            ("2.5", "0", "3"),
            # sections 3, 8, checked in a desktop Excel: a negative integer tie.
            ("-2.5", "0", "-3"),
            # sections 3, 8, checked in a desktop Excel: the stored decimal wins over the binary approximation.
            ("1.005", "0.00", "1.01"),
            # sections 3, 8, checked in a desktop Excel: a second tie below its decimal midpoint in binary.
            ("0.285", "0.00", "0.29"),
            # sections 3-4, 8, checked in a desktop Excel: scale before rounding.
            ("0.285", "0.0%", "28.5%"),
            ("0.285", "0%", "29%"),
            # sections 2, 8, checked in a desktop Excel: one section puts the minus before the leading literal.
            ("-5", "$0.00", "-$5.00"),
            # sections 2, 8, checked in a desktop Excel (rows Z1 and Z3): one section shows no minus when every shown digit is zero.
            ("-0.001", "0.00", "0.00"),
            ("-0.001", '"$"#,##0.00', "$0.00"),
            # sections 2, 8: the same reading for codes the check did not cover, a percent, a scale, a # before the point, a trailing literal, a whole number.
            ("-0.001", "0%", "0%"),
            ("-4", "0.00,", "0.00"),
            ("-0.001", "#.00", ".00"),
            ("-0.001", '0.00" kg"', "0.00 kg"),
            ("-0.4", "0", "0"),
            # sections 2-3: a tie rounds away from zero, so its digits are not all zero and the minus stays.
            ("-0.005", "0.00", "-0.01"),
            # section 2: a negative section's own minus is the code's and stays.
            ("-0.001", "0.00;-0.00", "-0.00"),
            # section 2, no Excel row: a code with no digit placeholder keeps the leading minus for every negative.
            ("-0.4", '"due"', "-due"),
            ("-1", '"due"', "-due"),
            # section 2: the sign selects the section before rounding, an exact zero selects the third.
            ("-0.001", '0.00;(0.00);"-"', "(0.00)"),
            ("-0", '0.00;(0.00);"-"', "-"),
        ):
            with self.subTest(value=value, code=code):
                self.assertEqual(render(compile_format(201, code), Decimal(value)), expected)

    def test_fixed_ids_and_workbook_precedence(self) -> None:
        # section 5.1: standard codes, then Office's negative sections. Accounting ids are covered in section 6 above.
        for identifier, expected in (
            (1, "-1234"), (2, "-1234.25"), (3, "-1,234"), (4, "-1,234.25"),
            (9, "-123425%"), (10, "-123425.00%"),
            (37, "(1,234)"), (38, "(1,234)"), (39, "(1,234.25)"), (40, "(1,234.25)"),
        ):
            with self.subTest(identifier=identifier):
                self.assertEqual(render(compile_format(identifier), Decimal("-1234.25")), expected)
        # sections 5.2-5.3: no implied symbol without a file code. A file can also override a fixed id.
        for identifier in (5, 6, 7, 8, 42, 44):
            with self.subTest(identifier=identifier):
                self.assertIs(compile_format(identifier), FormatKind.NOT_RENDERED)
                self.assertEqual(render(compile_format(identifier, "€0.00"), Decimal(3)), "€3.00")
        self.assertEqual(render(compile_format(4, "000"), Decimal(7)), "007")
        # sections 1.5, 5.3: a custom General is still General, even over a fixed id.
        self.assertIs(compile_format(0), FormatKind.GENERAL)
        self.assertIs(compile_format(201, "gEnErAl"), FormatKind.GENERAL)
        self.assertIs(compile_format(4, "General"), FormatKind.GENERAL)


class NotRendered(unittest.TestCase):
    """Unknown codes and unsafe displays leave the stored number as the cell's text."""

    def test_unsupported_syntax_rejects_the_entire_code(self) -> None:
        for code in (
            # section 1.1: section count, missing numeric section and Office's code length bound.
            "0;0;0;@;", "@", "0" * 256,
            # sections 1.2, 4: at most one point and one scaling percent per section.
            "0.0.0", "0%%", "0%;0%%", "0;0;0;0.0.0",
            # section 1.3: an unfinished literal, escape, pad or fill.
            '0"unfinished', "0\\", "0_", "0*",
            # section 1.4: conditions, elapsed time, unknown or incomplete brackets, even in unused sections.
            "[>=12]0", "0;[<0]0", "[h]:mm", "[mm]", "[ss]", "[DBNum1]0", "[Color57]0", "[Red", "0;0;0;[foo]@",
            # section 1.5: exponents, fractions with variable or fixed denominators, bare letters and digits, mixed General.
            "0.00E+00", "0.0e-0", "# ?/?", "# ??/16", "0/0", "0x", "01", "General0", "0 General", "[Red]General",
        ):
            with self.subTest(code=code):
                self.assertIs(compile_format(201, code), FormatKind.NOT_RENDERED)
        # sections 1.5, 5.1, 8: scientific, fraction, elapsed, text and unassigned ids.
        for identifier in (11, 12, 13, 23, 26, 46, 48, 49, 202):
            with self.subTest(identifier=identifier):
                self.assertIs(compile_format(identifier), FormatKind.NOT_RENDERED)

    def test_dates_and_numbers_do_not_share_a_code(self) -> None:
        # sections 1.5, 8: the date classifier leaves era letters to the numeric grammar to refuse.
        for code in ("yyyy-mm-dd", "hh:mm:ss", "AM/PM", "d", "m", "h", "s", "y", "e", "g", "r", "b",
                     "0.00;d", "0.00;g", "0.00;(0.00);b"):
            with self.subTest(code=code):
                self.assertIs(compile_format(201, code), FormatKind.NOT_RENDERED)
        # sections 1.5, 5.1, 8: include standard and locale dates alongside fixed numeric ids.
        for identifier in (1, 4, 9, 14, 18, 22, 27, 37, 41, 43, 45, 46, 47, 50, 71):
            with self.subTest(identifier=identifier):
                shown = render(compile_format(identifier), Decimal(61))
                self.assertFalse(sheet_values.is_date_format(identifier, None) and shown is not None)
        # sections 1.3-1.5, 8: compare the two public rules, including protected date letters.
        for code in ("yyyy-mm-dd", "hh:mm", "0e", "0g", "0r", "0b", '0"m"', r"0\m", "[$USD]0", "[Red]0", "0.00"):
            with self.subTest(code=code):
                shown = render(compile_format(201, code), Decimal(61))
                self.assertFalse(sheet_values.is_date_format(201, code) and shown is not None)

    def test_unsupported_displays_depend_on_the_selected_value(self) -> None:
        for code, value in (
            # section 2 and section 8: colour alone, a label or a hyphen between digits cannot sign the amount.
            ("0;[Red]0", "-3"), ('#,##0" (USD)";[Red]#,##0" (USD)"', "-3"),
            ('0;0" pre-tax"', "-3"), ('0;"(loss)"0', "-3"), ("0;000-00", "-3"),
            # section 1.2: a trailing point is disputed, including after optional zeros drop.
            ("0.", "8"), ("#.##", "8"), ("0.??", "8"),
            # sections 1.2, 2: an empty section or a display consisting only of absent digits or spaces.
            ("0;;", "-3"), ("0;-0;", "0"), ("#,###", "0"), ("???", "0"), ('0;-0;"   "', "0"),
        ):
            with self.subTest(code=code, value=value):
                compiled = compile_format(201, code)
                self.assertNotIsInstance(compiled, FormatKind)
                self.assertIsNone(render(compiled, Decimal(value)))
        # sections 2, 8: the same section set still works for positives and zero.
        self.assertEqual(render(compile_format(201, "0;[Red]0"), Decimal(3)), "3")
        self.assertEqual(render(compile_format(201, "0;[Red]0"), Decimal(0)), "0")
        # sections 1.3, 2: a quoted sign with only a currency symbol is a sign on the amount.
        self.assertEqual(render(compile_format(201, '0.00;"-$"0.00'), Decimal(-3)), "-$3.00")
        # sections 1.3, 2: quoted parentheses enclose the digits and an escaped trailing minus signs the amount.
        self.assertEqual(render(compile_format(201, '0;"("0")"'), Decimal(-3)), "(3)")
        self.assertEqual(render(compile_format(201, r"0;0\-"), Decimal(-3)), "3-")
