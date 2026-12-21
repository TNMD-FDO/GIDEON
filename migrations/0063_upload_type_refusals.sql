-- Record the type refusal that ended a parse on its document's row.
-- Preserve the existing failure reasons.

ALTER TABLE documents
    DROP CONSTRAINT documents_failure_reason_check,
    ADD CONSTRAINT documents_failure_reason_check CHECK (failure_reason IN (
        'no-text', 'unparseable', 'empty', 'illegible', 'interrupted',
        'deadline', 'undecodable', 'memory', 'cpu', 'wall', 'written',
        'scratch', 'processes', 'pages', 'nesting', 'media', 'case-file',
        'database', 'disk-image', 'program', 'encrypted', 'zeros', 'unlisted'
    ));

-- Reopen attempts for the type refusals checked again on a repeat upload.
CREATE OR REPLACE FUNCTION upload_open(p_sha256 text, p_deadline_seconds integer)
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
    INSERT INTO public.documents (doc_id, profile, status, attempts, begun_at)
    VALUES (v_doc_id, 'matter', 'processing', 0, clock_timestamp())
    ON CONFLICT ON CONSTRAINT documents_pkey DO NOTHING;

    IF NOT FOUND THEN
        SELECT d.* INTO v_document FROM public.documents AS d
        WHERE d.doc_id = v_doc_id AND d.profile = 'matter'
        FOR UPDATE;
        IF NOT FOUND OR v_document.status = 'withdrawn' THEN
            RAISE EXCEPTION 'upload document unavailable';
        END IF;
        IF v_document.status <> 'failed' OR
           v_document.failure_reason NOT IN (
               'deadline', 'interrupted', 'media', 'case-file', 'database',
               'disk-image', 'program', 'encrypted', 'unlisted'
           ) THEN
            RETURN QUERY SELECT v_doc_id, v_document.status, v_document.failure_reason,
                v_document.canonical_text_sha256,
                CASE WHEN v_document.status = 'processing' THEN v_document.deadline_at END;
            RETURN;
        END IF;
    END IF;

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

ALTER FUNCTION upload_open(text, integer) OWNER TO gideon;
REVOKE ALL ON FUNCTION upload_open(text, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION upload_open(text, integer) TO gideon_upload;
