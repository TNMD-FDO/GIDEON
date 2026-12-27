-- The reconcile records each matter's owner and the first time it stood unowned.
-- Each change and its audit row commit together. A date alone deletes nothing.
-- The runner may see this migration again under a renumbered stem.

ALTER TABLE kb_registry
    ADD COLUMN IF NOT EXISTS owner_user_id text CHECK (owner_user_id ~ '^[A-Za-z0-9_-]{1,128}$'),
    ADD COLUMN IF NOT EXISTS unowned_since timestamptz CHECK (unowned_since IS NULL OR retention_class = 'matter');

CREATE OR REPLACE FUNCTION public.matter_owners_record(
    p_run_id uuid, p_release text, p_owners jsonb, p_days integer
)
RETURNS TABLE (kb_id text, event text, unowned_since timestamptz, expires_at timestamptz)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    reading record;
    changed boolean;
    cause text;
BEGIN
    IF p_run_id IS NULL THEN
        RAISE EXCEPTION 'invalid run id';
    END IF;
    IF p_release IS NULL OR p_release !~ '^(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)(-[0-9A-Za-z-]+([.][0-9A-Za-z-]+)*)?$' THEN
        RAISE EXCEPTION 'invalid release';
    END IF;
    IF p_days IS NULL OR p_days NOT BETWEEN 1 AND 3650 THEN
        RAISE EXCEPTION 'invalid day count';
    END IF;
    IF jsonb_typeof(p_owners) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'invalid owner list';
    END IF;
    IF EXISTS (
        SELECT 1 FROM jsonb_array_elements(p_owners) AS entries(item)
        WHERE jsonb_typeof(item->'kb_id') IS DISTINCT FROM 'string'
           OR item->>'kb_id' !~ '^[A-Za-z0-9_-]{1,128}$'
           OR jsonb_typeof(item->'owner_user_id') IS DISTINCT FROM 'string'
           OR item->>'owner_user_id' !~ '^[A-Za-z0-9_-]{1,128}$'
           OR jsonb_typeof(item->'unowned') IS DISTINCT FROM 'boolean'
           OR item - 'kb_id' - 'owner_user_id' - 'unowned' <> '{}'::jsonb
    ) THEN
        RAISE EXCEPTION 'invalid owner reading';
    END IF;
    IF EXISTS (
        SELECT 1 FROM jsonb_array_elements(p_owners) AS entries(item)
        GROUP BY item->>'kb_id' HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION 'duplicate knowledge base';
    END IF;

    PERFORM public.audit_log_ensure_partition(now());
    FOR reading IN
        SELECT k.kb_id, k.owner_user_id AS prior_owner, k.unowned_since, k.expires_at,
               o.owner_user_id, o.unowned
        FROM public.kb_registry AS k
        JOIN jsonb_to_recordset(p_owners) AS o(kb_id text, owner_user_id text, unowned boolean)
          ON o.kb_id = k.kb_id
        WHERE k.retention_class = 'matter'
        ORDER BY k.kb_id FOR UPDATE OF k
    LOOP
        kb_id := reading.kb_id;
        unowned_since := reading.unowned_since;
        expires_at := reading.expires_at;
        changed := reading.prior_owner IS NOT NULL AND reading.prior_owner <> reading.owner_user_id;

        IF changed THEN
            event := 'matter_owner_changed';
            INSERT INTO public.audit_log (run_id, kind, user_id, kb_ids, release, detail)
            VALUES (p_run_id, event, reading.owner_user_id, ARRAY[kb_id], p_release,
                    jsonb_build_object('previous_owner_user_id', reading.prior_owner,
                                       'owner_user_id', reading.owner_user_id));
            RETURN NEXT;
        END IF;

        IF reading.unowned AND unowned_since IS NULL THEN
            unowned_since := now();
            expires_at := unowned_since + make_interval(days => p_days);
            event := 'matter_unowned';
            INSERT INTO public.audit_log (run_id, kind, user_id, kb_ids, release, detail)
            VALUES (p_run_id, event, reading.owner_user_id, ARRAY[kb_id], p_release,
                    jsonb_build_object('unowned_since', unowned_since, 'expires_at', expires_at));
            RETURN NEXT;
        ELSIF NOT reading.unowned AND unowned_since IS NOT NULL THEN
            cause := CASE WHEN changed THEN 'reassigned' ELSE 'restored' END;
            event := 'matter_unowned_ended';
            INSERT INTO public.audit_log (run_id, kind, user_id, kb_ids, release, detail)
            VALUES (p_run_id, event, reading.owner_user_id, ARRAY[kb_id], p_release,
                    jsonb_build_object('unowned_since', unowned_since, 'expires_at', expires_at, 'cause', cause));
            RETURN NEXT;
            unowned_since := NULL;
            expires_at := NULL;
        END IF;

        IF reading.prior_owner IS DISTINCT FROM reading.owner_user_id
           OR reading.unowned_since IS DISTINCT FROM unowned_since THEN
            UPDATE public.kb_registry AS k
            SET owner_user_id = reading.owner_user_id,
                unowned_since = matter_owners_record.unowned_since,
                expires_at = matter_owners_record.expires_at
            WHERE k.kb_id = reading.kb_id;
        END IF;
    END LOOP;
END;
$function$;

ALTER FUNCTION public.matter_owners_record(uuid, text, jsonb, integer) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.matter_owners_record(uuid, text, jsonb, integer) FROM PUBLIC;
-- The push smoke converges the sibling with the installed release's roles, which
-- may predate gideon_owners (run 51948294734): its grants wait for the role there.
DO $owners$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'gideon_owners') THEN
        GRANT EXECUTE ON FUNCTION public.matter_owners_record(uuid, text, jsonb, integer) TO gideon_owners;
        GRANT USAGE ON SCHEMA public TO gideon_owners;
    END IF;
END;
$owners$;

CREATE OR REPLACE VIEW public.unowned_matters AS
SELECT k.kb_id, k.owner_user_id, k.unowned_since, k.expires_at, count(*) AS binding_count
FROM public.kb_registry AS k
JOIN public.kb_documents AS d ON d.kb_id = k.kb_id
WHERE k.retention_class = 'matter' AND k.unowned_since IS NOT NULL
GROUP BY k.kb_id;

ALTER VIEW public.unowned_matters OWNER TO gideon;
GRANT SELECT ON TABLE public.unowned_matters TO gideon_ro_metrics, gideon_ro_session;
