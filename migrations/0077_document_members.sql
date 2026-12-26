-- Lock order: container row, member row, then the room row.
-- A container holds its row through each link write so expiry cannot split the attempt.
-- The runner may see this migration again under a renumbered stem.

ALTER TABLE documents
    DROP CONSTRAINT IF EXISTS documents_failure_reason_check,
    ADD CONSTRAINT documents_failure_reason_check CHECK (failure_reason IN (
        'no-text', 'unparseable', 'empty', 'illegible', 'interrupted',
        'deadline', 'undecodable', 'memory', 'cpu', 'wall', 'written',
        'scratch', 'processes', 'pages', 'nesting', 'media', 'case-file',
        'database', 'disk-image', 'program', 'encrypted', 'zeros', 'unlisted',
        'room', 'damaged', 'split', 'members'
    ));

CREATE TABLE IF NOT EXISTS document_members (
    container text NOT NULL REFERENCES public.documents(doc_id),
    position integer NOT NULL CHECK (position >= 0),
    member text REFERENCES public.documents(doc_id),
    reason text CHECK (reason IN (
        'media', 'case-file', 'database', 'disk-image', 'program', 'encrypted',
        'empty', 'zeros', 'unlisted', 'path', 'ratio', 'too-large', 'damaged',
        'unsupported', 'nesting', 'room'
    )),
    path_start integer,
    path_end integer,
    PRIMARY KEY (container, position),
    CHECK ((member IS NULL) <> (reason IS NULL))
);

CREATE INDEX IF NOT EXISTS document_members_member_idx ON public.document_members (member);
GRANT SELECT ON TABLE public.document_members TO gideon_worker;

ALTER TABLE documents
    ADD COLUMN IF NOT EXISTS manifest_sha256 text CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$');

