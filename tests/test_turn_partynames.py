"""The vocabulary that decides a source name's party."""

import ast
import sys
import unicodedata
import unittest
from pathlib import Path

from test_host_import_boundary import absolute_targets

from gideon.turn import citation, partynames

STRIPPED_WORD_LISTS = (
    "CONNECTIVES", "ENTITY_WORDS", "DESIGNATORS", "ROLE_WORDS", "PARTY_DESIGNATIONS", "DESIGNATION_PREFIXES",
    "TITLES", "RANKS_AND_OFFICES",
    "DOTTED_TITLES", "FAMILY_FIRST",
    "FAMILY_BEFORE", "FAMILY_AFTER_MIDDLE", "DESCRIPTIVE_FIRST", "SURNAME_TAILS",
    "GIVEN_NAMES", "ORGANIZATION_FIRST",
)


class PartyNameVocabulary(unittest.TestCase):
    def test_stripped_word_lists_hold_casefolded_words_without_edge_punctuation(self) -> None:
        for name in STRIPPED_WORD_LISTS:
            with self.subTest(vocabulary=name):
                words = getattr(partynames, name)
                self.assertTrue(words)
                for word in words:
                    self.assertTrue(word)
                    self.assertEqual(word, word.casefold())
                    self.assertFalse(any(char.isspace() for char in word), word)
                    for edge in (word[0], word[-1]):
                        self.assertFalse(unicodedata.category(edge).startswith("P"), word)

    def test_particles_put_two_words_first_and_allow_a_trailing_period(self) -> None:
        self.assertTrue(partynames.PARTICLES)
        lengths = [len(particle) for particle in partynames.PARTICLES]
        self.assertEqual(lengths, sorted(lengths, reverse=True))
        for particle in partynames.PARTICLES:
            with self.subTest(particle=particle):
                self.assertIn(len(particle), (1, 2))
                for word in particle:
                    self.assertEqual(word, word.casefold())
                    self.assertTrue(word.removesuffix(".").isalpha(), word)

    def test_party_designations_pair_each_singular_with_its_plural(self) -> None:
        designations = partynames.PARTY_DESIGNATIONS
        singular = {word for word in designations if not word.endswith("s")}
        self.assertEqual(designations - singular, {f"{word}s" for word in singular})

    def test_proceedings_are_casefolded_prefixes_with_a_trailing_space(self) -> None:
        self.assertEqual(partynames.PROCEEDINGS, ("in re ", "ex parte ", "estate of "))

    def test_aliases_are_nonempty_casefolded_text(self) -> None:
        self.assertTrue(partynames.ALIASES)
        for alias in partynames.ALIASES:
            with self.subTest(alias=alias):
                self.assertTrue(alias)
                self.assertEqual(alias, alias.casefold())

    def test_marks_are_individual_casefolded_characters(self) -> None:
        self.assertTrue(partynames.MARKS)
        for mark in partynames.MARKS:
            with self.subTest(mark=mark):
                self.assertEqual(len(mark), 1)
                self.assertEqual(mark, mark.casefold())

    def test_given_names_are_disjoint_from_the_other_word_lists(self) -> None:
        for name in STRIPPED_WORD_LISTS:
            if name == "GIVEN_NAMES":
                continue
            with self.subTest(vocabulary=name):
                self.assertEqual(partynames.GIVEN_NAMES & getattr(partynames, name), set())
        particle_words = {word for particle in partynames.PARTICLES for word in particle}
        self.assertEqual(partynames.GIVEN_NAMES & particle_words, set())

    def test_eli_is_a_given_name_and_eli_lilly_is_a_company_phrase(self) -> None:
        self.assertIn("eli", partynames.GIVEN_NAMES)
        self.assertIn("eli lilly", partynames.COMPANY_PHRASES)

    def test_company_phrases_hold_two_or_more_folded_words_separated_by_single_spaces(self) -> None:
        self.assertTrue(partynames.COMPANY_PHRASES)
        for phrase in partynames.COMPANY_PHRASES:
            with self.subTest(phrase=phrase):
                words = phrase.split()
                self.assertGreaterEqual(len(words), 2)
                self.assertEqual(phrase, " ".join(words))
                for word in words:
                    self.assertEqual(word, citation._fold(word))

    def test_words_lifted_from_the_bar_are_on_neither_list(self) -> None:
        for word in ("van", "mitchell"):
            with self.subTest(word=word):
                self.assertNotIn(word, partynames.ORGANIZATION_FIRST)
                self.assertNotIn(word, partynames.GIVEN_NAMES)

    def test_titles_have_the_closed_vocabulary_for_the_title_fallback(self) -> None:
        self.assertEqual(partynames.TITLES, {"dr", "mr", "mrs", "ms", "miss", "rev", "sir", "imam", "rabbi", "pastor"})

    def test_vocabulary_imports_only_the_standard_library(self) -> None:
        assert partynames.__file__ is not None
        path = Path(partynames.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in absolute_targets(node, path):
                    with self.subTest(line=node.lineno, target=target):
                        self.assertIn(target.partition(".")[0], sys.stdlib_module_names)
