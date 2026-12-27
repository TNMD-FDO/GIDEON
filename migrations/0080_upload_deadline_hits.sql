-- One deadline hit per closed upload job, retained across reopens.
-- Lock order: document row, room row (release trigger), month's advisory lock,
-- then the hits parent and partition. Retention takes the parent and partition
-- before audit_log and never locks a document.
-- The runner may see this migration again under a renumbered stem.

CREATE TABLE IF NOT EXISTS upload_deadline_hits (
    id bigint GENERATED ALWAYS AS IDENTITY,
    at timestamptz NOT NULL,
    job_id bigint NOT NULL,
    closed_by text NOT NULL CHECK (closed_by IN ('expire', 'start', 'finish')),
    attempts integer NOT NULL CHECK (attempts >= 0),
    PRIMARY KEY (id, at)
) PARTITION BY RANGE (at);

GRANT SELECT ON TABLE upload_deadline_hits TO gideon_ro_metrics;
GRANT SELECT ON TABLE upload_deadline_hits TO gideon_ro_session;

CREATE OR REPLACE FUNCTION public.upload_deadline_hits_ensure_partition(moment timestamptz)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET TimeZone = 'UTC'
AS $function$
DECLARE
    month_start timestamptz := date_trunc('month', moment);
    month_end timestamptz := month_start + interval '1 month';
    partition_name text := format('upload_deadline_hits_%s', to_char(month_start, 'YYYYMM'));
BEGIN
    -- Serialize the first creation even when two different documents close together.
    PERFORM pg_advisory_xact_lock(hashtextextended(partition_name, 0));
    EXECUTE format(
        'CREATE TABLE IF NOT EXISTS public.%I PARTITION OF public.upload_deadline_hits '
        'FOR VALUES FROM (%L) TO (%L)',
        partition_name,
        month_start,
        month_end
    );
END;
$function$;

ALTER FUNCTION public.upload_deadline_hits_ensure_partition(timestamptz) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.upload_deadline_hits_ensure_partition(timestamptz) FROM PUBLIC;

