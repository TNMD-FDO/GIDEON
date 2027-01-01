-- Lock order: document row, room row through document_room_release, then the owed drop and its job.
-- Removal waits on no registry or binding row, so it follows the standing
-- registry, document, binding, room order.
-- The runner may see this migration again under a renumbered stem, so every
-- table and index is created only when absent and every function is replaced.

CREATE INDEX IF NOT EXISTS chunks_section_id_idx ON public.chunks (section_id);
CREATE INDEX IF NOT EXISTS citations_section_id_idx ON public.citations (section_id);
CREATE INDEX IF NOT EXISTS sections_parent_section_id_idx ON public.sections (parent_section_id)
    WHERE parent_section_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS documents_superseded_by_idx ON public.documents (superseded_by)
    WHERE superseded_by IS NOT NULL;

-- The row outlives the document so a repair can still find a deleted point's ledger key.
CREATE TABLE IF NOT EXISTS document_home_drops (
    doc_id text PRIMARY KEY CHECK (doc_id ~ '^[0-9a-f]{64}$'),
    drop_id uuid NOT NULL,
    -- The array's text form quotes empty or delimited elements, so only whole hashes pass.
    content_hashes text[] NOT NULL CHECK (content_hashes::text ~ '^[{]([0-9a-f]{64}(,[0-9a-f]{64})*)?[}]$'),
    removed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

ALTER TABLE document_home_drops OWNER TO gideon;
REVOKE ALL ON TABLE public.document_home_drops FROM PUBLIC;

CREATE OR REPLACE FUNCTION public.document_candidates()
RETURNS TABLE (doc_id text, status text, is_member boolean, file_ids text[])
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    SELECT d.doc_id, d.status,
           EXISTS (SELECT 1 FROM public.document_members AS m WHERE m.member = d.doc_id),
           ARRAY(SELECT f.file_id FROM public.owui_files AS f
                 WHERE f.doc_id = d.doc_id ORDER BY f.file_id)
    FROM public.documents AS d
    WHERE d.profile = 'matter' AND d.status <> 'processing'
      AND NOT EXISTS (SELECT 1 FROM public.kb_documents AS k WHERE k.doc_id = d.doc_id)
    ORDER BY d.doc_id;
$function$;

CREATE OR REPLACE FUNCTION public.document_remove(
    p_doc_id text, p_gone_file_ids text[], p_run_id uuid, p_release text
) RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_status text;
    v_chunks bigint;
    v_anchors bigint;
    v_sections bigint;
    v_members bigint;
    v_hashes text[];
    v_drop_id uuid;
    v_job_id bigint;
BEGIN
    IF p_doc_id IS NULL OR p_doc_id !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'invalid document id';
    END IF;
    IF p_gone_file_ids IS NULL OR array_ndims(p_gone_file_ids) > 1 OR EXISTS (
        SELECT 1 FROM unnest(p_gone_file_ids) AS files(file_id)
        WHERE file_id IS NULL OR file_id !~ '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
    ) OR cardinality(p_gone_file_ids) <> (
        SELECT count(DISTINCT file_id) FROM unnest(p_gone_file_ids) AS files(file_id)
    ) THEN
        RAISE EXCEPTION 'invalid gone file ids';
    END IF;
    IF p_run_id IS NULL THEN
        RAISE EXCEPTION 'invalid run id';
    END IF;
    IF p_release IS NULL OR p_release !~ '^(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)(-[0-9A-Za-z-]+([.][0-9A-Za-z-]+)*)?$' THEN
        RAISE EXCEPTION 'invalid release';
    END IF;

    SELECT status INTO v_status FROM public.documents
    WHERE doc_id = p_doc_id AND profile = 'matter' FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 'absent';
    ELSIF v_status = 'processing' THEN
        RETURN 'processing';
    ELSIF EXISTS (SELECT 1 FROM public.kb_documents WHERE doc_id = p_doc_id) THEN
        RETURN 'bound';
    ELSIF EXISTS (SELECT 1 FROM public.document_members WHERE member = p_doc_id) THEN
        RETURN 'member';
    ELSIF EXISTS (SELECT 1 FROM public.documents WHERE superseded_by = p_doc_id AND doc_id <> p_doc_id) THEN
        RETURN 'superseded';
    ELSIF EXISTS (
        SELECT 1 FROM public.owui_files
        WHERE doc_id = p_doc_id AND file_id <> ALL (p_gone_file_ids)
    ) THEN
        RETURN 'held';
    END IF;

    SELECT ARRAY(SELECT DISTINCT content_hash FROM public.chunks
                 WHERE doc_id = p_doc_id ORDER BY content_hash) INTO v_hashes;
    DELETE FROM public.chunks WHERE doc_id = p_doc_id;
    GET DIAGNOSTICS v_chunks = ROW_COUNT;
    DELETE FROM public.anchors WHERE doc_id = p_doc_id;
    GET DIAGNOSTICS v_anchors = ROW_COUNT;
    DELETE FROM public.sections WHERE doc_id = p_doc_id;
    GET DIAGNOSTICS v_sections = ROW_COUNT;
    DELETE FROM public.document_members WHERE container = p_doc_id;
    GET DIAGNOSTICS v_members = ROW_COUNT;
    DELETE FROM public.documents WHERE doc_id = p_doc_id AND profile = 'matter';

    -- A re-upload can fail before writing any chunks, so preserve the earlier removal's hashes.
    INSERT INTO public.document_home_drops AS owed (doc_id, drop_id, content_hashes)
    VALUES (p_doc_id, gen_random_uuid(), v_hashes)
    ON CONFLICT (doc_id) DO UPDATE
    SET drop_id = EXCLUDED.drop_id, removed_at = EXCLUDED.removed_at,
        content_hashes = ARRAY(
            SELECT DISTINCT digest FROM unnest(owed.content_hashes || EXCLUDED.content_hashes) AS h(digest)
            ORDER BY digest
        )
    RETURNING drop_id INTO v_drop_id;

    v_job_id := (public.procrastinate_defer_jobs_v1(ARRAY[
        ROW('binding', 'gideon.worker.tasks.drop_homes', 1, p_doc_id, NULL,
            jsonb_build_object('doc_id', p_doc_id, 'drop_id', v_drop_id::text), NULL)
    ]::public.procrastinate_job_to_defer_v1[]))[1];
    IF v_job_id IS NULL THEN
        RAISE EXCEPTION 'home drop defer refused';
    END IF;

    PERFORM public.audit_log_ensure_partition(now());
    INSERT INTO public.audit_log (run_id, kind, release, detail)
    VALUES (p_run_id, 'document_removed', p_release,
            jsonb_build_object('doc_id', p_doc_id, 'gone_file_ids', p_gone_file_ids,
                               'chunks', v_chunks, 'anchors', v_anchors,
                               'sections', v_sections, 'member_links', v_members));
    RETURN 'removed';
END;
$function$;

CREATE OR REPLACE FUNCTION public.document_drops_ask()
RETURNS TABLE (waiting bigint, asked bigint)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_owed public.procrastinate_job_to_defer_v1[];
    v_retry public.procrastinate_job_to_defer_v1[];
    v_jobs bigint[];
BEGIN
    -- Take the locks in document order before reading the queue so concurrent
    -- asks see each other's defers. Only the two ids need to pass through the queue.
    v_owed := ARRAY(
        SELECT ROW('binding', 'gideon.worker.tasks.drop_homes', 1, v_drop.doc_id, NULL,
                   jsonb_build_object('doc_id', v_drop.doc_id, 'drop_id', v_drop.drop_id::text), NULL
               )::public.procrastinate_job_to_defer_v1
        FROM public.document_home_drops AS v_drop ORDER BY v_drop.doc_id FOR UPDATE
    );
    -- Check all current ids in one pass because finished jobs can outnumber the owed rows.
    v_retry := ARRAY(
        SELECT r FROM unnest(v_owed) AS r
        WHERE NOT EXISTS (
            SELECT 1 FROM public.procrastinate_jobs AS j
            WHERE j.status IN ('todo', 'doing') AND j.task_name = r.task_name AND j.args = r.args
        )
        ORDER BY r.lock
    );
    -- A drop that met an upload of the same bytes waits for it on purpose, or
    -- settles once it is ready, so its re-ask is no failed drop.
    asked := (
        SELECT count(*) FROM unnest(v_retry) AS r
        WHERE NOT EXISTS (
            SELECT 1 FROM public.documents AS d
            WHERE d.doc_id = r.lock AND d.profile = 'matter' AND d.status IN ('processing', 'ready')
        )
    );
    waiting := cardinality(v_owed) - asked;
    IF cardinality(v_retry) > 0 THEN
        v_jobs := public.procrastinate_defer_jobs_v1(v_retry);
        IF coalesce(cardinality(v_jobs), 0) <> cardinality(v_retry) OR array_position(v_jobs, NULL) IS NOT NULL THEN
            RAISE EXCEPTION 'home drop defer refused';
        END IF;
    END IF;
    RETURN NEXT;
END;
$function$;

CREATE OR REPLACE FUNCTION public.document_drop_read(p_doc_id text, p_drop_id uuid)
RETURNS SETOF text
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    -- An upload interrupted before its chunks can still have points. A single null
    -- keeps that empty set distinct from a stale job, which gets no row at all.
    SELECT h.digest FROM public.document_home_drops AS d
    LEFT JOIN LATERAL unnest(d.content_hashes) AS h(digest) ON true
    WHERE d.doc_id = p_doc_id AND d.drop_id = p_drop_id
    ORDER BY h.digest;
$function$;

CREATE OR REPLACE FUNCTION public.document_drop_settle(p_doc_id text, p_drop_id uuid)
RETURNS text
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    WITH settled AS (
        DELETE FROM public.document_home_drops WHERE doc_id = p_doc_id AND drop_id = p_drop_id RETURNING 1
    )
    SELECT CASE WHEN EXISTS (SELECT FROM settled) THEN 'settled' ELSE 'absent' END;
$function$;

ALTER FUNCTION public.document_candidates() OWNER TO gideon;
ALTER FUNCTION public.document_remove(text, text[], uuid, text) OWNER TO gideon;
ALTER FUNCTION public.document_drops_ask() OWNER TO gideon;
ALTER FUNCTION public.document_drop_read(text, uuid) OWNER TO gideon;
ALTER FUNCTION public.document_drop_settle(text, uuid) OWNER TO gideon;

REVOKE ALL ON FUNCTION public.document_candidates() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.document_remove(text, text[], uuid, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.document_drops_ask() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.document_drop_read(text, uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.document_drop_settle(text, uuid) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.document_drop_read(text, uuid) TO gideon_worker;
GRANT EXECUTE ON FUNCTION public.document_drop_settle(text, uuid) TO gideon_worker;

DO $retention$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'gideon_retention') THEN
        GRANT EXECUTE ON FUNCTION public.document_candidates() TO gideon_retention;
        GRANT EXECUTE ON FUNCTION public.document_remove(text, text[], uuid, text) TO gideon_retention;
        GRANT EXECUTE ON FUNCTION public.document_drops_ask() TO gideon_retention;
    END IF;
END;
$retention$;

-- Removal can win after the file lookup, so keep the session file for the next turn.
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
                IF SQLERRM = 'binding document unavailable' THEN
                    doc_id := NULL;
                    state := 'unrecorded';
                ELSIF SQLERRM = 'binding room unread' THEN
                    state := 'unread';
                ELSE
                    RAISE;
                END IF;
        END;
    ELSE
        state := 'failed';
    END IF;
    RETURN NEXT;
END;
$function$;

ALTER FUNCTION public.session_bind(text, text, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.session_bind(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.session_bind(text, text, text) TO gideon_upload;
