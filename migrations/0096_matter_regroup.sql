-- Lock order: after the binding row, the ask touches only the queue table.
-- Keep a waiting job unclaimable until the binding change commits.
-- The runner may see this migration again under a renumbered stem.

CREATE OR REPLACE FUNCTION public.matter_regroup_ask(p_kb_id text)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_args jsonb;
    v_job_id bigint;
BEGIN
    IF p_kb_id IS NULL OR p_kb_id !~ '^(session:)?[A-Za-z0-9_-]{1,128}$' THEN
        RAISE EXCEPTION 'invalid tenant id';
    END IF;

    -- A worker claiming the row may read the binding before this transaction commits.
    v_args := jsonb_build_object('kb_id', p_kb_id);
    PERFORM 1 FROM public.procrastinate_jobs AS j
    WHERE j.status = 'todo' AND j.task_name = 'gideon.worker.tasks.regroup' AND j.args = v_args
    ORDER BY j.id LIMIT 1 FOR UPDATE SKIP LOCKED;
    IF FOUND THEN
        RETURN;
    END IF;

    v_job_id := (public.procrastinate_defer_jobs_v1(ARRAY[
        ROW('grouping', 'gideon.worker.tasks.regroup', 0, 'regroup-' || p_kb_id, NULL, v_args, NULL)
    ]::public.procrastinate_job_to_defer_v1[]))[1];
    IF v_job_id IS NULL THEN
        RAISE EXCEPTION 'regroup defer refused';
    END IF;
END;
$function$;

ALTER FUNCTION public.matter_regroup_ask(text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.matter_regroup_ask(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.matter_regroup_ask(text) TO gideon_worker;

CREATE OR REPLACE FUNCTION public.matter_regroup_changed()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM public.matter_regroup_ask(OLD.kb_id);
    ELSIF OLD.state IS DISTINCT FROM 'indexed' AND NEW.state = 'indexed' THEN
        PERFORM public.matter_regroup_ask(NEW.kb_id);
    END IF;
    RETURN NULL;
END;
$function$;

ALTER FUNCTION public.matter_regroup_changed() OWNER TO gideon;
REVOKE ALL ON FUNCTION public.matter_regroup_changed() FROM PUBLIC;

DROP TRIGGER IF EXISTS matter_regroup_changed ON public.kb_documents;
CREATE TRIGGER matter_regroup_changed
AFTER UPDATE OR DELETE ON public.kb_documents
FOR EACH ROW EXECUTE FUNCTION public.matter_regroup_changed();
