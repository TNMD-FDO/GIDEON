-- Ask for an indexed binding's fill into the release's generation, and record a switch's asks.
-- The runner may see this migration again under a renumbered stem.

CREATE OR REPLACE FUNCTION public.binding_fill(p_kb_id text, p_doc_id text)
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
    IF v_state <> 'indexed' THEN
        RETURN v_state;
    END IF;

    v_task := 'gideon.worker.tasks.fill';
    v_args := jsonb_build_object('kb_id', p_kb_id, 'doc_id', p_doc_id);
    IF EXISTS (
        SELECT 1 FROM public.procrastinate_jobs AS j
        WHERE j.status = 'todo' AND j.task_name = v_task AND j.args = v_args
    ) THEN
        RETURN 'waiting';
    END IF;
    v_job_id := (public.procrastinate_defer_jobs_v1(ARRAY[
        ROW('binding', v_task, 0, p_doc_id, NULL, v_args, NULL)
    ]::public.procrastinate_job_to_defer_v1[]))[1];
    IF v_job_id IS NULL THEN
        RAISE EXCEPTION 'binding defer refused';
    END IF;
    RETURN 'asked';
END;
$function$;

ALTER FUNCTION public.binding_fill(text, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.binding_fill(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.binding_fill(text, text) TO gideon_worker;

-- A foreign key would lock the generation alongside the bindings during the switch.
CREATE TABLE IF NOT EXISTS binding_switch_asks (
    gen_id text NOT NULL CHECK (gen_id ~ '^(matters)__m[1-9][0-9]*__[a-z0-9]+(?:-[a-z0-9]+)*$'),
    promoted_at timestamptz NOT NULL,
    asked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (gen_id, promoted_at)
);
REVOKE ALL ON TABLE public.binding_switch_asks FROM PUBLIC;
GRANT SELECT, INSERT ON TABLE public.binding_switch_asks TO gideon_worker;
