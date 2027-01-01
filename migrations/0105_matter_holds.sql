-- A litigation hold belongs to the matter through owner and binding changes.
-- Each change and its audit row commit together. The runner may see this
-- migration again under a renumbered stem.

ALTER TABLE kb_registry
    ADD COLUMN IF NOT EXISTS held_since timestamptz CHECK (held_since IS NULL OR retention_class = 'matter');

CREATE OR REPLACE FUNCTION public.matter_hold_record(
    p_run_id uuid, p_release text, p_kb_id text, p_act text, p_asked_by text
)
RETURNS TABLE (outcome text, held_since timestamptz)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    event text;
BEGIN
    IF p_run_id IS NULL THEN
        RAISE EXCEPTION 'invalid run id';
    END IF;
    IF p_release IS NULL OR p_release !~ '^(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)(-[0-9A-Za-z-]+([.][0-9A-Za-z-]+)*)?$' THEN
        RAISE EXCEPTION 'invalid release';
    END IF;
    IF p_kb_id IS NULL OR p_kb_id !~ '^[A-Za-z0-9_-]{1,128}$' THEN
        RAISE EXCEPTION 'invalid matter id';
    END IF;
    IF p_act IS NULL OR p_act NOT IN ('set', 'lift') THEN
        RAISE EXCEPTION 'invalid hold act';
    END IF;
    IF p_asked_by IS NOT NULL AND p_asked_by !~ '^(CHU-attorney|CHU-investigator|CHU-paralegal|TRAD-attorney|TRAD-investigator|TRAD-legal-assistant|support|CSA)-[1-9][0-9]*$' THEN
        RAISE EXCEPTION 'invalid role id';
    END IF;

    SELECT k.held_since INTO held_since
    FROM public.kb_registry AS k
    WHERE k.kb_id = p_kb_id AND k.retention_class = 'matter'
    FOR UPDATE OF k;

    IF NOT FOUND THEN
        outcome := 'no_matter';
    ELSIF p_act = 'set' AND held_since IS NOT NULL THEN
        outcome := 'already_held';
    ELSIF p_act = 'lift' AND held_since IS NULL THEN
        outcome := 'not_held';
    ELSE
        PERFORM public.audit_log_ensure_partition(now());
        IF p_act = 'set' THEN
            outcome := 'set';
            event := 'matter_hold_set';
            UPDATE public.kb_registry AS k
            SET held_since = now()
            WHERE k.kb_id = p_kb_id
            RETURNING k.held_since INTO held_since;
        ELSE
            outcome := 'lifted';
            event := 'matter_hold_lifted';
            UPDATE public.kb_registry AS k
            SET held_since = NULL
            WHERE k.kb_id = p_kb_id;
        END IF;
        INSERT INTO public.audit_log (run_id, kind, user_id, kb_ids, release, detail)
        VALUES (p_run_id, event, NULL, ARRAY[p_kb_id], p_release,
                jsonb_strip_nulls(jsonb_build_object('held_since', held_since, 'asked_by', p_asked_by)));
    END IF;
    RETURN NEXT;
END;
$function$;

ALTER FUNCTION public.matter_hold_record(uuid, text, text, text, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.matter_hold_record(uuid, text, text, text, text) FROM PUBLIC;
-- The push smoke converges the sibling with the installed release's roles,
-- which may predate gideon_holds.
DO $holds$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'gideon_holds') THEN
        GRANT EXECUTE ON FUNCTION public.matter_hold_record(uuid, text, text, text, text) TO gideon_holds;
        GRANT USAGE ON SCHEMA public TO gideon_holds;
    END IF;
END;
$holds$;

CREATE OR REPLACE VIEW public.unowned_matters AS
SELECT k.kb_id, k.owner_user_id, k.unowned_since, k.expires_at, count(*) AS binding_count, k.held_since
FROM public.kb_registry AS k
JOIN public.kb_documents AS d ON d.kb_id = k.kb_id
WHERE k.retention_class = 'matter' AND k.unowned_since IS NOT NULL
GROUP BY k.kb_id;

CREATE OR REPLACE VIEW public.held_matters AS
SELECT k.kb_id, k.held_since
FROM public.kb_registry AS k
WHERE k.retention_class = 'matter' AND k.held_since IS NOT NULL;

ALTER VIEW public.held_matters OWNER TO gideon;
GRANT SELECT ON TABLE public.held_matters TO gideon_ro_metrics, gideon_ro_session, gideon_ro_grafana;
