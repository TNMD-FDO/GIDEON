-- Search room holds a store reading and the room reserved by matter documents.
-- Lock order: tenant registry row, document row, binding row, room row last.
-- Each function and trigger takes the rows it needs in that order and takes
-- no further row locks after the room row. A new binding already holds its
-- parent document's row and holds no binding row when it locks the room.
-- The runner may see this migration again under a renumbered stem.

CREATE TABLE IF NOT EXISTS search_room (
    id smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    ceiling_chunks bigint CHECK (ceiling_chunks >= 0),
    margin_chunks bigint CHECK (margin_chunks >= 0 AND margin_chunks <= ceiling_chunks),
    matters_points bigint CHECK (matters_points >= 0),
    other_points bigint CHECK (other_points >= 0),
    read_at timestamptz,
    valid_until timestamptz,
    reserved_chunks bigint NOT NULL DEFAULT 0 CHECK (reserved_chunks >= 0)
);

INSERT INTO public.search_room (id) VALUES (1) ON CONFLICT (id) DO NOTHING;

CREATE OR REPLACE FUNCTION public.room_left(p_room public.search_room)
RETURNS bigint
LANGUAGE sql
IMMUTABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    SELECT CASE WHEN (p_room).read_at IS NOT NULL THEN
        (p_room).ceiling_chunks - (p_room).margin_chunks - (p_room).other_points
        - greatest((p_room).reserved_chunks, (p_room).matters_points)
    END;
$function$;

