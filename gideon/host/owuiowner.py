"""The frontend knowledge owner's change, its database privileges and its reply."""

from dataclasses import dataclass
from typing import Final

from gideon.host import report

CALLER: Final = "gideon_reassign"
DEFINER: Final = "gideon_reassign_definer"
SCHEMA: Final = "gideon_reassign"
FUNCTION: Final = f"{SCHEMA}.knowledge_owner_change"
SIGNATURE: Final = f"{FUNCTION}(text, text, text)"

# Both relations must be base tables. A trigger could extend the single write.
BASE_TABLE_COLUMNS: Final = (
    ("public.knowledge", "id", "text"),
    ("public.knowledge", "user_id", "text"),
    ("public.user", "id", "character varying"),
    ("public.user", "role", "character varying"),
)
NO_USER_TRIGGERS: Final = frozenset({"public.knowledge"})


@dataclass(frozen=True, slots=True)
class ColumnGrant:
    """One privilege on named columns of one frontend table."""

    table: str
    privilege: str
    columns: tuple[str, ...]


COLUMN_GRANTS: Final = (
    ColumnGrant("public.knowledge", "SELECT", ("id", "user_id")),
    ColumnGrant("public.knowledge", "UPDATE", ("user_id",)),
    ColumnGrant('public."user"', "SELECT", ("id", "role")),
)
GRANT_SQL: Final = "\n".join(
    f"GRANT {grant.privilege} ({', '.join(grant.columns)}) ON TABLE {grant.table} TO {DEFINER};"
    for grant in COLUMN_GRANTS
)


@dataclass(frozen=True, slots=True)
class RoleReach:
    """Everything one role may reach in the frontend's database, as the read-back expects it."""

    connect: frozenset[str]
    schema_usage: frozenset[str]
    functions: frozenset[str]
    columns: tuple[ColumnGrant, ...]
    # None leaves login unread: the converge grants it after the read-back.
    login: bool | None = False
    attributes: frozenset[str] = frozenset()
    memberships: frozenset[str] = frozenset()
    tables: frozenset[str] = frozenset()
    sequences: frozenset[str] = frozenset()
    create: frozenset[str] = frozenset()
    temporary: frozenset[str] = frozenset()
    default_privileges: frozenset[str] = frozenset()


# The caller's login is the converge's to grant once the rest reads back, so
# a converge over an open caller repairs it in place. The definer owns the
# function but cannot reach it through the schema, and never logs in.
CALLER_REACH: Final = RoleReach(
    connect=frozenset({"openwebui"}), schema_usage=frozenset({"public", SCHEMA}),
    functions=frozenset({SIGNATURE}), columns=(), login=None,
)
DEFINER_REACH: Final = RoleReach(
    connect=frozenset(), schema_usage=frozenset({"public"}), functions=frozenset(), columns=COLUMN_GRANTS,
)


@dataclass(frozen=True, slots=True)
class FunctionProperties:
    """The owner change function's catalog row as the read-back expects it."""

    owner: str
    language: str
    security_definer: bool
    settings: tuple[str, ...]
    execute: frozenset[str]
    grantable: frozenset[str]


FUNCTION_PROPERTIES: Final = FunctionProperties(
    owner=DEFINER, language="plpgsql", security_definer=True,
    settings=("search_path=pg_catalog, pg_temp",),
    execute=frozenset({DEFINER, CALLER}), grantable=frozenset(),
)
OUTCOMES: Final = frozenset({
    "changed", "same_owner", "new_owner_missing", "new_owner_inactive", "owner_moved", "not_found",
})

DEFINITION: Final = f"""CREATE OR REPLACE FUNCTION {FUNCTION}(
    p_kb_id text, p_previous_owner text, p_new_owner text
)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $function$
DECLARE
    argument text;
    current_owner text;
    new_role text;
BEGIN
    FOREACH argument IN ARRAY ARRAY[p_kb_id, p_previous_owner, p_new_owner] LOOP
        IF argument IS NULL OR argument COLLATE pg_catalog."C" !~ '^[A-Za-z0-9_-]{{1,128}}$' THEN
            RAISE EXCEPTION 'invalid id';
        END IF;
    END LOOP;

    SELECT k.user_id INTO current_owner FROM public.knowledge AS k
    WHERE k.id = p_kb_id FOR NO KEY UPDATE;
    IF NOT FOUND THEN
        RETURN 'not_found';
    END IF;
    IF current_owner IS DISTINCT FROM p_previous_owner THEN
        RETURN 'owner_moved';
    END IF;
    IF current_owner = p_new_owner THEN
        RETURN 'same_owner';
    END IF;

    SELECT u.role INTO new_role FROM public."user" AS u WHERE u.id = p_new_owner;
    IF NOT FOUND THEN
        RETURN 'new_owner_missing';
    END IF;
    IF new_role IS NULL OR new_role NOT IN ('user', 'admin') THEN
        RETURN 'new_owner_inactive';
    END IF;

    UPDATE public.knowledge AS k SET user_id = p_new_owner
    WHERE k.id = p_kb_id AND k.user_id = p_previous_owner;
    IF NOT FOUND THEN
        RETURN 'owner_moved';
    END IF;
    RETURN 'changed';
END;
$function$;
ALTER FUNCTION {SIGNATURE} OWNER TO {DEFINER};
REVOKE ALL ON FUNCTION {SIGNATURE} FROM PUBLIC;
GRANT USAGE ON SCHEMA {SCHEMA} TO {CALLER};
GRANT EXECUTE ON FUNCTION {SIGNATURE} TO {CALLER};
"""

# Bind [knowledge base, previous owner, new owner] as one JSON parameter.
CALL: Final = f"SELECT {FUNCTION}($1::jsonb->>0, $1::jsonb->>1, $1::jsonb->>2)"


def parse_reply(stdout: str) -> str | report.Problem:
    """Read one unaligned psql row, allowing only its final line feed."""
    word = stdout.removesuffix("\n")
    if word in OUTCOMES:
        return word
    return report.Problem(
        "the frontend owner change returned an invalid reply",
        "Run the same command again to confirm the owner.",
    )