CREATE OR REPLACE FUNCTION public.member_put(
    p_container text, p_job_id bigint, p_position integer, p_sha256 text, p_reason text, p_depth integer
)
RETURNS TABLE (
    doc_id text, state text, failure_reason text, canonical_text_sha256 text,
    deadline_at timestamptz
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_deadline timestamptz;
    v_doc_id text;
    v_document public.documents%ROWTYPE;
    v_exists boolean;
    v_room public.search_room%ROWTYPE;
    v_job_id bigint;
    v_reason text := p_reason;
BEGIN
    SELECT d.deadline_at INTO v_deadline FROM public.documents AS d
    WHERE d.doc_id = p_container AND d.profile = 'matter'
        AND d.status = 'processing' AND d.job_id = p_job_id
    FOR UPDATE;
    IF NOT FOUND THEN
        state := 'skip';
        RETURN NEXT;
        RETURN;
    END IF;

    IF (p_sha256 IS NULL) = (p_reason IS NULL) THEN
        RAISE EXCEPTION 'expected one member hash or reason';
    END IF;
    IF p_reason IS NOT NULL THEN
        state := 'failed';
        failure_reason := p_reason;
    ELSE
        IF p_sha256 !~ '^[0-9a-f]{64}$' OR p_depth IS NULL OR p_depth < 1 THEN
            RAISE EXCEPTION 'invalid member hash or depth';
        END IF;
        v_doc_id := encode(sha256(convert_to(E'matter\n' || p_sha256, 'UTF8')), 'hex');
        -- A concurrent upload can win the insert, so lock and check its row on conflict.
        LOOP
            SELECT d.* INTO v_document FROM public.documents AS d
            WHERE d.doc_id = v_doc_id FOR UPDATE;
            v_exists := FOUND;
            IF v_exists THEN
                IF v_document.profile <> 'matter' OR v_document.status = 'withdrawn' THEN
                    RAISE EXCEPTION 'upload document unavailable';
                END IF;
                IF v_document.status <> 'failed' OR
                   v_document.failure_reason NOT IN (
                       'deadline', 'interrupted', 'media', 'case-file', 'database',
                       'disk-image', 'program', 'encrypted', 'unlisted', 'room', 'damaged'
                   ) THEN
                    state := v_document.status;
                    failure_reason := v_document.failure_reason;
                    canonical_text_sha256 := v_document.canonical_text_sha256;
                    IF state = 'processing' THEN
                        deadline_at := v_document.deadline_at;
                    END IF;
                    EXIT;
                END IF;
            END IF;

            SELECT r.* INTO v_room FROM public.search_room AS r WHERE r.id = 1;
            IF v_room.valid_until > clock_timestamp() AND public.room_left(v_room) <= 0 THEN
                v_doc_id := NULL;
                state := 'failed';
                failure_reason := 'room';
                v_reason := 'room';
                EXIT;
            END IF;

            IF NOT v_exists THEN
                INSERT INTO public.documents (doc_id, profile, status, attempts, begun_at)
                VALUES (v_doc_id, 'matter', 'processing', 0, clock_timestamp())
                ON CONFLICT ON CONSTRAINT documents_pkey DO NOTHING;
                CONTINUE WHEN NOT FOUND;
            END IF;

            v_job_id := (public.procrastinate_defer_jobs_v1(ARRAY[
                ROW('upload', 'gideon.worker.tasks.upload', 1, v_doc_id, NULL,
                    jsonb_build_object('doc_id', v_doc_id, 'sha256', p_sha256, 'depth', p_depth), NULL)
            ]::public.procrastinate_job_to_defer_v1[]))[1];
            IF v_job_id IS NULL THEN
                RAISE EXCEPTION 'upload defer refused';
            END IF;
            UPDATE public.documents AS d
            SET status = 'processing', attempts = 0, begun_at = clock_timestamp(),
                sha256 = NULL, canonical_text_sha256 = NULL, failure_reason = NULL,
                ingested_at = NULL, job_id = v_job_id, deadline_at = v_deadline
            WHERE d.doc_id = v_doc_id;
            state := 'opened';
            deadline_at := v_deadline;
            EXIT;
        END LOOP;
    END IF;

    INSERT INTO public.document_members (container, position, member, reason)
    VALUES (p_container, p_position, v_doc_id, v_reason)
    ON CONFLICT (container, position) DO UPDATE
    SET member = EXCLUDED.member, reason = EXCLUDED.reason, path_start = NULL, path_end = NULL;
    doc_id := v_doc_id;
    RETURN NEXT;
END;
$function$;

CREATE OR REPLACE FUNCTION public.member_seal(
    p_container text, p_job_id bigint, p_count integer, p_manifest_sha256 text, p_sha256 text
)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_args jsonb;
    v_job_id bigint;
BEGIN
    PERFORM 1 FROM public.documents AS d
    WHERE d.doc_id = p_container AND d.profile = 'matter'
        AND d.status = 'processing' AND d.job_id = p_job_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 'skip';
    END IF;

    IF p_manifest_sha256 IS NULL OR p_sha256 IS NULL OR p_sha256 !~ '^[0-9a-f]{64}$'
       OR encode(sha256(convert_to(E'matter\n' || p_sha256, 'UTF8')), 'hex') <> p_container THEN
        RAISE EXCEPTION 'invalid container or manifest hash';
    END IF;
    -- Positions are unique and nonnegative, so a full prefix has exactly this count.
    IF p_count IS NULL OR p_count < 0 OR (
        SELECT count(*) FROM public.document_members AS m
        WHERE m.container = p_container AND m.position < p_count
    ) <> p_count THEN
        RAISE EXCEPTION 'incomplete member links';
    END IF;
    DELETE FROM public.document_members AS m
    WHERE m.container = p_container AND m.position >= p_count;
    UPDATE public.documents AS d SET manifest_sha256 = p_manifest_sha256
    WHERE d.doc_id = p_container;

    v_args := jsonb_build_object('doc_id', p_container, 'sha256', p_sha256, 'attempt', p_job_id);
    IF NOT EXISTS (
        SELECT 1 FROM public.procrastinate_jobs AS j
        WHERE j.status = 'todo' AND j.task_name = 'gideon.worker.tasks.upload'
            AND j.args @> jsonb_build_object('doc_id', p_container, 'attempt', p_job_id)
    ) THEN
        v_job_id := (public.procrastinate_defer_jobs_v1(ARRAY[
            ROW('upload', 'gideon.worker.tasks.upload', 1, p_container, NULL, v_args, NULL)
        ]::public.procrastinate_job_to_defer_v1[]))[1];
        IF v_job_id IS NULL THEN
            RAISE EXCEPTION 'upload defer refused';
        END IF;
    END IF;
    RETURN 'sealed';
END;
$function$;

CREATE OR REPLACE FUNCTION public.member_close_start(
    p_container text, p_job_id bigint, p_sha256 text, p_wait_seconds integer
)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_deadline timestamptz;
    v_wait boolean;
    v_reason text;
    v_job_id bigint;
BEGIN
    SELECT d.deadline_at INTO v_deadline FROM public.documents AS d
    WHERE d.doc_id = p_container AND d.profile = 'matter'
        AND d.status = 'processing' AND d.job_id = p_job_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 'skip';
    END IF;

    IF p_sha256 IS NULL OR p_sha256 !~ '^[0-9a-f]{64}$'
       OR encode(sha256(convert_to(E'matter\n' || p_sha256, 'UTF8')), 'hex') <> p_container THEN
        RAISE EXCEPTION 'invalid container hash';
    END IF;
    IF v_deadline <= clock_timestamp() THEN
        v_reason := 'deadline';
    ELSE
        -- Read waiting and transient outcomes together so no two readings can disagree.
        SELECT bool_or(d.status = 'processing'),
            CASE
                WHEN bool_or(m.reason = 'room' OR (d.status = 'failed' AND d.failure_reason = 'room')) THEN 'room'
                WHEN bool_or(d.status = 'failed' AND d.failure_reason = 'deadline') THEN 'deadline'
                WHEN bool_or(d.status = 'failed' AND d.failure_reason = 'interrupted') THEN 'interrupted'
            END
        INTO v_wait, v_reason
        FROM public.document_members AS m
        LEFT JOIN public.documents AS d ON d.doc_id = m.member
        WHERE m.container = p_container;
        IF v_wait THEN
            IF p_wait_seconds IS NULL OR p_wait_seconds <= 0 THEN
                RAISE EXCEPTION 'invalid container wait';
            END IF;
            v_job_id := (public.procrastinate_defer_jobs_v1(ARRAY[
                ROW('upload', 'gideon.worker.tasks.upload', 1, p_container, NULL,
                    jsonb_build_object('doc_id', p_container, 'sha256', p_sha256, 'attempt', p_job_id),
                    clock_timestamp() + make_interval(secs => p_wait_seconds))
            ]::public.procrastinate_job_to_defer_v1[]))[1];
            IF v_job_id IS NULL THEN
                RAISE EXCEPTION 'upload defer refused';
            END IF;
            RETURN 'wait';
        END IF;
    END IF;
    IF v_reason IS NULL THEN
        RETURN 'run';
    END IF;
    IF NOT public.upload_finish_failed(p_container, p_job_id, v_reason, p_sha256) THEN
        RAISE EXCEPTION 'container close refused';
    END IF;
    RETURN v_reason;
END;
$function$;

CREATE OR REPLACE FUNCTION public.member_close_finish(
    p_container text, p_job_id bigint, p_starts integer[], p_ends integer[]
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_count integer;
BEGIN
    -- The ready update and settlement take this lock in the same transaction.
    PERFORM 1 FROM public.documents AS d
    WHERE d.doc_id = p_container AND d.profile = 'matter'
        AND d.status = 'ready' AND d.job_id = p_job_id AND d.manifest_sha256 IS NOT NULL
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'container finish refused';
    END IF;

    SELECT count(*) INTO v_count FROM public.document_members AS m WHERE m.container = p_container;
    IF cardinality(p_starts) IS DISTINCT FROM v_count OR cardinality(p_ends) IS DISTINCT FROM v_count THEN
        RAISE EXCEPTION 'member offset count mismatch';
    END IF;
    UPDATE public.document_members AS m
    SET path_start = offsets.first_char, path_end = offsets.last_char
    FROM unnest(p_starts, p_ends) WITH ORDINALITY AS offsets(first_char, last_char, ordinal)
    WHERE m.container = p_container AND m.position = offsets.ordinal - 1;
    UPDATE public.documents AS d SET manifest_sha256 = NULL WHERE d.doc_id = p_container;
END;
$function$;

ALTER FUNCTION public.member_put(text, bigint, integer, text, text, integer) OWNER TO gideon;
ALTER FUNCTION public.member_seal(text, bigint, integer, text, text) OWNER TO gideon;
ALTER FUNCTION public.member_close_start(text, bigint, text, integer) OWNER TO gideon;
ALTER FUNCTION public.member_close_finish(text, bigint, integer[], integer[]) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.member_put(text, bigint, integer, text, text, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.member_seal(text, bigint, integer, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.member_close_start(text, bigint, text, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.member_close_finish(text, bigint, integer[], integer[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.member_put(text, bigint, integer, text, text, integer) TO gideon_worker;
GRANT EXECUTE ON FUNCTION public.member_seal(text, bigint, integer, text, text) TO gideon_worker;
GRANT EXECUTE ON FUNCTION public.member_close_start(text, bigint, text, integer) TO gideon_worker;
GRANT EXECUTE ON FUNCTION public.member_close_finish(text, bigint, integer[], integer[]) TO gideon_worker;
