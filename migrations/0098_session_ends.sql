-- A turn and a sweep serialize on the upload id before either decides who holds it.
-- The runner may see this migration again under a renumbered stem.

CREATE TABLE IF NOT EXISTS session_files (
    kb_id text NOT NULL REFERENCES public.kb_registry(kb_id) CHECK (kb_id ~ '^session:[A-Za-z0-9_-]{1,128}$'),
    file_id text NOT NULL CHECK (file_id ~ '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'),
    added_by text NOT NULL CHECK (added_by ~ '^[A-Za-z0-9_-]{1,128}$'),
    added_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (kb_id, file_id)
);

CREATE INDEX IF NOT EXISTS session_files_file_id_idx ON public.session_files (file_id);

CREATE TABLE IF NOT EXISTS session_file_claims (
    file_id text PRIMARY KEY CHECK (file_id ~ '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'),
    claimed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    -- exempt: mechanics, bounds refusal after an interrupted sweep. A delete follows within seconds.
    valid_until timestamptz NOT NULL DEFAULT clock_timestamp() + interval '10 minutes'
);

CREATE OR REPLACE FUNCTION public.session_file_claim(p_file_id text, p_ending_chat_ids text[])
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF p_file_id IS NULL OR p_file_id !~ '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$' THEN
        RAISE EXCEPTION 'invalid upload file id';
    END IF;
    IF p_ending_chat_ids IS NULL OR EXISTS (
        SELECT 1 FROM unnest(p_ending_chat_ids) AS chats(chat_id)
        WHERE chat_id IS NULL OR chat_id !~ '^[A-Za-z0-9_-]{1,128}$'
    ) THEN
        RAISE EXCEPTION 'invalid ending chat id';
    END IF;

    PERFORM pg_advisory_xact_lock(hashtextextended(p_file_id, 0));
    DELETE FROM public.session_file_claims WHERE valid_until < clock_timestamp();
    IF EXISTS (
        SELECT 1 FROM public.session_files AS f
        WHERE f.file_id = p_file_id AND substr(f.kb_id, 9) <> ALL(p_ending_chat_ids)
    ) THEN
        RETURN 'held';
    END IF;

    INSERT INTO public.session_file_claims (file_id) VALUES (p_file_id)
    ON CONFLICT (file_id) DO UPDATE
    SET claimed_at = excluded.claimed_at, valid_until = excluded.valid_until;
    RETURN 'claimed';
END;
$function$;

CREATE OR REPLACE FUNCTION public.session_bind(p_chat_id text, p_file_id text, p_added_by text)
RETURNS TABLE (doc_id text, state text)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_status text;
    v_kb_id text := 'session:' || p_chat_id;
BEGIN
    IF p_chat_id IS NULL OR p_chat_id !~ '^[A-Za-z0-9_-]{1,128}$' THEN
        RAISE EXCEPTION 'invalid chat id';
    END IF;
    IF p_file_id IS NULL OR p_file_id !~ '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$' THEN
        RAISE EXCEPTION 'invalid upload file id';
    END IF;
    IF p_added_by IS NULL OR p_added_by !~ '^[A-Za-z0-9_-]{1,128}$' THEN
        RAISE EXCEPTION 'invalid adder id';
    END IF;

    PERFORM pg_advisory_xact_lock(hashtextextended(p_file_id, 0));
    IF EXISTS (
        SELECT 1 FROM public.session_file_claims
        WHERE file_id = p_file_id AND valid_until >= clock_timestamp()
    ) THEN
        state := 'unrecorded';
        RETURN NEXT;
        RETURN;
    END IF;

    -- A settle can remove the tenant between the insert and the lock.
    LOOP
        INSERT INTO public.kb_registry (kb_id, profile, retention_class, created_by)
        VALUES (v_kb_id, 'matter', 'session', p_added_by)
        ON CONFLICT (kb_id) DO NOTHING;
        PERFORM 1 FROM public.kb_registry WHERE kb_id = v_kb_id FOR UPDATE;
        EXIT WHEN FOUND;
    END LOOP;
    INSERT INTO public.session_files (kb_id, file_id, added_by)
    VALUES (v_kb_id, p_file_id, p_added_by)
    ON CONFLICT (kb_id, file_id) DO NOTHING;

    SELECT d.doc_id, d.status INTO doc_id, v_status
    FROM public.owui_files AS f JOIN public.documents AS d ON d.doc_id = f.doc_id
    WHERE f.file_id = p_file_id AND d.profile = 'matter';
    IF NOT FOUND THEN
        state := 'unrecorded';
    ELSIF v_status = 'processing' THEN
        state := 'processing';
    ELSIF v_status = 'ready' THEN
        BEGIN
            state := public.binding_open(v_kb_id, doc_id, p_added_by);
        EXCEPTION
            WHEN raise_exception THEN
                IF SQLERRM <> 'binding room unread' THEN
                    RAISE;
                END IF;
                state := 'unread';
        END;
    ELSE
        state := 'failed';
    END IF;
    RETURN NEXT;