CREATE OR REPLACE FUNCTION public.upload_deadline_hit(
    p_job_id bigint, p_closed_by text, p_attempts integer, p_at timestamptz
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    PERFORM public.upload_deadline_hits_ensure_partition(p_at);
    INSERT INTO public.upload_deadline_hits (job_id, closed_by, attempts, at)
    VALUES (p_job_id, p_closed_by, p_attempts, p_at);
END;
$function$;

ALTER FUNCTION public.upload_deadline_hit(bigint, text, integer, timestamptz) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.upload_deadline_hit(bigint, text, integer, timestamptz) FROM PUBLIC;

CREATE OR REPLACE FUNCTION public.upload_expire(p_doc_id text)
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
        PERFORM public.upload_deadline_hit(v_document.job_id, 'expire', v_document.attempts, v_now);
    END IF;
    RETURN QUERY SELECT v_document.status, v_document.failure_reason,
        v_document.canonical_text_sha256, v_now;
END;
$function$;

CREATE OR REPLACE FUNCTION public.upload_start(p_doc_id text, p_job_id bigint)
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
        IF v_reason = 'deadline' THEN
            PERFORM public.upload_deadline_hit(p_job_id, 'start', v_document.attempts, v_now);
        END IF;
        RETURN 'closed';
    END IF;

    UPDATE public.documents AS d SET attempts = d.attempts + 1
    WHERE d.doc_id = p_doc_id;
    RETURN 'run';
END;
$function$;

CREATE OR REPLACE FUNCTION public.upload_finish_failed(
    p_doc_id text, p_job_id bigint, p_reason text, p_sha256 text
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_deadline_at timestamptz;
    v_attempts integer;
    v_reason text;
    v_now timestamptz;
BEGIN
    SELECT d.deadline_at, d.attempts INTO v_deadline_at, v_attempts FROM public.documents AS d
    WHERE d.doc_id = p_doc_id AND d.profile = 'matter'
        AND d.status = 'processing' AND d.job_id = p_job_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN false;
    END IF;

    v_now := clock_timestamp();
    v_reason := CASE WHEN v_deadline_at <= v_now THEN 'deadline' ELSE p_reason END;
    UPDATE public.documents AS d
    SET status = 'failed', sha256 = p_sha256, ingested_at = v_now,
        failure_reason = v_reason
    WHERE d.doc_id = p_doc_id;
    IF v_reason = 'deadline' THEN
        PERFORM public.upload_deadline_hit(p_job_id, 'finish', v_attempts, v_now);
    END IF;
    RETURN true;
END;
$function$;

ALTER FUNCTION public.upload_expire(text) OWNER TO gideon;
ALTER FUNCTION public.upload_start(text, bigint) OWNER TO gideon;
ALTER FUNCTION public.upload_finish_failed(text, bigint, text, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.upload_expire(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.upload_start(text, bigint) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.upload_finish_failed(text, bigint, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.upload_expire(text) TO gideon_upload, gideon_worker;
GRANT EXECUTE ON FUNCTION public.upload_start(text, bigint) TO gideon_worker;
GRANT EXECUTE ON FUNCTION public.upload_finish_failed(text, bigint, text, text) TO gideon_worker;

CREATE OR REPLACE FUNCTION public.operational_partition_drop(
    p_table text, p_partition text, p_run_id uuid, p_release text
)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
-- The audit insert's implicit locks get no explicit NOWAIT, so the smallest
-- lock timeout stands in for one: a held lock answers busy at once.
SET lock_timeout = '1ms' -- exempt: no figure, the NOWAIT of an implicit lock.
AS $function$
DECLARE
    v_partition oid;
    v_bound text;
    v_upper timestamptz;
    v_outcome text;
BEGIN
    IF p_table IS NULL OR p_table !~ '^[a-z_][a-z0-9_]{0,62}$' THEN
        RAISE EXCEPTION 'invalid table name';
    END IF;
    IF p_partition IS NULL OR p_partition !~ '^[a-z_][a-z0-9_]{0,62}$' THEN
        RAISE EXCEPTION 'invalid partition name';
    END IF;
    IF p_run_id IS NULL THEN
        RAISE EXCEPTION 'invalid run id';
    END IF;
    IF p_release IS NULL OR p_release !~ '^(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)(-[0-9A-Za-z-]+([.][0-9A-Za-z-]+)*)?$' THEN
        RAISE EXCEPTION 'invalid release';
    END IF;

    IF NOT (p_table = ANY (ARRAY[
        'audit_log', 'guardrail_trips', 'eval_runs', 'eval_results', 'search_turns',
        'turn_log', 'panel_grades', 'panel_claims', 'maintenance_window_events',
        'upload_deadline_hits'
    ])) THEN
        RETURN 'not-listed';
    END IF;

    -- One block takes every lock, so each answer but dropped rolls it back and
    -- releases what the call locked, inside a caller's open transaction too.
    -- not-a-partition and not-past leave it by a private SQLSTATE for that reason.
    BEGIN
        -- ONLY, since a plain LOCK of a partitioned table locks every child.
        EXECUTE format('LOCK TABLE ONLY public.%I IN ACCESS EXCLUSIVE MODE NOWAIT', p_table);

        SELECT child.oid INTO v_partition
        FROM pg_inherits AS inheritance
        JOIN pg_class AS parent ON parent.oid = inheritance.inhparent
        JOIN pg_namespace AS parent_schema ON parent_schema.oid = parent.relnamespace
        JOIN pg_class AS child ON child.oid = inheritance.inhrelid
        JOIN pg_namespace AS child_schema ON child_schema.oid = child.relnamespace
        WHERE parent_schema.nspname = 'public' AND parent.relname = p_table AND parent.relkind = 'p'
          AND child_schema.nspname = 'public' AND child.relname = p_partition AND child.relkind = 'r'
          AND child.relispartition;
        IF NOT FOUND THEN
            v_outcome := 'not-a-partition';
            RAISE SQLSTATE 'GR001';
        END IF;

        EXECUTE format('LOCK TABLE public.%I IN ACCESS EXCLUSIVE MODE NOWAIT', p_partition);

        -- A child renamed before its lock was taken must not authorize a different table.
        SELECT pg_get_expr(child.relpartbound, child.oid) INTO v_bound
        FROM pg_class AS child
        WHERE child.oid = v_partition AND child.relname = p_partition
          AND child.relnamespace = 'public'::regnamespace;
        IF NOT FOUND THEN
            v_outcome := 'not-a-partition';
            RAISE SQLSTATE 'GR001';
        END IF;

        v_upper := substring(v_bound FROM '^FOR VALUES FROM [(]''[^'']+''[)] TO [(]''([^'']+)''[)]$')::timestamptz;
        IF v_upper IS NULL OR NOT isfinite(v_upper) THEN
            RAISE EXCEPTION 'unreadable partition bound';
        END IF;
        -- Elapsed hours, as the sweep counts its year, not calendar days across a clock change.
        IF v_upper > now() - interval '8760 hours' THEN
            v_outcome := 'not-past';
            RAISE SQLSTATE 'GR001';
        END IF;

        -- The audit insert's implicit locks time out at once, rolling the drop back with them.
        EXECUTE format('DROP TABLE public.%I', p_partition);
        INSERT INTO public.audit_log (run_id, kind, release, detail)
        VALUES (p_run_id, 'partition_dropped', p_release,
                jsonb_build_object('table', p_table, 'partition', p_partition));
    EXCEPTION
        WHEN lock_not_available THEN RETURN 'busy';
        WHEN undefined_table THEN RETURN 'not-a-partition';
        WHEN SQLSTATE 'GR001' THEN RETURN v_outcome;
    END;
    RETURN 'dropped';
END;
$function$;

ALTER FUNCTION public.operational_partition_drop(text, text, uuid, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.operational_partition_drop(text, text, uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.operational_partition_drop(text, text, uuid, text) TO gideon_retention;
