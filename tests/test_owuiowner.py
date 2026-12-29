"""The frontend's one owner write and the privileges of its caller and definer."""

import json
import re
import unittest

from gideon.host import keptturns, owuifeedbackshapes, owuiowner, report


class FunctionText(unittest.TestCase):
    def test_definer_and_search_path_match_the_read_back(self) -> None:
        sql = owuiowner.DEFINITION
        properties = owuiowner.FUNCTION_PROPERTIES
        self.assertIn(f"CREATE OR REPLACE FUNCTION {owuiowner.FUNCTION}(", sql)
        self.assertIn("LANGUAGE plpgsql\nSECURITY DEFINER\nSET search_path = pg_catalog, pg_temp\nAS ", sql)
        self.assertEqual(properties.language, "plpgsql")
        self.assertTrue(properties.security_definer)
        self.assertEqual(properties.settings, ("search_path=pg_catalog, pg_temp",))
        self.assertEqual(properties.owner, owuiowner.DEFINER)
        self.assertIn(f"ALTER FUNCTION {owuiowner.SIGNATURE} OWNER TO {properties.owner};", sql)
        self.assertIn(f"REVOKE ALL ON FUNCTION {owuiowner.SIGNATURE} FROM PUBLIC;", sql)
        self.assertIn(f"GRANT EXECUTE ON FUNCTION {owuiowner.SIGNATURE} TO {owuiowner.CALLER};", sql)
        self.assertEqual(properties.execute, {owuiowner.DEFINER, owuiowner.CALLER})
        self.assertFalse(properties.grantable)

    def test_each_argument_is_checked_before_reading(self) -> None:
        sql = owuiowner.DEFINITION
        self.assertIn("FOREACH argument IN ARRAY ARRAY[p_kb_id, p_previous_owner, p_new_owner]", sql)
        pattern = owuifeedbackshapes.ID_SHAPE.pattern
        self.assertIn(f"""argument IS NULL OR argument COLLATE pg_catalog."C" !~ '^{pattern}$'""", sql)
        self.assertLess(sql.index("RAISE EXCEPTION"), sql.index("FROM public.knowledge"))

    def test_only_the_expected_owners_row_changes(self) -> None:
        body = " ".join(owuiowner.DEFINITION.split("$function$")[1].split())
        self.assertIn('FROM public."user" AS u WHERE u.id = p_new_owner', body)
        self.assertIn("new_role IS NULL OR new_role NOT IN ('user', 'admin')", body)
        self.assertIn("IF current_owner = p_new_owner THEN RETURN 'same_owner';", body)
        self.assertEqual(re.findall(r"\b(?:UPDATE|INSERT|DELETE|MERGE)\b.*?;", body.replace("FOR NO KEY UPDATE", "")), [
            "UPDATE public.knowledge AS k SET user_id = p_new_owner "
            "WHERE k.id = p_kb_id AND k.user_id = p_previous_owner;",
        ])
        self.assertLess(body.index("RETURN 'new_owner_inactive'"), body.index("UPDATE public.knowledge"))
        self.assertLess(body.index("UPDATE public.knowledge"), body.index("RETURN 'changed'"))

    def test_each_outcome_is_returned(self) -> None:
        sql = owuiowner.DEFINITION
        self.assertEqual(set(re.findall(r"RETURN '([^']+)';", sql)), owuiowner.OUTCOMES)
        self.assertEqual(sql.count("RAISE"), 1)
        self.assertIn("RAISE EXCEPTION 'invalid id';", sql)


class Reply(unittest.TestCase):
    def test_one_bound_call(self) -> None:
        ids = ["kb-example", "former_example", "next_example"]
        statement, binding, send = keptturns.bind_script(owuiowner.CALL, ids).splitlines()
        self.assertEqual(statement, f"SELECT {owuiowner.FUNCTION}($1::jsonb->>0, $1::jsonb->>1, $1::jsonb->>2)")
        self.assertEqual(json.loads(binding.removeprefix("\\bind '").removesuffix("'")), ids)
        self.assertEqual(send, "\\g")

    def test_one_exact_word(self) -> None:
        self.assertEqual(owuiowner.OUTCOMES, {
            "changed", "same_owner", "new_owner_missing", "new_owner_inactive", "owner_moved", "not_found",
        })
        for word in owuiowner.OUTCOMES:
            with self.subTest(word=word):
                self.assertEqual(owuiowner.parse_reply(word), word)
                self.assertEqual(owuiowner.parse_reply(word + "\n"), word)

    def test_malformed_replies_refuse_without_echo(self) -> None:
        for reply in (
            "", "\n", "example@example.invalid", "CHANGED", " changed", "changed ", "changed\r\n",
            "changed\n\n", "\nchanged", "changed\nchanged\n", "changed\nnot_found", "changed\t",
            "changed|same_owner", "changed\x00", "changed\u2028", "changed\n(1 row)\n",
        ):
            with self.subTest(reply=reply):
                result = owuiowner.parse_reply(reply)
                self.assertIsInstance(result, report.Problem)
                if isinstance(result, report.Problem):
                    self.assertTrue(result.fix)
                    self.assertNotIn("example@example.invalid", repr(result))


class ReadBack(unittest.TestCase):
    def test_catalog_and_column_grants(self) -> None:
        self.assertEqual(set(owuiowner.BASE_TABLE_COLUMNS), {
            ("public.knowledge", "id", "text"), ("public.knowledge", "user_id", "text"),
            ("public.user", "id", "character varying"), ("public.user", "role", "character varying"),
        })
        self.assertEqual(owuiowner.NO_USER_TRIGGERS, {"public.knowledge"})
        self.assertEqual(owuiowner.GRANT_SQL.splitlines(), [
            f"GRANT SELECT (id, user_id) ON TABLE public.knowledge TO {owuiowner.DEFINER};",
            f"GRANT UPDATE (user_id) ON TABLE public.knowledge TO {owuiowner.DEFINER};",
            f'GRANT SELECT (id, role) ON TABLE public."user" TO {owuiowner.DEFINER};',
        ])
        self.assertEqual(owuiowner.DEFINER_REACH.columns, owuiowner.COLUMN_GRANTS)

    def test_reach_before_login(self) -> None:
        caller = owuiowner.CALLER_REACH
        definer = owuiowner.DEFINER_REACH
        self.assertEqual(caller.connect, {"openwebui"})
        self.assertEqual(caller.schema_usage, {"public", owuiowner.SCHEMA})
        self.assertEqual(caller.functions, {owuiowner.SIGNATURE})
        self.assertFalse(caller.columns)
        self.assertFalse(definer.connect)
        self.assertEqual(definer.schema_usage, {"public"})
        self.assertFalse(definer.functions)
        self.assertIsNone(caller.login)
        self.assertIs(definer.login, False)
        for role in (caller, definer):
            with self.subTest(role=role):
                self.assertFalse(role.attributes)
                self.assertFalse(role.memberships)
                self.assertFalse(role.tables)
                self.assertFalse(role.sequences)
                self.assertFalse(role.create)
                self.assertFalse(role.temporary)
                self.assertFalse(role.default_privileges)
