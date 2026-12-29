"""Development tools for drawing and checking discovery page marks and transcriptions."""

from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tools.workbook import Finding


class Refusal(Exception):
    """A content-free workbook refusal and its located findings."""

    def __init__(self, problem: str, fix: str, findings: Sequence["Finding"] = ()) -> None:
        super().__init__(problem)
        self.problem = problem
        self.fix = fix
        self.findings = tuple(findings)
