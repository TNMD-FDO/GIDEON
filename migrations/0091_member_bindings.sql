-- A binding can be held directly and by any number of ready containers.
-- Lock order: tenant registry row, all document rows in document id order,
-- their binding rows, then the room row last. Upload takes document before room.
-- The runner may see this migration again under a renumbered stem.

ALTER TABLE kb_documents
    ADD COLUMN IF NOT EXISTS own boolean NOT NULL DEFAULT true,
    DROP CONSTRAINT IF EXISTS kb_documents_learned_own,
    ADD CONSTRAINT kb_documents_learned_own CHECK (NOT learned OR own);

-- A null adder asks only for members of an already standing binding.
CREATE OR REPLACE FUNCTION public.binding_open_members(
    p_kb_id text, p_doc_id text, p_added_by text, p_learned boolean
)
RETURNS TABLE (root_state text, opened integer, refused integer)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_locked text[];
    v_ready text[];
    v_level text[] := ARRAY[p_doc_id];
    v_seen text[] := ARRAY[p_doc_id];
    v_parents text[];
    v_id text;
    v_adder text;
    v_root boolean;
    v_root_ready boolean;
    v_waiting jsonb;
    v_opened boolean;
    v_state text;
    v_own boolean;
    v_chunks bigint;
    v_room public.search_room%ROWTYPE;
    v_left bigint;
    v_args jsonb;
    v_job_id bigint;
