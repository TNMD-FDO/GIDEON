-- A learned binding came from frontend membership. Only a new or reopened
-- binding takes the caller's mark. Existing bindings start unmarked.
-- Lock order: tenant registry row, document row, binding row, room row last.
-- The runner may see this migration again under a renumbered stem.

ALTER TABLE kb_documents
    ADD COLUMN IF NOT EXISTS learned boolean NOT NULL DEFAULT false;

CREATE OR REPLACE FUNCTION public.binding_open(p_kb_id text, p_doc_id text, p_added_by text, p_learned boolean)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_chunks bigint;
    v_room public.search_room%ROWTYPE;
    v_left bigint;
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

    IF p_learned IS NULL THEN
        RAISE EXCEPTION 'invalid learned mark';
    END IF;

    -- The subtransaction rolls back a new tenant as well as its refused open.
    BEGIN
        INSERT INTO public.kb_registry (kb_id, profile, retention_class, created_by)
        VALUES (p_kb_id, 'matter', CASE WHEN p_kb_id LIKE 'session:%' THEN 'session' ELSE 'matter' END, p_added_by)
        ON CONFLICT (kb_id) DO NOTHING;
        PERFORM 1 FROM public.kb_registry AS k WHERE k.kb_id = p_kb_id FOR UPDATE;

        SELECT d.room_chunks INTO v_chunks FROM public.documents AS d
        WHERE d.doc_id = p_doc_id AND d.profile = 'matter'
        FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'binding document unavailable';
        END IF;

        -- Wait out a finishing unbind before deciding whether this key is new.
        SELECT b.state INTO v_state FROM public.kb_documents AS b
        WHERE b.kb_id = p_kb_id AND b.doc_id = p_doc_id
        FOR UPDATE;
        IF NOT FOUND THEN
            SELECT r.* INTO v_room FROM public.search_room AS r WHERE r.id = 1 FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'binding room unread';
            END IF;

            -- The first binding already has the document's unbound holding.
            IF v_chunks IS NOT NULL AND EXISTS (
                SELECT 1 FROM public.kb_documents AS b WHERE b.doc_id = p_doc_id
            ) THEN
                v_left := public.room_left(v_room);
                IF v_room.valid_until IS NULL OR v_room.valid_until <= clock_timestamp() OR v_left IS NULL THEN
                    RAISE EXCEPTION 'binding room unread';
                END IF;
                IF v_chunks > 0 AND v_chunks > v_left THEN
                    RAISE EXCEPTION SQLSTATE 'PGR01' USING MESSAGE = 'binding room refused';
                END IF;

                UPDATE public.search_room AS r SET reserved_chunks = r.reserved_chunks + v_chunks
                WHERE r.id = 1 AND v_chunks <> 0;
            END IF;

            INSERT INTO public.kb_documents (kb_id, doc_id, added_by, state, learned)
            VALUES (p_kb_id, p_doc_id, p_added_by, 'pending', p_learned)
            RETURNING state INTO v_state;
        END IF;
    EXCEPTION
        WHEN SQLSTATE 'PGR01' THEN
            RETURN 'room';
    END;

    IF v_state = 'removing' THEN
        UPDATE public.kb_documents AS b SET state = 'pending', indexed_at = NULL, learned = p_learned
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

ALTER FUNCTION public.binding_open(text, text, text, boolean) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.binding_open(text, text, text, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.binding_open(text, text, text, boolean) TO gideon_worker;

CREATE OR REPLACE FUNCTION public.binding_open(p_kb_id text, p_doc_id text, p_added_by text)
RETURNS text
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    SELECT public.binding_open(p_kb_id, p_doc_id, p_added_by, false);
$function$;

ALTER FUNCTION public.binding_open(text, text, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.binding_open(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.binding_open(text, text, text) TO gideon_worker;
