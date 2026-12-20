-- A matter document belongs to an upload attempt and its one queued job.
-- The schema owns the hook's write path and the job's guarded transitions.
-- This migration is forward-only; existing corpus rows retain their source.

ALTER TABLE documents
    ALTER COLUMN source DROP NOT NULL,
    ALTER COLUMN source_snapshot DROP NOT NULL,
    ADD CONSTRAINT documents_matter_source_check CHECK (
        (profile = 'matter' AND source IS NULL AND source_snapshot IS NULL) OR
        (profile <> 'matter' AND source IS NOT NULL AND source_snapshot IS NOT NULL)
    ),
    DROP CONSTRAINT documents_failure_reason_check,
    ADD CONSTRAINT documents_failure_reason_check CHECK (failure_reason IN (
        'no-text', 'unparseable', 'empty', 'illegible', 'interrupted',
        'deadline', 'undecodable'
    )),
    ADD COLUMN deadline_at timestamptz,
    ADD COLUMN job_id bigint,
    ADD CONSTRAINT documents_matter_attempt_check CHECK (
        profile = 'matter' OR (deadline_at IS NULL AND job_id IS NULL)
    );

-- Keep the partition functions' schema order, placing pg_temp explicitly last
-- because the queue's invoker function and its triggers use unqualified names.
CREATE FUNCTION upload_open(p_sha256 text, p_deadline_seconds integer)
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
           v_document.failure_reason NOT IN ('deadline', 'interrupted') THEN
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

CREATE FUNCTION upload_state(p_doc_id text)
RETURNS TABLE (
    status text, failure_reason text, canonical_text_sha256 text, checked_at timestamptz
)
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    SELECT d.status, d.failure_reason, d.canonical_text_sha256, clock_timestamp()
    FROM public.documents AS d
    WHERE d.doc_id = p_doc_id AND d.profile = 'matter';
$function$;

CREATE FUNCTION upload_expire(p_doc_id text)
RETURNS TABLE (
    status text, failure_reason text, canonical_text_sha256 text, checked_at timestamptz
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_document public.documents%ROWTYPE;
    v_now timestamptz;
BEGIN
    SELECT d.* INTO v_document FROM public.documents AS d
    WHERE d.doc_id = p_doc_id AND d.profile = 'matter'
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN;
    END IF;

    v_now := clock_timestamp();
    IF v_document.status = 'processing' AND v_document.deadline_at <= v_now THEN
        UPDATE public.documents AS d
        SET status = 'failed', failure_reason = 'deadline', ingested_at = v_now
        WHERE d.doc_id = p_doc_id
        RETURNING d.* INTO v_document;
    END IF;
    RETURN QUERY SELECT v_document.status, v_document.failure_reason,
        v_document.canonical_text_sha256, v_now;
END;
$function$;

CREATE FUNCTION upload_start(p_doc_id text, p_job_id bigint)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_document public.documents%ROWTYPE;
    v_now timestamptz;
    v_reason text;
BEGIN
    SELECT d.* INTO v_document FROM public.documents AS d
    WHERE d.doc_id = p_doc_id AND d.profile = 'matter'
        AND d.status = 'processing' AND d.job_id = p_job_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 'skip';
    END IF;

    v_now := clock_timestamp();
    v_reason := CASE
        WHEN v_document.deadline_at <= v_now THEN 'deadline'
        WHEN v_document.attempts >= 2 THEN 'interrupted'
    END;
    IF v_reason IS NOT NULL THEN
        UPDATE public.documents AS d
        SET status = 'failed', failure_reason = v_reason, ingested_at = v_now
        WHERE d.doc_id = p_doc_id;
        RETURN 'closed';
    END IF;

    UPDATE public.documents AS d SET attempts = d.attempts + 1
    WHERE d.doc_id = p_doc_id;
    RETURN 'run';
END;
$function$;

CREATE FUNCTION upload_finish_ready(
    p_doc_id text, p_job_id bigint, p_sha256 text, p_canonical_text_sha256 text,
    p_at timestamptz
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_deadline_at timestamptz;
BEGIN
    SELECT d.deadline_at INTO v_deadline_at FROM public.documents AS d
    WHERE d.doc_id = p_doc_id AND d.profile = 'matter'
        AND d.status = 'processing' AND d.job_id = p_job_id
    FOR UPDATE;
    IF NOT FOUND OR v_deadline_at IS NULL OR v_deadline_at <= clock_timestamp() THEN
        RAISE EXCEPTION 'upload finish refused';
    END IF;

    -- The caller's child rows follow this update in the same transaction.
    -- Expire takes the same lock and observes the committed result.
    UPDATE public.documents AS d
    SET status = 'ready', sha256 = p_sha256,
        canonical_text_sha256 = p_canonical_text_sha256,
        ingested_at = p_at, anchored_at = p_at
    WHERE d.doc_id = p_doc_id;
END;
$function$;

CREATE FUNCTION upload_finish_failed(
    p_doc_id text, p_job_id bigint, p_reason text, p_sha256 text
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_deadline_at timestamptz;
    v_now timestamptz;
BEGIN
    SELECT d.deadline_at INTO v_deadline_at FROM public.documents AS d
    WHERE d.doc_id = p_doc_id AND d.profile = 'matter'
        AND d.status = 'processing' AND d.job_id = p_job_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN false;
    END IF;

    v_now := clock_timestamp();
    UPDATE public.documents AS d
    SET status = 'failed', sha256 = p_sha256, ingested_at = v_now,
        failure_reason = CASE WHEN v_deadline_at <= v_now THEN 'deadline' ELSE p_reason END
    WHERE d.doc_id = p_doc_id;
    RETURN true;
END;
$function$;

ALTER FUNCTION upload_open(text, integer) OWNER TO gideon;
ALTER FUNCTION upload_state(text) OWNER TO gideon;
ALTER FUNCTION upload_expire(text) OWNER TO gideon;
ALTER FUNCTION upload_start(text, bigint) OWNER TO gideon;
ALTER FUNCTION upload_finish_ready(text, bigint, text, text, timestamptz) OWNER TO gideon;
ALTER FUNCTION upload_finish_failed(text, bigint, text, text) OWNER TO gideon;

REVOKE ALL ON FUNCTION upload_open(text, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION upload_state(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION upload_expire(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION upload_start(text, bigint) FROM PUBLIC;
REVOKE ALL ON FUNCTION upload_finish_ready(text, bigint, text, text, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION upload_finish_failed(text, bigint, text, text) FROM PUBLIC;

GRANT USAGE ON SCHEMA public TO gideon_upload;
GRANT EXECUTE ON FUNCTION upload_open(text, integer) TO gideon_upload;
GRANT EXECUTE ON FUNCTION upload_state(text) TO gideon_upload;
GRANT EXECUTE ON FUNCTION upload_expire(text) TO gideon_upload, gideon_worker;
GRANT EXECUTE ON FUNCTION upload_start(text, bigint) TO gideon_worker;
GRANT EXECUTE ON FUNCTION upload_finish_ready(text, bigint, text, text, timestamptz) TO gideon_worker;
GRANT EXECUTE ON FUNCTION upload_finish_failed(text, bigint, text, text) TO gideon_worker;
