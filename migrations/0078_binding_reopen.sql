-- Reopen before promotion and ask for work from the current binding after it.
-- The runner may see this migration again under a renumbered stem.

CREATE OR REPLACE FUNCTION public.binding_reopen(p_kb_id text, p_doc_id text)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_state text;
BEGIN
    IF p_kb_id IS NULL OR p_kb_id !~ '^(session:)?[A-Za-z0-9_-]{1,128}$' THEN
        RAISE EXCEPTION 'invalid tenant id';
    END IF;
    IF p_doc_id IS NULL OR p_doc_id !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'invalid document id';
    END IF;

    SELECT b.state INTO v_state FROM public.kb_documents AS b
    WHERE b.kb_id = p_kb_id AND b.doc_id = p_doc_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 'absent';
    END IF;
    IF v_state <> 'indexed' THEN
        RETURN v_state;
    END IF;

    UPDATE public.kb_documents AS b SET state = 'pending', indexed_at = NULL
    WHERE b.kb_id = p_kb_id AND b.doc_id = p_doc_id;
    RETURN 'reopened';
END;
$function$;

CREATE OR REPLACE FUNCTION public.binding_ask(p_kb_id text, p_doc_id text)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_state text;
    v_task text;
    v_args jsonb;
    v_job_id bigint;
BEGIN
    IF p_kb_id IS NULL OR p_kb_id !~ '^(session:)?[A-Za-z0-9_-]{1,128}$' THEN
        RAISE EXCEPTION 'invalid tenant id';
    END IF;
    IF p_doc_id IS NULL OR p_doc_id !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'invalid document id';
    END IF;

    SELECT b.state INTO v_state FROM public.kb_documents AS b
    WHERE b.kb_id = p_kb_id AND b.doc_id = p_doc_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 'absent';
    END IF;
    IF v_state = 'indexed' THEN
        RETURN 'indexed';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM public.index_generations WHERE collection = 'matters' AND state = 'live'
    ) THEN
        RETURN 'not-live';
    END IF;

    -- A doing job may already have seen the hold. Only a waiting job covers the ask.
    v_task := CASE v_state WHEN 'pending' THEN 'gideon.worker.tasks.bind'
                           WHEN 'removing' THEN 'gideon.worker.tasks.unbind' END;
    v_args := jsonb_build_object('kb_id', p_kb_id, 'doc_id', p_doc_id);
    IF EXISTS (
        SELECT 1 FROM public.procrastinate_jobs AS j
        WHERE j.status = 'todo' AND j.task_name = v_task AND j.args = v_args
    ) THEN
        RETURN 'waiting';
    END IF;
    v_job_id := (public.procrastinate_defer_jobs_v1(ARRAY[
        ROW('binding', v_task, 1, p_doc_id, NULL, v_args, NULL)
    ]::public.procrastinate_job_to_defer_v1[]))[1];
    IF v_job_id IS NULL THEN
        RAISE EXCEPTION 'binding defer refused';
    END IF;
    RETURN 'asked';
END;
$function$;

ALTER FUNCTION public.binding_reopen(text, text) OWNER TO gideon;
ALTER FUNCTION public.binding_ask(text, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.binding_reopen(text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.binding_ask(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.binding_reopen(text, text) TO gideon_worker;
GRANT EXECUTE ON FUNCTION public.binding_ask(text, text) TO gideon_worker;
