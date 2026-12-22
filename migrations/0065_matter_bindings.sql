-- The binding record owns which tenants hold a matter document.
-- A request and its deferred store write commit in the same transaction.
-- The runner may see this migration again under a renumbered stem.

CREATE TABLE IF NOT EXISTS kb_registry (
    kb_id text PRIMARY KEY CHECK (kb_id ~ '^(session:)?[A-Za-z0-9_-]{1,128}$'),
    profile text NOT NULL CHECK (profile = 'matter'),
    retention_class text NOT NULL CHECK (retention_class IN ('session', 'matter')),
    created_by text NOT NULL CHECK (created_by ~ '^[A-Za-z0-9_-]{1,128}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz,
    CHECK ((retention_class = 'session') = (kb_id LIKE 'session:%'))
);

CREATE TABLE IF NOT EXISTS kb_documents (
    kb_id text NOT NULL REFERENCES public.kb_registry(kb_id),
    doc_id text NOT NULL REFERENCES public.documents(doc_id),
    added_by text NOT NULL CHECK (added_by ~ '^[A-Za-z0-9_-]{1,128}$'),
    added_at timestamptz NOT NULL DEFAULT now(),
    state text NOT NULL CHECK (state IN ('pending', 'indexed', 'removing')),
    indexed_at timestamptz,
    CHECK ((state = 'indexed') = (indexed_at IS NOT NULL)),
    PRIMARY KEY (kb_id, doc_id)
);

CREATE INDEX IF NOT EXISTS kb_documents_doc_id_idx ON public.kb_documents (doc_id);

CREATE OR REPLACE FUNCTION public.binding_open(p_kb_id text, p_doc_id text, p_added_by text)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_state text;
    v_args jsonb;
    v_job_id bigint;
BEGIN
    IF p_kb_id IS NULL OR p_kb_id !~ '^(session:)?[A-Za-z0-9_-]{1,128}$' THEN
        RAISE EXCEPTION 'invalid tenant id';
    END IF;
    IF p_doc_id IS NULL OR p_doc_id !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'invalid document id';
    END IF;
    IF p_added_by IS NULL OR p_added_by !~ '^[A-Za-z0-9_-]{1,128}$' THEN
        RAISE EXCEPTION 'invalid adder id';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM public.documents AS d WHERE d.doc_id = p_doc_id AND d.profile = 'matter'
    ) THEN
        RAISE EXCEPTION 'binding document unavailable';
    END IF;

    INSERT INTO public.kb_registry (kb_id, profile, retention_class, created_by)
    VALUES (p_kb_id, 'matter', CASE WHEN p_kb_id LIKE 'session:%' THEN 'session' ELSE 'matter' END, p_added_by)
    ON CONFLICT (kb_id) DO NOTHING;
    PERFORM 1 FROM public.kb_registry AS k WHERE k.kb_id = p_kb_id FOR UPDATE;

    -- A finishing unbind can delete the row between the insert and the lock.
    LOOP
        INSERT INTO public.kb_documents (kb_id, doc_id, added_by, state)
        VALUES (p_kb_id, p_doc_id, p_added_by, 'pending')
        ON CONFLICT (kb_id, doc_id) DO NOTHING;
        SELECT b.state INTO v_state FROM public.kb_documents AS b
        WHERE b.kb_id = p_kb_id AND b.doc_id = p_doc_id
        FOR UPDATE;
        EXIT WHEN FOUND;
    END LOOP;

    IF v_state = 'removing' THEN
        UPDATE public.kb_documents AS b SET state = 'pending', indexed_at = NULL
        WHERE b.kb_id = p_kb_id AND b.doc_id = p_doc_id
        RETURNING b.state INTO v_state;
    END IF;

    -- The row lock serializes requests for this binding. No queueing lock is
    -- held, so a stalled job can retry while another job waits for the document.
    v_args := jsonb_build_object('kb_id', p_kb_id, 'doc_id', p_doc_id);
    IF v_state = 'pending' AND NOT EXISTS (
        SELECT 1 FROM public.procrastinate_jobs AS j
        WHERE j.status = 'todo' AND j.task_name = 'gideon.worker.tasks.bind' AND j.args = v_args
    ) THEN
        v_job_id := (public.procrastinate_defer_jobs_v1(ARRAY[
            ROW('binding', 'gideon.worker.tasks.bind', 1, p_doc_id, NULL, v_args, NULL)
        ]::public.procrastinate_job_to_defer_v1[]))[1];
        IF v_job_id IS NULL THEN
            RAISE EXCEPTION 'binding defer refused';
        END IF;
    END IF;
    RETURN v_state;
END;
$function$;

CREATE OR REPLACE FUNCTION public.binding_close(p_kb_id text, p_doc_id text)
RETURNS text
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
    IF p_doc_id IS NULL OR p_doc_id !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'invalid document id';
    END IF;

    PERFORM 1 FROM public.kb_documents AS b
    WHERE b.kb_id = p_kb_id AND b.doc_id = p_doc_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 'absent';
    END IF;

    UPDATE public.kb_documents AS b SET state = 'removing', indexed_at = NULL
    WHERE b.kb_id = p_kb_id AND b.doc_id = p_doc_id;

    v_args := jsonb_build_object('kb_id', p_kb_id, 'doc_id', p_doc_id);
    IF NOT EXISTS (
        SELECT 1 FROM public.procrastinate_jobs AS j
        WHERE j.status = 'todo' AND j.task_name = 'gideon.worker.tasks.unbind' AND j.args = v_args
    ) THEN
        v_job_id := (public.procrastinate_defer_jobs_v1(ARRAY[
            ROW('binding', 'gideon.worker.tasks.unbind', 1, p_doc_id, NULL, v_args, NULL)
        ]::public.procrastinate_job_to_defer_v1[]))[1];
        IF v_job_id IS NULL THEN
            RAISE EXCEPTION 'unbinding defer refused';
        END IF;
    END IF;
    RETURN 'removing';
END;
$function$;

ALTER FUNCTION public.binding_open(text, text, text) OWNER TO gideon;
ALTER FUNCTION public.binding_close(text, text) OWNER TO gideon;

REVOKE ALL ON FUNCTION public.binding_open(text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.binding_close(text, text) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.binding_open(text, text, text) TO gideon_worker;
GRANT EXECUTE ON FUNCTION public.binding_close(text, text) TO gideon_worker;
GRANT SELECT, UPDATE, DELETE ON TABLE public.kb_documents TO gideon_worker;
GRANT SELECT ON TABLE public.kb_registry TO gideon_worker;
GRANT DELETE ON TABLE public.chunk_embeddings TO gideon_worker;
