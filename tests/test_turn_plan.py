"""Hold the query plan artifact to its recorded request and completion."""

import ast
import json
import sys
import unittest
from pathlib import Path

from test_extraction_set import _available_case_files
from test_host_import_boundary import absolute_targets
from test_turn_legs import FIXTURES, turn_fixture

from gideon.extraction.scoring import active_cases
from gideon.turn import plan


class QueryPlan(unittest.TestCase):
    def test_request_matches_the_versioned_fixture(self) -> None:
        fixture = turn_fixture("query-plan.json")
        messages, shown = plan.plan_messages(fixture["history"], fixture["message"])

        self.assertEqual(plan.PLAN_VERSION, fixture["version"])
        self.assertEqual(shown, tuple(fixture["history"]))
        self.assertEqual(plan.request_body(fixture["request"]["model"], messages), fixture["request"])
        schema = fixture["request"]["response_format"]["json_schema"]["schema"]
        self.assertEqual(list(schema["properties"]), schema["required"])

        latest_only, _ = plan.plan_messages((), fixture["message"])
        latest_content = fixture["request"]["messages"][-1]["content"].rsplit("\n\n", 1)[-1]
        self.assertEqual(latest_only[-1]["content"], latest_content)

    def test_system_instruction_contains_no_active_caption_labels(self) -> None:
        files = tuple(tuple(line.record for line in lines) for _, _, lines in _available_case_files(self))
        instruction = " ".join(plan.PLAN_SYSTEM.casefold().split())
        matching_case_ids = {
            case["id"]
            for case in active_cases(files)
            for label in case["expected"]["objects"]
            if label["type"] == "caption" and " ".join(label["text"].casefold().split()) in instruction
        }
        self.assertFalse(matching_case_ids)

    def test_schema_uses_only_supported_keywords_and_the_planner_bounds(self) -> None:
        allowed = {
            "type", "properties", "required", "additionalProperties", "enum", "items",
            "minItems", "maxItems", "minLength", "maxLength",
        }
        pending = [plan.PLAN_SCHEMA]
        while pending:
            schema = pending.pop()
            self.assertLessEqual(schema.keys(), allowed)
            properties = schema.get("properties")
            if isinstance(properties, dict):
                pending.extend(properties.values())
            items = schema.get("items")
            if isinstance(items, dict):
                pending.append(items)

        properties = plan.PLAN_SCHEMA["properties"]
        assert isinstance(properties, dict)
        required = ["intent", "case_names", "sub_queries"]
        self.assertEqual(plan.PLAN_SCHEMA["required"], required)
        self.assertEqual(list(properties), required)
        self.assertEqual(properties["intent"]["enum"], list(plan.PLAN_INTENTS))
        queries = properties["sub_queries"]
        self.assertEqual(queries["minItems"], plan.PLAN_MIN_SUB_QUERIES)
        self.assertEqual(queries["maxItems"], plan.PLAN_MAX_SUB_QUERIES)
        self.assertEqual(queries["items"]["minLength"], plan.PLAN_SUB_QUERY_MIN_CHARS)
        self.assertEqual(queries["items"]["maxLength"], plan.PLAN_SUB_QUERY_MAX_CHARS)
        names = properties["case_names"]
        self.assertEqual(names["maxItems"], plan.PLAN_MAX_CASE_NAMES)
        self.assertEqual(names["items"]["maxLength"], plan.PLAN_CASE_NAME_MAX_CHARS)

    def test_valid_completion_reads_the_recorded_plan(self) -> None:
        fixture = turn_fixture("query-plan.json")
        _, shown = plan.plan_messages(fixture["history"], fixture["message"])
        reply = (FIXTURES / "plan-completion.json").read_bytes()
        envelope = json.loads(reply)
        expected = json.loads(envelope["choices"][0]["message"]["content"])
        self.assertEqual(list(expected), plan.PLAN_SCHEMA["required"])

        outcome = plan.read_plan(reply, shown, fixture["message"])

        assert isinstance(outcome, plan.QueryPlan)
        self.assertEqual(outcome.mode, "on")
        self.assertEqual(outcome.intent, expected["intent"])
        self.assertEqual(outcome.sub_queries, tuple(expected["sub_queries"]))
        self.assertEqual(outcome.case_names, tuple(expected["case_names"]))
        self.assertEqual(outcome.case_names_dropped, 0)
        self.assertEqual(outcome.history_messages, len(shown))
        self.assertEqual(outcome.completion_tokens, envelope["usage"]["completion_tokens"])

    def test_imports_are_standard_library_or_turn_config(self) -> None:
        assert plan.__file__ is not None
        path = Path(plan.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in absolute_targets(node, path):
                    with self.subTest(line=node.lineno, target=target):
                        self.assertTrue(
                            target.partition(".")[0] in sys.stdlib_module_names or target == "gideon.turn.config",
                        )


class CaseNameOccurrences(unittest.TestCase):
    """The verbatim rule finds original message spans for caption objects."""

    def test_occurrences_fold_case_and_spacing_and_keep_code_point_offsets(self) -> None:
        name = "Strasse v. Moonbell"
        spellings = ("Straße\t v.\nMoonbell", "STRASSE V. MOONBELL", "strasse v.  moonbell")
        for count in (2, 3):
            with self.subTest(count=count):
                typed = spellings[:count]
                message = "[FICTIONAL TEST ONLY] ⚖️ " + "; ".join(f"({span})" for span in typed)
                spans = plan.case_name_occurrences(message, name)
                starts = tuple(message.index(span) for span in typed)
                self.assertEqual(spans, tuple((start, start + len(span)) for start, span in zip(starts, typed, strict=True)))
                self.assertTrue(tuple(message[start:end] for start, end in spans) == typed)

    def test_occurrences_resume_after_each_match(self) -> None:
        name = "Moonbell Moonbell"
        prefix = "[FICTIONAL TEST ONLY] "
        message = f"{prefix}{name} Moonbell; {name}"
        first, last = len(prefix), message.rindex(name)
        self.assertEqual(plan.case_name_occurrences(message, name), ((first, first + len(name)), (last, len(message))))

    def test_embedded_and_absent_names_have_no_occurrences(self) -> None:
        message = "[FICTIONAL TEST ONLY] Bellamy met Paperwharf."
        for name in ("Bell", "Moonbell"):
            with self.subTest(name=name):
                self.assertEqual(plan.case_name_occurrences(message, name), ())


class PlanReply(unittest.TestCase):
    def setUp(self) -> None:
        request = turn_fixture("query-plan.json")
        self.shown = tuple(request["history"])
        self.message = request["message"]
        self.completion = turn_fixture("plan-completion.json")
        self.choice, = self.completion["choices"]
        self.content = self.choice["message"]["content"]
        self.document = json.loads(self.content)

    def with_content(self, content: object) -> bytes:
        choice = {**self.choice, "message": {**self.choice["message"], "content": content}}
        return json.dumps({**self.completion, "choices": [choice]}).encode()

    def test_missing_or_malformed_completion_token_counts_keep_the_plan(self) -> None:
        no_usage = {key: value for key, value in self.completion.items() if key != "usage"}
        cases = (
            ("no usage", no_usage, None),
            ("no count", {**no_usage, "usage": {}}, None),
            ("negative", {**no_usage, "usage": {"completion_tokens": -1}}, None),
            ("float", {**no_usage, "usage": {"completion_tokens": 4.0}}, None),
            ("boolean", {**no_usage, "usage": {"completion_tokens": True}}, None),
            ("string", {**no_usage, "usage": {"completion_tokens": "4"}}, None),
            ("zero", {**no_usage, "usage": {"completion_tokens": 0}}, 0),
        )
        for label, completion, expected in cases:
            with self.subTest(label=label):
                outcome = plan.read_plan(json.dumps(completion).encode(), self.shown, self.message)
                assert isinstance(outcome, plan.QueryPlan)
                self.assertEqual(outcome.completion_tokens, expected)
                self.assertEqual(outcome.intent, self.document["intent"])
                self.assertEqual(outcome.sub_queries, tuple(self.document["sub_queries"]))

    def test_unreadable_completion_shapes(self) -> None:
        no_content = dict(self.choice["message"])
        del no_content["content"]
        cases: tuple[tuple[str, object, plan.PlanFallbackReason], ...] = (
            ("length finish", {**self.completion, "choices": [{**self.choice, "finish_reason": "length"}]}, "truncated"),
            ("other finish", {**self.completion, "choices": [{**self.choice, "finish_reason": "tool_calls"}]}, "unparsable"),
            ("no content", {**self.completion, "choices": [{**self.choice, "message": no_content}]}, "unparsable"),
            ("two choices", {**self.completion, "choices": [self.choice, self.choice]}, "unparsable"),
            ("non-object completion", [self.completion], "unparsable"),
        )
        for label, completion, reason in cases:
            with self.subTest(label=label):
                reply = json.dumps(completion).encode()
                self.assertEqual(plan.read_plan(reply, self.shown, self.message), plan.PlanFallback(reason, len(self.shown)))

    def test_unreadable_plan_content(self) -> None:
        intent = json.dumps(self.document["intent"])
        for label, content in (
            ("non-JSON", "Fictitious reply about the moonbell notice rule"),
            ("non-string content", self.document),
            ("non-object JSON", json.dumps([self.document])),
            ("repeated key", self.content.removesuffix("}") + f', "intent": {intent}}}'),
            ("NaN", json.dumps({**self.document, "case_names": [float("nan")]})),
            ("Infinity", json.dumps({**self.document, "case_names": [float("inf")]})),
            ("negative Infinity", json.dumps({**self.document, "case_names": [float("-inf")]})),
        ):
            with self.subTest(label=label):
                self.assertEqual(
                    plan.read_plan(self.with_content(content), self.shown, self.message),
                    plan.PlanFallback("unparsable", len(self.shown)),
                )

    def test_invalid_plans_report_the_first_failed_rule(self) -> None:
        query = self.document["sub_queries"][0]
        name = self.document["case_names"][0]
        overlong_query = query.ljust(plan.PLAN_SUB_QUERY_MAX_CHARS + 1)
        overlong_name = name.ljust(plan.PLAN_CASE_NAME_MAX_CHARS + 1)
        cases: tuple[tuple[str, dict[str, object], plan.PlanInvalidDetail], ...] = (
            ("missing intent", {key: value for key, value in self.document.items() if key != "intent"}, "keys"),
            ("missing case names", {key: value for key, value in self.document.items() if key != "case_names"}, "keys"),
            ("tools", {**self.document, "tools": []}, "keys"),
            ("scope before type", {**self.document, "scope": "Fictitious Moonbell Court", "intent": True}, "keys"),
            ("route field", {**self.document, "route": self.document["intent"]}, "keys"),
            ("bool intent", {**self.document, "intent": False}, "type"),
            ("non-list queries", {**self.document, "sub_queries": query}, "type"),
            ("bool query before intent", {**self.document, "sub_queries": [True], "intent": "moonbell"}, "type"),
            ("non-list names", {**self.document, "case_names": name}, "type"),
            ("bool name", {**self.document, "case_names": [False]}, "type"),
            ("unknown intent", {**self.document, "intent": "moonbell"}, "intent"),
            ("reserved matter route", {**self.document, "intent": "matter_facts"}, "intent"),
            ("reserved drafting route", {**self.document, "intent": "drafting"}, "intent"),
            ("no queries", {**self.document, "sub_queries": []}, "sub_query_count"),
            ("too many queries", {**self.document, "sub_queries": [query] * (plan.PLAN_MAX_SUB_QUERIES + 1)},
             "sub_query_count"),
            ("empty before length", {**self.document, "sub_queries": [overlong_query, " \t\n"]}, "sub_query_empty"),
            ("raw query length", {**self.document, "sub_queries": [overlong_query]}, "sub_query_length"),
            ("too many names", {**self.document, "case_names": [name] * (plan.PLAN_MAX_CASE_NAMES + 1)}, "case_name_count"),
            ("raw name length", {**self.document, "case_names": [overlong_name]}, "case_name_length"),
        )
        for label, document, detail in cases:
            with self.subTest(label=label):
                reply = self.with_content(json.dumps(document))
                self.assertEqual(
                    plan.read_plan(reply, self.shown, self.message), plan.PlanFallback("invalid", len(self.shown), detail),
                )

    def test_sub_queries_are_stripped_and_duplicates_keep_the_first(self) -> None:
        first, other = self.document["sub_queries"]
        duplicate = " \t ".join(first.swapcase().split())
        content = json.dumps({
            **self.document, "case_names": [], "sub_queries": [f" \n{first}\t ", duplicate, other],
        })

        outcome = plan.read_plan(self.with_content(content), self.shown, self.message)

        assert isinstance(outcome, plan.QueryPlan)
        self.assertEqual(outcome.sub_queries, (first, other))
        self.assertEqual(outcome.case_names, ())

    def test_empty_case_name_list_is_valid_and_keeps_no_names(self) -> None:
        content = json.dumps({**self.document, "case_names": []})

        outcome = plan.read_plan(self.with_content(content), self.shown, self.message)

        assert isinstance(outcome, plan.QueryPlan)
        self.assertEqual(outcome.case_names, ())
        self.assertEqual(outcome.case_names_dropped, 0)

    def test_case_names_keep_the_most_recent_user_span_and_count_guard_failures(self) -> None:
        earlier = "STRASSE v. Laterne"
        recent = "Straße\t v.\nLaterne"
        current = "straße V. LATERNE"
        shown = (f"Fictitious question about {earlier}.", f"Fictitious follow-up about {recent}.")
        name = " \tstrasse V.  laterne "
        content = json.dumps({
            **self.document, "case_names": [name, earlier, "Bell", "Quillfin v. Nobody", " \n "],
        })
        reply = self.with_content(content)

        for message, expected in (
            (f"Could Bellamy distinguish ({current}) in this fictitious example?", current),
            ("Could Bellamy distinguish it in this fictitious example?", recent),
        ):
            with self.subTest(message=message):
                outcome = plan.read_plan(reply, shown, message)
                assert isinstance(outcome, plan.QueryPlan)
                self.assertEqual(outcome.case_names, (expected,))
                self.assertEqual(outcome.case_names_dropped, 3)

    def test_case_name_with_closing_punctuation_keeps_a_standalone_match(self) -> None:
        name = "Acme, Inc."
        reply = self.with_content(json.dumps({**self.document, "case_names": [name]}))
        for message in (
            f"Does {name} apply in the fictitious harbor case?",
            f"The fictitious case names {name}",
            f"The fictitious caption ({name}) is in the question.",
        ):
            with self.subTest(message=message):
                outcome = plan.read_plan(reply, (), message)
                assert isinstance(outcome, plan.QueryPlan)
                self.assertEqual(outcome.case_names, (name,))
                self.assertEqual(outcome.case_names_dropped, 0)

    def test_outcome_reprs_hide_reply_and_user_text(self) -> None:
        sentinel = "Fictitious Cobalt Kestrel"
        content = {**self.document, "sub_queries": [sentinel], "case_names": [sentinel]}
        message = f"What about {sentinel}?"

        outcome = plan.read_plan(self.with_content(json.dumps(content)), (), message)
        fallback = plan.read_plan(self.with_content(json.dumps({**content, "tools": [sentinel]})), (), message)

        assert isinstance(outcome, plan.QueryPlan) and isinstance(fallback, plan.PlanFallback)
        self.assertEqual(outcome.sub_queries, (sentinel,))
        self.assertEqual(outcome.case_names, (sentinel,))
        self.assertNotIn(sentinel, repr(outcome))
        self.assertNotIn(sentinel, repr(fallback))
