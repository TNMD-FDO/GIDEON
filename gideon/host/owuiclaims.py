"""The frontend's unlinked upload claims, their read privileges and link rule.

Open WebUI 2a960a59: routers/files.py:210-220 checks the link against
models/access_grants.py:562-620 and models/groups.py:73-86. utils/auth.py:519-528
checks the account. routers/retrieval.py:2004,2065,2096 sets the hash on
either success path and clears it on failure.
"""

from typing import Final

from gideon.host import owuitables
from gideon.host.owuiowner import ColumnGrant, FunctionProperties, RoleReach

DEFINER: Final = "gideon_claims_definer"
READER: Final = "gideon_ro_owui"

BASE_TABLE_COLUMNS: Final = (
    ("public.file", "id", "character varying"),
    ("public.file", "user_id", "character varying"),
    ("public.file", "hash", "text"),
    ("public.file", "meta", "json"),
    ("public.knowledge", "id", "text"),
    ("public.knowledge", "user_id", "text"),
    ("public.knowledge_file", "knowledge_id", "text"),
    ("public.knowledge_file", "file_id", "text"),
    ("public.user", "id", "character varying"),
    ("public.user", "role", "character varying"),
    ("public.access_grant", "resource_type", "text"),
    ("public.access_grant", "resource_id", "text"),
    ("public.access_grant", "principal_type", "text"),
    ("public.access_grant", "principal_id", "text"),
    ("public.access_grant", "permission", "text"),
    ("public.group_member", "group_id", "text"),
    ("public.group_member", "user_id", "text"),
)
COLUMN_GRANTS: Final = tuple(
    ColumnGrant(
        'public."user"' if table == "public.user" else table, "SELECT",
        tuple(column for source, column, _ in BASE_TABLE_COLUMNS if source == table),
    )
    for table in dict.fromkeys(source for source, _, _ in BASE_TABLE_COLUMNS)
)
GRANT_SQL: Final = "\n".join(
    f"GRANT {grant.privilege} ({', '.join(grant.columns)}) ON TABLE {grant.table} TO {DEFINER};"
    for grant in COLUMN_GRANTS
)
DEFINER_REACH: Final = RoleReach(
    connect=frozenset(), schema_usage=frozenset({"public"}), functions=frozenset(), columns=COLUMN_GRANTS,
)
FUNCTION_PROPERTIES: Final = FunctionProperties(
    owner=DEFINER, language="sql", security_definer=True,
    settings=("search_path=pg_catalog, pg_temp",),
    execute=frozenset({DEFINER, READER}), grantable=frozenset(),
)
VOLATILITY: Final = "STABLE"

DEFINITION: Final = f"""CREATE OR REPLACE FUNCTION {owuitables.CLAIMS_SIGNATURE}
RETURNS TABLE (file_id text, knowledge_id text)
LANGUAGE sql
{VOLATILITY}
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $function$
    SELECT f.id::text, k.id::text
    FROM public.file AS f
    JOIN public.knowledge AS k ON k.id = f.meta -> 'data' ->> 'knowledge_id'
    JOIN public."user" AS u ON u.id = f.user_id
    WHERE f.hash IS NULL
      AND NOT EXISTS (
          SELECT 1 FROM public.knowledge_file AS link
          WHERE link.knowledge_id = k.id AND link.file_id = f.id
      )
      AND u.role IN ('user', 'admin')
      AND (
          k.user_id = u.id OR u.role = 'admin' OR EXISTS (
              SELECT 1 FROM public.access_grant AS a
              WHERE a.resource_type = 'knowledge' AND a.resource_id = k.id
                AND a.permission = 'write'
                AND (
                    (a.principal_type = 'user' AND a.principal_id IN (u.id, '*'))
                    OR (a.principal_type = 'group' AND EXISTS (
                        SELECT 1 FROM public.group_member AS m
                        WHERE m.group_id = a.principal_id AND m.user_id = u.id
                    ))
                )
          )
      )
$function$;
ALTER FUNCTION {owuitables.CLAIMS_SIGNATURE} OWNER TO {DEFINER};
REVOKE ALL ON FUNCTION {owuitables.CLAIMS_SIGNATURE} FROM PUBLIC;
GRANT USAGE ON SCHEMA {owuitables.CLAIMS_SCHEMA} TO {READER};
GRANT EXECUTE ON FUNCTION {owuitables.CLAIMS_SIGNATURE} TO {READER};
"""
