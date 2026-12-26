-- Lock order: generation row, room row, hold row. A generation lock never
-- accompanies a tenant, document, or binding lock or follows the room lock.
-- The runner may see this migration again under a renumbered stem.

CREATE TABLE IF NOT EXISTS build_holds (
    gen_id text PRIMARY KEY REFERENCES index_generations(gen_id),
    held_chunks bigint NOT NULL CHECK (held_chunks >= 0),
    read_points bigint NOT NULL DEFAULT 0 CHECK (read_points >= 0),
    taken_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

GRANT SELECT ON TABLE public.build_holds TO gideon_worker;

ALTER TABLE search_room
    ADD COLUMN IF NOT EXISTS held_chunks bigint NOT NULL DEFAULT 0 CHECK (held_chunks >= 0),
    ADD COLUMN IF NOT EXISTS release_count bigint NOT NULL DEFAULT 0 CHECK (release_count >= 0);

CREATE OR REPLACE FUNCTION public.room_left(p_room public.search_room)
RETURNS bigint
LANGUAGE sql
IMMUTABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    SELECT CASE WHEN (p_room).read_at IS NOT NULL THEN
        (p_room).ceiling_chunks - (p_room).margin_chunks - (p_room).other_points
        - (p_room).held_chunks - greatest((p_room).reserved_chunks, (p_room).matters_points)
    END;
$function$;

-- The store's counts are checked before any caller sums them.
CREATE OR REPLACE FUNCTION public.room_counts_check(p_names text[], p_counts bigint[])
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF p_names IS NULL OR p_counts IS NULL OR cardinality(p_names) <> cardinality(p_counts)
        OR EXISTS (
            SELECT 1 FROM unnest(p_names, p_counts) AS c(name, points)
            GROUP BY c.name
            HAVING c.name IS NULL OR c.name = '' OR count(*) > 1
                OR count(c.points) = 0 OR min(c.points) < 0
        ) THEN
        RAISE EXCEPTION 'invalid collection counts';
    END IF;
END;
$function$;

-- Both callers hold the room lock. An admission before the first reading
-- counts the holds but leaves the two store figures unset.
CREATE OR REPLACE FUNCTION public.room_sort(
    p_matters_points bigint, p_names text[], p_counts bigint[], p_live text, p_reading boolean
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    PERFORM public.room_counts_check(p_names, p_counts);

    UPDATE public.build_holds AS h
    SET read_points = coalesce((
        SELECT c.points FROM unnest(p_names, p_counts) AS c(name, points)
        WHERE c.name = h.gen_id
    ), 0);

    UPDATE public.search_room AS r
    SET held_chunks = (SELECT coalesce(sum(greatest(h.held_chunks, h.read_points)), 0)
                       FROM public.build_holds AS h),
        matters_points = CASE WHEN p_reading OR r.read_at IS NOT NULL THEN p_matters_points END,
        other_points = CASE WHEN p_reading OR r.read_at IS NOT NULL THEN (
            SELECT coalesce(sum(c.points), 0) FROM unnest(p_names, p_counts) AS c(name, points)
            WHERE c.name IS DISTINCT FROM p_live
                AND NOT EXISTS (SELECT 1 FROM public.build_holds AS h WHERE h.gen_id = c.name)
        ) END
    WHERE r.id = 1;
END;
$function$;

CREATE OR REPLACE FUNCTION public.room_read(
    p_ceiling_chunks bigint, p_margin_chunks bigint, p_matters_points bigint,
    p_names text[], p_counts bigint[], p_valid_seconds integer, p_release_count bigint
)
RETURNS TABLE (
    matters_points bigint, other_points bigint, held_chunks bigint, reserved_chunks bigint, room_left bigint
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_room public.search_room%ROWTYPE;
    v_read_at timestamptz := clock_timestamp();
BEGIN
    IF (p_ceiling_chunks >= 0 AND p_margin_chunks >= 0 AND p_margin_chunks <= p_ceiling_chunks
        AND p_matters_points >= 0 AND p_valid_seconds > 0 AND p_release_count >= 0) IS NOT TRUE THEN
        RAISE EXCEPTION 'invalid search room reading';
    END IF;

    SELECT r.* INTO STRICT v_room FROM public.search_room AS r WHERE r.id = 1 FOR UPDATE;
    IF v_room.release_count <> p_release_count THEN
        RETURN;
    END IF;

    PERFORM public.room_sort(p_matters_points, p_names, p_counts, NULL, true);
    RETURN QUERY
    UPDATE public.search_room AS r
    SET ceiling_chunks = p_ceiling_chunks,
        margin_chunks = p_margin_chunks,
        read_at = v_read_at,
        valid_until = v_read_at + make_interval(secs => p_valid_seconds)
    WHERE r.id = 1
    RETURNING r.matters_points, r.other_points, r.held_chunks, r.reserved_chunks, public.room_left(r);
END;
$function$;

CREATE OR REPLACE FUNCTION public.build_admit(
    p_gen_id text, p_chunks bigint, p_ceiling_chunks bigint,
    p_names text[], p_counts bigint[], p_release_count bigint
)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_room public.search_room%ROWTYPE;
    v_live text;
    v_matters bigint;
    v_used numeric;
    v_answer text;
BEGIN
    PERFORM 1 FROM public.index_generations AS g
    WHERE g.gen_id = p_gen_id AND g.state IN ('building', 'failed') FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 'skip';
    END IF;
    IF (p_chunks >= 0 AND p_ceiling_chunks >= 0 AND p_release_count >= 0) IS NOT TRUE THEN
        RAISE EXCEPTION 'invalid build hold';
    END IF;
    PERFORM public.room_counts_check(p_names, p_counts);

    SELECT r.* INTO STRICT v_room FROM public.search_room AS r WHERE r.id = 1 FOR UPDATE;
    IF v_room.release_count <> p_release_count THEN
        RETURN 'moved';
    END IF;

    SELECT g.gen_id INTO v_live FROM public.index_generations AS g
    WHERE g.collection = 'matters' AND g.state = 'live';
    SELECT coalesce(sum(c.points) FILTER (WHERE c.name = v_live), 0),
           coalesce(sum(greatest(c.points, h.held_chunks)), 0)
    INTO v_matters, v_used
    FROM unnest(p_names, p_counts) AS c(name, points)
    FULL JOIN public.build_holds AS h ON h.gen_id = c.name
    WHERE coalesce(c.name, h.gen_id) <> p_gen_id;
    v_used := v_used - v_matters + greatest(v_matters, v_room.reserved_chunks);
    IF v_used >= p_ceiling_chunks OR v_used + p_chunks > p_ceiling_chunks THEN
        RETURN 'room';
    END IF;

    UPDATE public.build_holds SET held_chunks = p_chunks, taken_at = clock_timestamp()
    WHERE gen_id = p_gen_id;
    IF FOUND THEN
        v_answer := 'renewed';
    ELSE
        INSERT INTO public.build_holds (gen_id, held_chunks) VALUES (p_gen_id, p_chunks);
        v_answer := 'held';
    END IF;

    PERFORM public.room_sort(v_matters, p_names, p_counts, v_live, false);
    RETURN v_answer;
END;
$function$;

-- The caller holds the generation row. A state write can follow unseen
-- batches. A run stopping before its first job has only the sampled points.
CREATE OR REPLACE FUNCTION public.room_release(p_gen_id text, p_state_write boolean)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_points bigint;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM public.build_holds WHERE gen_id = p_gen_id) THEN
        RETURN 'none';
    END IF;

    PERFORM 1 FROM public.search_room WHERE id = 1 FOR UPDATE;
    DELETE FROM public.build_holds WHERE gen_id = p_gen_id
    RETURNING CASE WHEN p_state_write THEN greatest(held_chunks, read_points)
                   ELSE read_points END INTO v_points;

    UPDATE public.search_room
    SET other_points = CASE WHEN read_at IS NOT NULL THEN other_points + v_points END,
        held_chunks = (SELECT coalesce(sum(greatest(h.held_chunks, h.read_points)), 0)
                       FROM public.build_holds AS h),
        release_count = release_count + 1
    WHERE id = 1;
    RETURN 'released';
END;
$function$;

CREATE OR REPLACE FUNCTION public.build_release(p_gen_id text)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    PERFORM 1 FROM public.index_generations WHERE gen_id = p_gen_id FOR UPDATE;
    RETURN public.room_release(p_gen_id, false);
END;
$function$;

CREATE OR REPLACE FUNCTION public.build_state_release()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    PERFORM public.room_release(NEW.gen_id, true);
    RETURN NEW;
END;
$function$;

DROP TRIGGER IF EXISTS build_state_release ON public.index_generations;
CREATE TRIGGER build_state_release AFTER UPDATE OF state ON public.index_generations
    FOR EACH ROW WHEN (NEW.state <> 'building')
    EXECUTE FUNCTION public.build_state_release();

ALTER FUNCTION public.room_left(public.search_room) OWNER TO gideon;
ALTER FUNCTION public.room_counts_check(text[], bigint[]) OWNER TO gideon;
ALTER FUNCTION public.room_sort(bigint, text[], bigint[], text, boolean) OWNER TO gideon;
ALTER FUNCTION public.room_read(bigint, bigint, bigint, text[], bigint[], integer, bigint) OWNER TO gideon;
ALTER FUNCTION public.build_admit(text, bigint, bigint, text[], bigint[], bigint) OWNER TO gideon;
ALTER FUNCTION public.room_release(text, boolean) OWNER TO gideon;
ALTER FUNCTION public.build_release(text) OWNER TO gideon;
ALTER FUNCTION public.build_state_release() OWNER TO gideon;

REVOKE ALL ON FUNCTION public.room_left(public.search_room) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.room_counts_check(text[], bigint[]) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.room_sort(bigint, text[], bigint[], text, boolean) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.room_read(bigint, bigint, bigint, text[], bigint[], integer, bigint) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.build_admit(text, bigint, bigint, text[], bigint[], bigint) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.room_release(text, boolean) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.build_release(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.build_state_release() FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.room_read(bigint, bigint, bigint, text[], bigint[], integer, bigint) TO gideon_worker;
GRANT EXECUTE ON FUNCTION public.build_admit(text, bigint, bigint, text[], bigint[], bigint) TO gideon_worker;
GRANT EXECUTE ON FUNCTION public.build_release(text) TO gideon_worker;