CREATE OR REPLACE FUNCTION public.room_read(
    p_ceiling_chunks bigint, p_margin_chunks bigint,
    p_matters_points bigint, p_other_points bigint, p_valid_seconds integer
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_read_at timestamptz := clock_timestamp();
BEGIN
    IF (p_ceiling_chunks >= 0 AND p_margin_chunks >= 0
        AND p_margin_chunks <= p_ceiling_chunks AND p_matters_points >= 0
        AND p_other_points >= 0 AND p_valid_seconds > 0) IS NOT TRUE THEN
        RAISE EXCEPTION 'invalid search room reading';
    END IF;

    UPDATE public.search_room
    SET ceiling_chunks = p_ceiling_chunks,
        margin_chunks = p_margin_chunks,
        matters_points = p_matters_points,
        other_points = p_other_points,
        read_at = v_read_at,
        valid_until = v_read_at + make_interval(secs => p_valid_seconds)
    WHERE id = 1;
END;
$function$;

ALTER FUNCTION public.room_left(public.search_room) OWNER TO gideon;
ALTER FUNCTION public.room_read(bigint, bigint, bigint, bigint, integer) OWNER TO gideon;

REVOKE ALL ON FUNCTION public.room_left(public.search_room) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.room_read(bigint, bigint, bigint, bigint, integer) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.room_read(bigint, bigint, bigint, bigint, integer) TO gideon_worker;
GRANT SELECT ON TABLE public.search_room TO gideon_worker;

ALTER TABLE documents
    ADD COLUMN IF NOT EXISTS room_chunks bigint,
    DROP CONSTRAINT IF EXISTS documents_room_chunks_check,
    ADD CONSTRAINT documents_room_chunks_check CHECK (
        room_chunks IS NULL OR (
            profile = 'matter' AND status IN ('processing', 'ready') AND room_chunks >= 0
        )
    ),
    DROP CONSTRAINT IF EXISTS documents_failure_reason_check,
    ADD CONSTRAINT documents_failure_reason_check CHECK (failure_reason IN (
        'no-text', 'unparseable', 'empty', 'illegible', 'interrupted',
        'deadline', 'undecodable', 'memory', 'cpu', 'wall', 'written',
        'scratch', 'processes', 'pages', 'nesting', 'media', 'case-file',
        'database', 'disk-image', 'program', 'encrypted', 'zeros', 'unlisted',
        'room'
    ));

CREATE OR REPLACE FUNCTION public.upload_reserve(p_doc_id text, p_job_id bigint, p_chunks bigint)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_previous bigint;
    v_room public.search_room%ROWTYPE;
    v_left bigint;
    v_copies bigint;
    v_delta bigint;
BEGIN
    SELECT d.room_chunks INTO v_previous FROM public.documents AS d
    WHERE d.doc_id = p_doc_id AND d.profile = 'matter'
        AND d.status = 'processing' AND d.job_id = p_job_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 'skip';
    END IF;
    IF p_chunks IS NULL OR p_chunks < 0 THEN
        RAISE EXCEPTION 'invalid upload chunk count';
    END IF;

    SELECT r.* INTO v_room FROM public.search_room AS r WHERE r.id = 1 FOR UPDATE;
    IF NOT FOUND OR v_room.valid_until IS NULL OR v_room.valid_until <= clock_timestamp() THEN
        RETURN 'unread';
    END IF;
    v_left := public.room_left(v_room);
    IF v_left IS NULL THEN
        RETURN 'unread';
    END IF;

    SELECT greatest(1, count(*)) INTO v_copies
    FROM public.kb_documents AS b WHERE b.doc_id = p_doc_id;
    v_delta := (p_chunks - coalesce(v_previous, 0)) * v_copies;
    IF v_delta > 0 AND v_delta > v_left THEN
        RETURN 'room';
    END IF;

    UPDATE public.documents AS d SET room_chunks = p_chunks
    WHERE d.doc_id = p_doc_id AND d.room_chunks IS DISTINCT FROM p_chunks;
    UPDATE public.search_room AS r SET reserved_chunks = r.reserved_chunks + v_delta
    WHERE r.id = 1 AND v_delta <> 0;
    RETURN 'reserved';
END;
$function$;

CREATE OR REPLACE FUNCTION public.upload_settle(p_doc_id text, p_job_id bigint)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_chunks bigint;
BEGIN
    SELECT d.room_chunks INTO v_chunks FROM public.documents AS d
    WHERE d.doc_id = p_doc_id AND d.profile = 'matter'
        AND d.status = 'ready' AND d.job_id = p_job_id
    FOR UPDATE;
    IF NOT FOUND OR v_chunks IS DISTINCT FROM (
        SELECT count(*) FROM public.chunks AS c WHERE c.doc_id = p_doc_id
    ) THEN
        RAISE EXCEPTION 'upload settlement refused';
    END IF;
END;
$function$;

CREATE OR REPLACE FUNCTION public.upload_finish_ready(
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
        AND d.room_chunks IS NOT NULL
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
                   'disk-image', 'program', 'encrypted', 'unlisted', 'room'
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

ALTER FUNCTION public.upload_reserve(text, bigint, bigint) OWNER TO gideon;
ALTER FUNCTION public.upload_settle(text, bigint) OWNER TO gideon;
ALTER FUNCTION public.upload_finish_ready(text, bigint, text, text, timestamptz) OWNER TO gideon;
ALTER FUNCTION public.upload_open(text, integer) OWNER TO gideon;

REVOKE ALL ON FUNCTION public.upload_reserve(text, bigint, bigint) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.upload_settle(text, bigint) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.upload_finish_ready(text, bigint, text, text, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.upload_open(text, integer) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.upload_reserve(text, bigint, bigint) TO gideon_worker;
GRANT EXECUTE ON FUNCTION public.upload_settle(text, bigint) TO gideon_worker;
GRANT EXECUTE ON FUNCTION public.upload_finish_ready(text, bigint, text, text, timestamptz) TO gideon_worker;
GRANT EXECUTE ON FUNCTION public.upload_open(text, integer) TO gideon_upload;

-- Rebuild the recorded holdings, including any reservations already made.
UPDATE public.documents AS d
SET room_chunks = (SELECT count(*) FROM public.chunks AS c WHERE c.doc_id = d.doc_id)
WHERE d.profile = 'matter' AND d.status = 'ready';

UPDATE public.search_room AS r
SET reserved_chunks = coalesce((
    SELECT sum(d.room_chunks * greatest(1, (
        SELECT count(*) FROM public.kb_documents AS b WHERE b.doc_id = d.doc_id
    )))
    FROM public.documents AS d WHERE d.room_chunks IS NOT NULL
), 0)
WHERE r.id = 1;

CREATE OR REPLACE FUNCTION public.binding_open(p_kb_id text, p_doc_id text, p_added_by text)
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

            INSERT INTO public.kb_documents (kb_id, doc_id, added_by, state)
            VALUES (p_kb_id, p_doc_id, p_added_by, 'pending')
            RETURNING state INTO v_state;
        END IF;
    EXCEPTION
        WHEN SQLSTATE 'PGR01' THEN
            RETURN 'room';
    END;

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

ALTER FUNCTION public.binding_open(text, text, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.binding_open(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.binding_open(text, text, text) TO gideon_worker;

CREATE OR REPLACE FUNCTION public.document_room_release()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_copies bigint;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF NOT (
            (OLD.status IN ('processing', 'ready') AND NEW.status NOT IN ('processing', 'ready'))
            OR (OLD.status = 'failed' AND NEW.status = 'processing')
        ) THEN
            RETURN NEW;
        END IF;
        NEW.room_chunks := NULL;
    END IF;

    IF OLD.room_chunks IS NOT NULL THEN
        IF TG_OP = 'DELETE' THEN
            -- Own the binding keys before the room lock, since the document's
            -- foreign key check can otherwise wait on a finishing unbind.
            PERFORM 1 FROM public.kb_documents AS b WHERE b.doc_id = OLD.doc_id FOR KEY SHARE;
        END IF;
        -- The document row is already locked; count bindings after the room
        -- lock so a concurrent unbind's release cannot be counted twice.
        PERFORM 1 FROM public.search_room AS r WHERE r.id = 1 FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'search room unavailable';
        END IF;
        SELECT greatest(1, count(*)) INTO v_copies
        FROM public.kb_documents AS b WHERE b.doc_id = OLD.doc_id;
        UPDATE public.search_room AS r
        SET reserved_chunks = r.reserved_chunks - OLD.room_chunks * v_copies
        WHERE r.id = 1;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$function$;

CREATE OR REPLACE FUNCTION public.binding_room_release()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_released bigint;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM removed_bindings) THEN
        RETURN NULL;
    END IF;

    -- The rows are already locked by the delete. Read the document sizes and
    -- surviving bindings after the room lock, without locking either relation.
    PERFORM 1 FROM public.search_room AS r WHERE r.id = 1 FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'search room unavailable';
    END IF;
    -- A document whose last binding disappeared retains one unbound holding,
    -- including when several bindings are removed by the same statement.
    SELECT coalesce(sum(d.room_chunks * (removed.copies - CASE WHEN EXISTS (
        SELECT 1 FROM public.kb_documents AS b WHERE b.doc_id = d.doc_id
    ) THEN 0 ELSE 1 END)), 0) INTO v_released
    FROM public.documents AS d
    JOIN (
        SELECT doc_id, count(*) AS copies FROM removed_bindings GROUP BY doc_id
    ) AS removed ON removed.doc_id = d.doc_id
    WHERE d.room_chunks IS NOT NULL;

    UPDATE public.search_room AS r SET reserved_chunks = r.reserved_chunks - v_released
    WHERE r.id = 1 AND v_released <> 0;
    RETURN NULL;
END;
$function$;

ALTER FUNCTION public.document_room_release() OWNER TO gideon;
ALTER FUNCTION public.binding_room_release() OWNER TO gideon;
REVOKE ALL ON FUNCTION public.document_room_release() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.binding_room_release() FROM PUBLIC;

DROP TRIGGER IF EXISTS document_room_release ON public.documents;
CREATE TRIGGER document_room_release
BEFORE UPDATE OR DELETE ON public.documents
FOR EACH ROW EXECUTE FUNCTION public.document_room_release();

DROP TRIGGER IF EXISTS binding_room_release ON public.kb_documents;
CREATE TRIGGER binding_room_release
AFTER DELETE ON public.kb_documents
REFERENCING OLD TABLE AS removed_bindings
FOR EACH STATEMENT EXECUTE FUNCTION public.binding_room_release();
