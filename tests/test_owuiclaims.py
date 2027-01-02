"""The frontend claim function's read boundary and upload link rule."""

import unittest

from gideon.host import owuiclaims, owuiowner, owuitables, stores


class TestClaims(unittest.TestCase):
    def test_definer_reads_only_the_catalog_columns(self) -> None:
        reach = owuiclaims.DEFINER_REACH
        self.assertEqual(reach, owuiowner.RoleReach(
            connect=frozenset(), schema_usage=frozenset({"public"}), functions=frozenset(),
            columns=owuiclaims.COLUMN_GRANTS, login=False,
        ))
        expected = {
            "public.file": {"id", "user_id", "hash", "meta"},
            "public.knowledge": {"id", "user_id"},
            "public.knowledge_file": {"knowledge_id", "file_id"},
            "public.user": {"id", "role"},
            "public.access_grant": {"resource_type", "resource_id", "permission", "principal_type", "principal_id"},
            "public.group_member": {"group_id", "user_id"},
        }
        types = {
            (table, column.name): column.data_type
            for table, columns in owuitables.TABLE_COLUMNS.items() for column in columns
        }
        types.update({(table, name): kind for table, name, kind in owuiowner.BASE_TABLE_COLUMNS})
        types["public.file", "meta"] = "json"
        self.assertEqual(set(owuiclaims.BASE_TABLE_COLUMNS), {
            (table, name, types.get((table, name), "text"))
            for table, names in expected.items() for name in names
        })
        self.assertEqual(len(reach.columns), len(expected))
        for grant in reach.columns:
            self.assertEqual(grant.privilege, "SELECT")
            self.assertEqual(set(grant.columns), expected[grant.table.replace('"', '')])
            self.assertIn(
                f"GRANT SELECT ({', '.join(grant.columns)}) ON TABLE {grant.table} TO {owuiclaims.DEFINER};",
                owuiclaims.GRANT_SQL,
            )
        self.assertEqual(len(owuiclaims.GRANT_SQL.splitlines()), len(expected))

    def test_read_back_and_function_rights(self) -> None:
        properties = owuiclaims.FUNCTION_PROPERTIES
        self.assertEqual(properties.owner, owuiclaims.DEFINER)
        self.assertEqual(properties.language, "sql")
        self.assertTrue(properties.security_definer)
        self.assertEqual(properties.settings, ("search_path=pg_catalog, pg_temp",))
        self.assertEqual(properties.execute, {properties.owner, stores.OWUI_READER_ROLE})
        self.assertFalse(properties.grantable)
        signature = owuitables.CLAIMS_SIGNATURE
        sql = owuiclaims.DEFINITION
        self.assertIn(f"CREATE OR REPLACE FUNCTION {signature}\nRETURNS TABLE (file_id text, knowledge_id text)", sql)
        self.assertEqual(owuiclaims.VOLATILITY, "STABLE")
        self.assertIn(
            f"LANGUAGE {properties.language}\nSTABLE\nSECURITY DEFINER\nSET search_path = pg_catalog, pg_temp", sql,
        )
        self.assertIn(f"ALTER FUNCTION {signature} OWNER TO {properties.owner};", sql)
        self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", sql)
        self.assertIn(f"GRANT USAGE ON SCHEMA {owuitables.CLAIMS_SCHEMA} TO {stores.OWUI_READER_ROLE};", sql)
        self.assertIn(f"GRANT EXECUTE ON FUNCTION {signature} TO {stores.OWUI_READER_ROLE};", sql)
        self.assertNotIn("WITH GRANT OPTION", sql)

    def test_only_unlinked_unhashed_pairs_for_active_uploaders(self) -> None:
        body = " ".join(owuiclaims.DEFINITION.split("$function$")[1].split())
        self.assertTrue(body.startswith("SELECT f.id::text, k.id::text FROM public.file AS f "))
        self.assertNotRegex(body, r"(?i);|\b(insert|update|delete|merge|call|into)\b|f\.data")
        self.assertEqual(body.count("f.meta"), 1)
        self.assertEqual(body.count("f.hash"), 1)
        self.assertIn("JOIN public.knowledge AS k ON k.id = f.meta -> 'data' ->> 'knowledge_id'", body)
        self.assertIn('JOIN public."user" AS u ON u.id = f.user_id', body)
        self.assertIn(
            "WHERE f.hash IS NULL AND NOT EXISTS ( SELECT 1 FROM public.knowledge_file AS link "
            "WHERE link.knowledge_id = k.id AND link.file_id = f.id ) AND u.role IN ('user', 'admin') AND (",
            body,
        )

    def test_owner_admin_or_write_grant_for_this_knowledge_base(self) -> None:
        body = " ".join(owuiclaims.DEFINITION.split("$function$")[1].split())
        self.assertIn(
            "k.user_id = u.id OR u.role = 'admin' OR EXISTS ( SELECT 1 FROM public.access_grant AS a "
            "WHERE a.resource_type = 'knowledge' AND a.resource_id = k.id AND a.permission = 'write' AND ( "
            "(a.principal_type = 'user' AND a.principal_id IN (u.id, '*')) "
            "OR (a.principal_type = 'group' AND EXISTS ( SELECT 1 FROM public.group_member AS m "
            "WHERE m.group_id = a.principal_id AND m.user_id = u.id )) ) ) )",
            body,
        )
