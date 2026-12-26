-- A damaged PDF may be read again on re-upload. The runner can apply this
-- migration again under a new number, so replace each named check in full.
ALTER TABLE documents
    DROP CONSTRAINT IF EXISTS documents_failure_reason_check,
    ADD CONSTRAINT documents_failure_reason_check CHECK (failure_reason IN (
        'no-text', 'unparseable', 'empty', 'illegible', 'interrupted',
        'deadline', 'undecodable', 'memory', 'cpu', 'wall', 'written',
        'scratch', 'processes', 'pages', 'nesting', 'media', 'case-file',
        'database', 'disk-image', 'program', 'encrypted', 'zeros', 'unlisted',
        'room', 'damaged'
    ));

ALTER TABLE anchors
    DROP CONSTRAINT IF EXISTS anchors_pdf_page_attrs_check,
    ADD CONSTRAINT anchors_pdf_page_attrs_check CHECK (
        kind <> 'pdf_page' OR COALESCE(
            jsonb_typeof(attrs -> 'scheme') = 'string' AND
            jsonb_typeof(attrs -> 'class') = 'string', false
        )
    );

-- Keep the search-room guard and the attempt's row lock from 0067.
CREATE OR REPLACE FUNCTION public.upload_open(p_sha256 text, p_deadline_seconds integer)
RETURNS TABLE (
    doc_id text, state text, failure_reason text, canonical_text_sha256 text,
    deadline_at timestamptz
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_doc_id text;
    v_document public.documents%ROWTYPE;
    v_exists boolean;
    v_room public.search_room%ROWTYPE;
    v_now timestamptz;
    v_job_id bigint;
BEGIN
    IF p_sha256 IS NULL OR p_sha256 !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'invalid upload hash';
    END IF;
    IF p_deadline_seconds IS NULL OR p_deadline_seconds <= 0 THEN
        RAISE EXCEPTION 'invalid upload deadline';
    END IF;

    v_doc_id := encode(sha256(convert_to(E'matter\n' || p_sha256, 'UTF8')), 'hex');
    -- A concurrent insert can win after the lookup. Recheck that row before
    -- deciding whether this request opens another attempt.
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
                RETURN QUERY SELECT v_doc_id, v_document.status, v_document.failure_reason,
                    v_document.canonical_text_sha256,
                    CASE WHEN v_document.status = 'processing' THEN v_document.deadline_at END;
                RETURN;
            END IF;
        END IF;

        SELECT r.* INTO v_room FROM public.search_room AS r WHERE r.id = 1;
        IF v_room.valid_until > clock_timestamp() AND public.room_left(v_room) <= 0 THEN
            RETURN QUERY SELECT v_doc_id, 'failed'::text, 'room'::text,
                NULL::text, NULL::timestamptz;
            RETURN;
        END IF;

        EXIT WHEN v_exists;
        INSERT INTO public.documents (doc_id, profile, status, attempts, begun_at)
        VALUES (v_doc_id, 'matter', 'processing', 0, clock_timestamp())
        ON CONFLICT ON CONSTRAINT documents_pkey DO NOTHING;
        EXIT WHEN FOUND;
    END LOOP;

    -- The insert or the row lock decides which request opens the attempt.
    -- A new job and the reopened row commit together.
    v_now := clock_timestamp();
    v_job_id := (public.procrastinate_defer_jobs_v1(ARRAY[
        ROW('upload', 'gideon.worker.tasks.upload', 1, v_doc_id, NULL,
            jsonb_build_object('doc_id', v_doc_id, 'sha256', p_sha256), NULL)
    ]::public.procrastinate_job_to_defer_v1[]))[1];
    IF v_job_id IS NULL THEN
        RAISE EXCEPTION 'upload defer refused';
    END IF;
    UPDATE public.documents AS d
    SET status = 'processing', attempts = 0, begun_at = v_now,
        sha256 = NULL, canonical_text_sha256 = NULL, failure_reason = NULL,
        ingested_at = NULL, job_id = v_job_id,
        deadline_at = v_now + make_interval(secs => p_deadline_seconds)
    WHERE d.doc_id = v_doc_id
    RETURNING d.* INTO v_document;
    RETURN QUERY SELECT v_doc_id, 'opened'::text, v_document.failure_reason,
        v_document.canonical_text_sha256, v_document.deadline_at;
END;
$function$;

ALTER FUNCTION public.upload_open(text, integer) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.upload_open(text, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.upload_open(text, integer) TO gideon_upload;
