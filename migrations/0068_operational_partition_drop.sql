-- Operational records expire by partition, with an audit row in the same transaction.
-- The socket-only retention role holds no table privileges.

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
        'turn_log', 'panel_grades', 'panel_claims', 'maintenance_window_events'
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
GRANT USAGE ON SCHEMA public TO gideon_retention;