BEGIN
    opened := 0;
    refused := 0;
    PERFORM 1 FROM public.kb_registry AS k WHERE k.kb_id = p_kb_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN NEXT;
        RETURN;
    END IF;

    -- UNION visits a shared document once. Only a ready container has final links.
    WITH RECURSIVE ready(doc_id) AS (
        SELECT d.doc_id FROM public.documents AS d
        WHERE d.doc_id = p_doc_id AND d.profile = 'matter' AND d.status = 'ready'
        UNION
        SELECT d.doc_id FROM ready AS c
        JOIN public.document_members AS m ON m.container = c.doc_id
        JOIN public.documents AS d ON d.doc_id = m.member
        WHERE d.profile = 'matter' AND d.status = 'ready'
    ), locked AS (
        SELECT d.doc_id, d.status FROM public.documents AS d
        WHERE d.profile = 'matter' AND (d.doc_id = p_doc_id OR d.doc_id IN (SELECT doc_id FROM ready))
        ORDER BY d.doc_id FOR UPDATE OF d
    )
    SELECT array_agg(l.doc_id), array_agg(l.doc_id) FILTER (WHERE l.status = 'ready')
    INTO v_locked, v_ready FROM locked AS l;
    IF v_locked IS NULL OR NOT (p_doc_id = ANY(v_locked)) THEN
        IF p_added_by IS NOT NULL THEN
            RAISE EXCEPTION 'binding document unavailable';
        END IF;
        RETURN NEXT;
        RETURN;
    END IF;

    -- Each array below is joined through unnest, so every document is one key
    -- lookup: an array matched as a filter is scanned once per row it meets.
    PERFORM 1 FROM unnest(v_locked) AS l(doc_id)
    JOIN public.kb_documents AS b ON b.kb_id = p_kb_id AND b.doc_id = l.doc_id
    ORDER BY b.doc_id FOR UPDATE OF b;
    SELECT b.added_by, b.state INTO v_adder, root_state FROM public.kb_documents AS b
    WHERE b.kb_id = p_kb_id AND b.doc_id = p_doc_id;
    IF p_added_by IS NULL AND (NOT FOUND OR root_state = 'removing' OR v_ready IS NULL) THEN
        RETURN NEXT;
        RETURN;
    END IF;
    v_adder := coalesce(v_adder, p_added_by);

    IF EXISTS (
        SELECT 1 FROM unnest(v_locked) AS candidate(id)
        WHERE (p_added_by IS NOT NULL OR candidate.id <> p_doc_id)
        AND NOT EXISTS (
            SELECT 1 FROM public.kb_documents AS b WHERE b.kb_id = p_kb_id AND b.doc_id = candidate.id
        )
    ) THEN
        SELECT r.* INTO v_room FROM public.search_room AS r WHERE r.id = 1 FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'binding room unread';
        END IF;
    END IF;

    -- Read the tenant's waiting binds once: a check per member would scan the
    -- queue each time, this call's own new jobs included.
    SELECT coalesce(jsonb_object_agg(j.args->>'doc_id', true), '{}'::jsonb) INTO v_waiting
    FROM public.procrastinate_jobs AS j
    WHERE j.status = 'todo' AND j.task_name = 'gideon.worker.tasks.bind' AND j.args->>'doc_id' IS NOT NULL
        AND j.args = jsonb_build_object('kb_id', p_kb_id, 'doc_id', j.args->>'doc_id');
    v_root_ready := p_doc_id = ANY(coalesce(v_ready, ARRAY[]::text[]));

    WHILE cardinality(v_level) > 0 LOOP
        v_parents := ARRAY[]::text[];
        FOREACH v_id IN ARRAY v_level LOOP
            v_root := v_id = p_doc_id;
            SELECT b.state, b.own INTO v_state, v_own FROM public.kb_documents AS b
            WHERE b.kb_id = p_kb_id AND b.doc_id = v_id;
            v_opened := NOT FOUND OR v_state = 'removing';
            IF v_state IS NULL THEN
                SELECT d.room_chunks INTO v_chunks FROM public.documents AS d WHERE d.doc_id = v_id;
                -- The first binding takes over the document's unbound holding.
                IF v_chunks IS NOT NULL AND EXISTS (
                    SELECT 1 FROM public.kb_documents AS b WHERE b.doc_id = v_id
                ) THEN
                    v_left := public.room_left(v_room);
                    IF v_room.valid_until IS NULL OR v_room.valid_until <= clock_timestamp() OR v_left IS NULL THEN
                        RAISE EXCEPTION 'binding room unread';
                    END IF;
                    IF v_chunks > 0 AND v_chunks > v_left THEN
                        IF v_root THEN
                            RAISE EXCEPTION SQLSTATE 'PGR01' USING MESSAGE = 'binding room refused';
                        END IF;
                        refused := refused + 1;
                        CONTINUE;
                    END IF;
                    UPDATE public.search_room AS r SET reserved_chunks = r.reserved_chunks + v_chunks
                    WHERE r.id = 1 RETURNING r.* INTO v_room;
                END IF;
                INSERT INTO public.kb_documents (kb_id, doc_id, added_by, state, learned, own)
                VALUES (p_kb_id, v_id, v_adder, 'pending', v_root AND p_learned, v_root)
                RETURNING state INTO v_state;
            ELSIF v_state = 'removing' THEN
                UPDATE public.kb_documents AS b SET state = 'pending', indexed_at = NULL,
                    learned = v_root AND p_learned, own = v_root
                WHERE b.kb_id = p_kb_id AND b.doc_id = v_id
                RETURNING b.state INTO v_state;
            ELSIF p_added_by IS NOT NULL AND v_root AND NOT v_own THEN
                UPDATE public.kb_documents AS b SET own = true, learned = p_learned
                WHERE b.kb_id = p_kb_id AND b.doc_id = v_id;
            END IF;

            IF NOT v_root OR v_root_ready THEN
                v_parents := array_append(v_parents, v_id);
            END IF;
            IF v_root THEN
                root_state := v_state;
                IF p_added_by IS NULL THEN
                    CONTINUE;
                END IF;
            ELSIF v_opened THEN
                opened := opened + 1;
            ELSE
                CONTINUE;
            END IF;

            -- A row this call opens takes a job of its own: an older waiting one
            -- may run before the commit, read the row's earlier state, and skip.
            v_args := jsonb_build_object('kb_id', p_kb_id, 'doc_id', v_id);
            IF v_state = 'pending' AND (v_opened OR NOT (v_waiting ? v_id)) THEN
                v_job_id := (public.procrastinate_defer_jobs_v1(ARRAY[
                    ROW('binding', 'gideon.worker.tasks.bind', 1, v_id, NULL, v_args, NULL)
                ]::public.procrastinate_job_to_defer_v1[]))[1];
                IF v_job_id IS NULL THEN
                    RAISE EXCEPTION 'binding defer refused';
                END IF;
            END IF;
        END LOOP;

        -- Only accepted parents pass on a hold. A second path can reach a
        -- child of a refused parent later, through another accepted parent.
        v_level := ARRAY(
            SELECT m.member FROM unnest(v_parents) AS p(doc_id)
            JOIN public.document_members AS m ON m.container = p.doc_id
            INTERSECT SELECT unnest(v_ready)
            EXCEPT SELECT unnest(v_seen)
            ORDER BY 1
        );
        v_seen := v_seen || v_level;
    END LOOP;
    RETURN NEXT;
