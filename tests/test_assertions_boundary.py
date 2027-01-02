"""Only the upload writer and the table and tenant-checked reader migrations may name the table."""

import tempfile
import unittest
from pathlib import Path

ALLOWED = frozenset({
    "gideon/worker/assertions.py",
    "migrations/0089_document_citations.sql",
    "migrations/0109_matter_asserted_citations.sql",
})


def references(root: Path) -> set[str]:
    return {
        path.relative_to(root).as_posix()
        for directory in ("gideon", "migrations", "tools", "compose")
        for path in (root / directory).rglob("*")
        if path.suffix in {".py", ".sql"} and path.is_file()
        and "document_citations" in path.read_text(encoding="utf-8").lower()
    }


class AssertionsBoundary(unittest.TestCase):
    def test_only_the_writer_and_the_migration_name_the_table(self) -> None:
        self.assertEqual(references(Path(__file__).resolve().parents[1]), ALLOWED)

    def test_a_planted_reader_in_each_source_tree_is_a_finding(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            readers = {
                "gideon/turn/fictional.py", "migrations/fictional.sql",
                "tools/fictional.sql", "compose/fictional/reader.py",
            }
            for name in ALLOWED | readers:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("SELECT * FROM document_citations;", encoding="utf-8")
            self.assertEqual(references(root) - ALLOWED, readers)