END;
$function$;

CREATE OR REPLACE FUNCTION public.session_tenants()
RETURNS TABLE (chat_id text, created_by text, ended boolean, ended_at bigint, bindings bigint, files jsonb)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    SELECT substr(k.kb_id, 9), k.created_by, k.expires_at IS NOT NULL,
           floor(extract(epoch FROM k.expires_at))::bigint,
           (SELECT count(*) FROM public.kb_documents AS b WHERE b.kb_id = k.kb_id),
           coalesce((
               SELECT jsonb_agg(jsonb_build_object('id', f.file_id, 'added_by', f.added_by) ORDER BY f.file_id)
               FROM public.session_files AS f WHERE f.kb_id = k.kb_id
           ), '[]'::jsonb)
    FROM public.kb_registry AS k WHERE k.retention_class = 'session'
    ORDER BY k.kb_id;
$function$;

-- Both audit writers accept the sweep's file detail shape. No caller-supplied
-- fields outside the identifier and the fixed outcome vocabulary reach the log.
CREATE OR REPLACE FUNCTION public.session_check_outcomes(
    p_chat_id text, p_files jsonb, p_run_id uuid, p_release text
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF p_chat_id IS NULL OR p_chat_id !~ '^[A-Za-z0-9_-]{1,128}$' THEN
        RAISE EXCEPTION 'invalid chat id';
    END IF;
    IF p_run_id IS NULL THEN
        RAISE EXCEPTION 'invalid run id';
    END IF;
    IF p_release IS NULL OR p_release !~ '^(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)(-[0-9A-Za-z-]+([.][0-9A-Za-z-]+)*)?$' THEN
        RAISE EXCEPTION 'invalid release';
    END IF;
    IF jsonb_typeof(p_files) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'invalid file list';
    END IF;
    IF EXISTS (
        SELECT 1 FROM jsonb_array_elements(p_files) AS entries(item)
        WHERE jsonb_typeof(item->'id') IS DISTINCT FROM 'string'
           OR item->>'id' !~ '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
           OR jsonb_typeof(item->'outcome') IS DISTINCT FROM 'string'
           OR CASE WHEN item->>'outcome' = 'kept' THEN
                  jsonb_typeof(item->'reason') IS DISTINCT FROM 'string'
                  OR item->>'reason' NOT IN ('other-owner', 'still-named', 'knowledge', 'session')
                  OR item - 'id' - 'outcome' - 'reason' <> '{}'::jsonb
              ELSE
                  item->>'outcome' NOT IN ('deleted', 'gone', 'failed')
                  OR item - 'id' - 'outcome' <> '{}'::jsonb
              END
    ) THEN
        RAISE EXCEPTION 'invalid file outcome';
    END IF;
    IF EXISTS (
        SELECT 1 FROM jsonb_array_elements(p_files) AS entries(item)
        GROUP BY item->>'id' HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION 'duplicate file id';
    END IF;
END;
$function$;

CREATE OR REPLACE FUNCTION public.session_end(
    p_chat_id text, p_files jsonb, p_run_id uuid, p_release text
)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_kb_id text := 'session:' || p_chat_id;
    v_creator text;
    v_expires_at timestamptz;
    v_row record;
    v_state text;
    v_waiting jsonb;
    v_requeue text[] := ARRAY[]::text[];
    v_jobs bigint[];
    v_asked integer := 0;
BEGIN
    PERFORM public.session_check_outcomes(p_chat_id, p_files, p_run_id, p_release);
    SELECT created_by, expires_at INTO v_creator, v_expires_at
    FROM public.kb_registry WHERE kb_id = v_kb_id AND retention_class = 'session' FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 'absent';
    END IF;
    IF v_expires_at IS NULL THEN
        UPDATE public.kb_registry SET expires_at = now() WHERE kb_id = v_kb_id;
    END IF;

    -- One read of the tenant's waiting unbinds, so a large archive is not
    -- rescanned once per member.
    SELECT coalesce(jsonb_object_agg(j.args->>'doc_id', true), '{}'::jsonb) INTO v_waiting
    FROM public.procrastinate_jobs AS j
    WHERE j.status = 'todo' AND j.task_name = 'gideon.worker.tasks.unbind' AND j.args->>'doc_id' IS NOT NULL
        AND j.args = jsonb_build_object('kb_id', v_kb_id, 'doc_id', j.args->>'doc_id');

    -- Attached files close first: a container's close releases and queues the
    -- members it holds, so a row this loop made removing needs nothing more.
    -- A row already removing whose unbind no longer waits, after a refused
    -- unbind, is queued again in one batch rather than closed one by one.
    FOR v_row IN
        SELECT doc_id, state FROM public.kb_documents WHERE kb_id = v_kb_id ORDER BY own DESC, doc_id
    LOOP
        v_asked := v_asked + 1;
        SELECT b.state INTO v_state FROM public.kb_documents AS b WHERE b.kb_id = v_kb_id AND b.doc_id = v_row.doc_id;
        IF NOT FOUND THEN
            CONTINUE;
        ELSIF v_state <> 'removing' THEN
            PERFORM public.binding_close(v_kb_id, v_row.doc_id);
        ELSIF v_row.state = 'removing' AND NOT (v_waiting ? v_row.doc_id) THEN
            v_requeue := array_append(v_requeue, v_row.doc_id);
        END IF;
    END LOOP;

    IF cardinality(v_requeue) > 0 THEN
        v_jobs := public.procrastinate_defer_jobs_v1(ARRAY(
            SELECT ROW('binding', 'gideon.worker.tasks.unbind', 1, r.doc_id, NULL,
                       jsonb_build_object('kb_id', v_kb_id, 'doc_id', r.doc_id), NULL
                   )::public.procrastinate_job_to_defer_v1
            FROM unnest(v_requeue) AS r(doc_id) ORDER BY r.doc_id
        ));
        IF coalesce(cardinality(v_jobs), 0) <> cardinality(v_requeue) OR array_position(v_jobs, NULL) IS NOT NULL THEN
            RAISE EXCEPTION 'unbinding defer refused';
        END IF;
    END IF;

    IF v_expires_at IS NULL OR v_asked > 0 OR p_files @> '[{"outcome":"deleted"}]'::jsonb THEN
        PERFORM public.audit_log_ensure_partition(now());
        INSERT INTO public.audit_log (run_id, kind, user_id, chat_id, release, detail)
        VALUES (p_run_id, 'session_ended', v_creator, p_chat_id, p_release,
                jsonb_build_object('files', p_files, 'bindings_asked', v_asked));
    END IF;
    RETURN v_asked::text;
END;
$function$;

CREATE OR REPLACE FUNCTION public.session_settle(
    p_chat_id text, p_files jsonb, p_run_id uuid, p_release text, p_ending_chat_ids text[]
)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_kb_id text := 'session:' || p_chat_id;
    v_creator text;
    v_expires_at timestamptz;
    v_file_id text;
BEGIN
    PERFORM public.session_check_outcomes(p_chat_id, p_files, p_run_id, p_release);
    IF p_ending_chat_ids IS NULL OR EXISTS (
        SELECT 1 FROM unnest(p_ending_chat_ids) AS chats(chat_id)
        WHERE chat_id IS NULL OR chat_id !~ '^[A-Za-z0-9_-]{1,128}$'
    ) THEN
        RAISE EXCEPTION 'invalid ending chat id';
    END IF;
    -- The upload locks come before the tenant's row, in session_bind's order,
    -- so a turn recording one of these files commits either before or after the check below.
    FOR v_file_id IN
        SELECT DISTINCT item->>'id' FROM jsonb_array_elements(p_files) AS entries(item) ORDER BY 1
    LOOP
        PERFORM pg_advisory_xact_lock(hashtextextended(v_file_id, 0));
    END LOOP;
    SELECT created_by, expires_at INTO v_creator, v_expires_at
    FROM public.kb_registry WHERE kb_id = v_kb_id AND retention_class = 'session' FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 'absent';
    END IF;
    IF v_expires_at IS NULL THEN
        RETURN 'open';
    END IF;
    IF EXISTS (SELECT 1 FROM public.kb_documents WHERE kb_id = v_kb_id) THEN
        RETURN 'waiting';
    END IF;
    IF EXISTS (
        SELECT 1 FROM public.session_files AS f
        WHERE f.kb_id = v_kb_id AND NOT EXISTS (
            SELECT 1 FROM jsonb_array_elements(p_files) AS entries(item)
            WHERE item->>'id' = f.file_id
        )
    ) THEN
        RETURN 'changed';
    END IF;
    -- A file kept for another reason while a chat not ending tonight records it still
    -- needs this tenant's record, the only one that can later delete it as its uploader's.
    IF EXISTS (
        SELECT 1 FROM jsonb_array_elements(p_files) AS entries(item)
        JOIN public.session_files AS f ON f.file_id = item->>'id' AND f.kb_id <> v_kb_id
        WHERE item->>'reason' IN ('still-named', 'knowledge') AND substr(f.kb_id, 9) <> ALL(p_ending_chat_ids)
    ) THEN
        RETURN 'held';
    END IF;

    DELETE FROM public.session_files WHERE kb_id = v_kb_id;
    DELETE FROM public.kb_registry WHERE kb_id = v_kb_id;
    PERFORM public.audit_log_ensure_partition(now());
    INSERT INTO public.audit_log (run_id, kind, user_id, chat_id, release, detail)
    VALUES (p_run_id, 'session_settled', v_creator, p_chat_id, p_release,
            jsonb_build_object('files', p_files));
    RETURN 'settled';
END;
$function$;

ALTER FUNCTION public.session_file_claim(text, text[]) OWNER TO gideon;
ALTER FUNCTION public.session_bind(text, text, text) OWNER TO gideon;
ALTER FUNCTION public.session_tenants() OWNER TO gideon;
ALTER FUNCTION public.session_check_outcomes(text, jsonb, uuid, text) OWNER TO gideon;
ALTER FUNCTION public.session_end(text, jsonb, uuid, text) OWNER TO gideon;
ALTER FUNCTION public.session_settle(text, jsonb, uuid, text, text[]) OWNER TO gideon;

REVOKE ALL ON FUNCTION public.session_file_claim(text, text[]) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.session_bind(text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.session_tenants() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.session_check_outcomes(text, jsonb, uuid, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.session_end(text, jsonb, uuid, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.session_settle(text, jsonb, uuid, text, text[]) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.session_bind(text, text, text) TO gideon_upload;

-- The sibling's installed roles can predate the retention role.
DO $retention$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'gideon_retention') THEN
        GRANT EXECUTE ON FUNCTION public.session_file_claim(text, text[]) TO gideon_retention;
        GRANT EXECUTE ON FUNCTION public.session_tenants() TO gideon_retention;
        GRANT EXECUTE ON FUNCTION public.session_end(text, jsonb, uuid, text) TO gideon_retention;
        GRANT EXECUTE ON FUNCTION public.session_settle(text, jsonb, uuid, text, text[]) TO gideon_retention;
    END IF;
END;
$retention$;