END;
$function$;

ALTER FUNCTION public.binding_open_members(text, text, text, boolean) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.binding_open_members(text, text, text, boolean) FROM PUBLIC;

CREATE OR REPLACE FUNCTION public.binding_members(p_kb_id text, p_doc_id text)
RETURNS TABLE (opened integer, refused integer)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF p_kb_id IS NULL OR p_kb_id !~ '^(session:)?[A-Za-z0-9_-]{1,128}$' THEN
        RAISE EXCEPTION 'invalid tenant id';
    END IF;
    IF p_doc_id IS NULL OR p_doc_id !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'invalid document id';
    END IF;

    RETURN QUERY SELECT s.opened, s.refused
    FROM public.binding_open_members(p_kb_id, p_doc_id, NULL, false) AS s;
END;
$function$;

ALTER FUNCTION public.binding_members(text, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.binding_members(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.binding_members(text, text) TO gideon_worker;

CREATE OR REPLACE FUNCTION public.binding_open(p_kb_id text, p_doc_id text, p_added_by text, p_learned boolean)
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
        SELECT s.root_state INTO STRICT v_state
        FROM public.binding_open_members(p_kb_id, p_doc_id, p_added_by, p_learned) AS s;
    EXCEPTION
        WHEN SQLSTATE 'PGR01' THEN
            RETURN 'room';
    END;
    RETURN v_state;
END;
$function$;

ALTER FUNCTION public.binding_open(text, text, text, boolean) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.binding_open(text, text, text, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.binding_open(text, text, text, boolean) TO gideon_worker;

-- Close serializes holder decisions on the registry row, then locks only
-- binding rows in document id order at each level. Unbind releases room.
CREATE OR REPLACE FUNCTION public.binding_close(p_kb_id text, p_doc_id text, p_guard text)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_level text[] := ARRAY[p_doc_id];
    v_released text[];
    v_binding record;
    v_id text;
    v_args jsonb;
    v_job_id bigint;
    v_answer text := 'absent';
    v_waiting jsonb;
    v_holder text;
    v_held boolean;
BEGIN
    IF p_kb_id IS NULL OR p_kb_id !~ '^(session:)?[A-Za-z0-9_-]{1,128}$' THEN
        RAISE EXCEPTION 'invalid tenant id';
    END IF;
    IF p_doc_id IS NULL OR p_doc_id !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'invalid document id';
    END IF;
    IF p_guard IS NOT NULL AND p_guard NOT IN ('learned', 'removing') THEN
        RAISE EXCEPTION 'invalid close guard';
    END IF;

    PERFORM 1 FROM public.kb_registry AS k WHERE k.kb_id = p_kb_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 'absent';
    END IF;

    -- Read the tenant's waiting unbinds once, as the open reads its binds.
    SELECT coalesce(jsonb_object_agg(j.args->>'doc_id', true), '{}'::jsonb) INTO v_waiting
    FROM public.procrastinate_jobs AS j
    WHERE j.status = 'todo' AND j.task_name = 'gideon.worker.tasks.unbind' AND j.args->>'doc_id' IS NOT NULL
        AND j.args = jsonb_build_object('kb_id', p_kb_id, 'doc_id', j.args->>'doc_id');

    WHILE cardinality(v_level) > 0 LOOP
        v_released := ARRAY[]::text[];
        FOR v_binding IN
            SELECT b.doc_id, b.state, b.learned FROM unnest(v_level) AS l(doc_id)
            JOIN public.kb_documents AS b ON b.kb_id = p_kb_id AND b.doc_id = l.doc_id
            WHERE b.doc_id = p_doc_id OR (NOT b.own AND b.state <> 'removing')
            ORDER BY b.doc_id FOR UPDATE OF b
        LOOP
            v_id := v_binding.doc_id;
            IF v_id = p_doc_id THEN
                IF (p_guard = 'learned' AND NOT v_binding.learned)
                    OR (p_guard = 'removing' AND v_binding.state <> 'removing') THEN
                    RETURN 'changed';
                END IF;
                UPDATE public.kb_documents AS b SET own = false, learned = false
                WHERE b.kb_id = p_kb_id AND b.doc_id = v_id;
            END IF;

            -- Read the holders container by container, each by its key: one
            -- join's plan, from a large tenant's stale estimates, scans the tenant.
            v_held := false;
            IF v_binding.state <> 'removing' THEN
                FOR v_holder IN
                    SELECT m.container FROM public.document_members AS m
                    WHERE m.member = v_id AND m.container <> v_id
                LOOP
                    SELECT EXISTS (
                        SELECT 1 FROM public.kb_documents AS h
                        WHERE h.kb_id = p_kb_id AND h.doc_id = v_holder AND h.state <> 'removing'
                    ) AND EXISTS (
                        SELECT 1 FROM public.documents AS d WHERE d.doc_id = v_holder AND d.status = 'ready'
                    ) INTO v_held;
                    EXIT WHEN v_held;
                END LOOP;
            END IF;
            IF v_held THEN
                IF v_id = p_doc_id THEN
                    RETURN 'held';
                END IF;
                CONTINUE;
            END IF;

            UPDATE public.kb_documents AS b SET state = 'removing', indexed_at = NULL
            WHERE b.kb_id = p_kb_id AND b.doc_id = v_id;
            v_answer := 'removing';
            v_released := array_append(v_released, v_id);

            v_args := jsonb_build_object('kb_id', p_kb_id, 'doc_id', v_id);
            IF NOT (v_waiting ? v_id) THEN
                v_job_id := (public.procrastinate_defer_jobs_v1(ARRAY[
                    ROW('binding', 'gideon.worker.tasks.unbind', 1, v_id, NULL, v_args, NULL)
                ]::public.procrastinate_job_to_defer_v1[]))[1];
                IF v_job_id IS NULL THEN
                    RAISE EXCEPTION 'unbinding defer refused';
                END IF;
            END IF;
        END LOOP;

        -- A member skipped for another holder must be reconsidered when
        -- that holder leaves. Only removing rows are finished with.
        v_level := ARRAY(
            SELECT DISTINCT m.member FROM unnest(v_released) AS r(doc_id)
            JOIN public.document_members AS m ON m.container = r.doc_id
            JOIN public.documents AS d ON d.doc_id = m.container AND d.status = 'ready'
            WHERE m.member <> p_doc_id
            ORDER BY m.member
        );
    END LOOP;
    RETURN v_answer;
END;
$function$;

ALTER FUNCTION public.binding_close(text, text, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.binding_close(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.binding_close(text, text, text) TO gideon_worker;

CREATE OR REPLACE FUNCTION public.binding_close(p_kb_id text, p_doc_id text)
RETURNS text
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    SELECT public.binding_close(p_kb_id, p_doc_id, NULL);
$function$;

ALTER FUNCTION public.binding_close(text, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.binding_close(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.binding_close(text, text) TO gideon_worker;
