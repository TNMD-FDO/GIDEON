-- Lock the import row before its file rows. No document, binding or room lock.
-- The runner may see this migration again under a renumbered stem.

CREATE TABLE IF NOT EXISTS matter_imports (
    import_id uuid PRIMARY KEY,
    kb_id text NOT NULL CHECK (kb_id ~ '^[A-Za-z0-9_-]{1,128}$'),
    name text NOT NULL UNIQUE CHECK (name ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{2}$'),
    begun_at timestamptz NOT NULL DEFAULT now(),
    walked_at timestamptz
);

CREATE TABLE IF NOT EXISTS matter_import_files (
    import_id uuid NOT NULL REFERENCES public.matter_imports(import_id),
    position bigint NOT NULL,
    path_key text NOT NULL CHECK (path_key ~ '^[0-9a-f]{64}$'),
    path text NOT NULL CHECK (path <> '' AND path !~ '[[:cntrl:]]'),
    size bigint NOT NULL CHECK (size >= 0),
    mtime_ns bigint NOT NULL,
    sha256 text CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    doc_id text,
    reason text CHECK (reason IN ('too-large', 'empty', 'link', 'special', 'unreadable', 'path')),
    PRIMARY KEY (import_id, position),
    UNIQUE (import_id, path_key),
    CHECK ((sha256 IS NULL) <> (reason IS NULL)),
    CHECK ((sha256 IS NULL) = (doc_id IS NULL))
);

CREATE INDEX IF NOT EXISTS matter_import_files_doc_id ON public.matter_import_files (doc_id);

CREATE OR REPLACE FUNCTION public.import_begin(p_import_id uuid, p_kb_id text, p_name text)
RETURNS TABLE (status text, id text)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF p_import_id IS NULL THEN
        RAISE EXCEPTION 'invalid import id';
    END IF;
    IF p_kb_id IS NULL OR p_kb_id !~ '^[A-Za-z0-9_-]{1,128}$' THEN
        RAISE EXCEPTION 'invalid matter id';
    END IF;
    IF p_name IS NULL OR p_name !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{2}$' THEN
        RAISE EXCEPTION 'invalid import name';
    END IF;
    INSERT INTO public.matter_imports (import_id, kb_id, name)
    VALUES (p_import_id, p_kb_id, p_name)
    ON CONFLICT (name) DO NOTHING;
    IF FOUND THEN
        RETURN QUERY SELECT 'begun'::text, p_import_id::text;
    ELSE
        RETURN QUERY SELECT * FROM public.import_find(p_kb_id, p_name);
    END IF;
END;
$function$;

CREATE OR REPLACE FUNCTION public.import_find(p_kb_id text, p_name text)
RETURNS TABLE (status text, id text)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    standing public.matter_imports%ROWTYPE;
BEGIN
    IF p_kb_id IS NULL OR p_kb_id !~ '^[A-Za-z0-9_-]{1,128}$' THEN
        RAISE EXCEPTION 'invalid matter id';
    END IF;
    IF p_name IS NULL OR p_name !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{2}$' THEN
        RAISE EXCEPTION 'invalid import name';
    END IF;
    SELECT * INTO standing FROM public.matter_imports WHERE name = p_name;
    IF NOT FOUND THEN
        RETURN QUERY SELECT 'unknown'::text, NULL::text;
    ELSIF standing.kb_id = p_kb_id THEN
        RETURN QUERY SELECT 'standing'::text, standing.import_id::text;
    ELSE
        RETURN QUERY SELECT 'other-matter'::text, standing.kb_id;
    END IF;
END;
$function$;

CREATE OR REPLACE FUNCTION public.import_known(p_import_id uuid)
RETURNS TABLE (path_key text, size bigint, mtime_ns bigint)
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    SELECT path_key, size, mtime_ns FROM public.matter_import_files WHERE import_id = p_import_id;
$function$;

CREATE OR REPLACE FUNCTION public.import_put(p_import_id uuid, p_rows jsonb)
RETURNS TABLE (inserted bigint, already_listed bigint)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    last_position bigint;
BEGIN
    IF jsonb_typeof(p_rows) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'invalid import batch';
    END IF;
    IF EXISTS (
        SELECT 1 FROM jsonb_array_elements(p_rows) AS entries(item)
        WHERE jsonb_typeof(item) <> 'object'
           OR item - 'path_key' - 'path' - 'size' - 'mtime_ns' - 'sha256' - 'reason' <> '{}'::jsonb
           OR jsonb_typeof(item->'path_key') IS DISTINCT FROM 'string'
           OR item->>'path_key' !~ '^[0-9a-f]{64}$'
           OR jsonb_typeof(item->'path') IS DISTINCT FROM 'string'
           OR item->>'path' = '' OR item->>'path' ~ '[[:cntrl:]]'
           OR jsonb_typeof(item->'size') IS DISTINCT FROM 'number'
           OR item->>'size' !~ '^[0-9]+$'
           OR item->'size' > '9223372036854775807'::jsonb
           OR jsonb_typeof(item->'mtime_ns') IS DISTINCT FROM 'number'
           OR item->>'mtime_ns' !~ '^-?[0-9]+$'
           OR item->'mtime_ns' NOT BETWEEN '-9223372036854775808'::jsonb AND '9223372036854775807'::jsonb
           OR (item->>'sha256' IS NULL) = (item->>'reason' IS NULL)
           OR jsonb_typeof(item->'sha256') NOT IN ('string', 'null')
           OR item->>'sha256' !~ '^[0-9a-f]{64}$'
           OR item->>'reason' NOT IN ('too-large', 'empty', 'link', 'special', 'unreadable', 'path')
    ) THEN
        RAISE EXCEPTION 'invalid import file';
    END IF;

    PERFORM 1 FROM public.matter_imports WHERE import_id = p_import_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown import';
    END IF;
    SELECT coalesce(max(position), 0) INTO last_position
    FROM public.matter_import_files WHERE import_id = p_import_id;

    INSERT INTO public.matter_import_files
        (import_id, position, path_key, path, size, mtime_ns, sha256, doc_id, reason)
    SELECT p_import_id, last_position + ordinal, item->>'path_key', item->>'path',
           (item->>'size')::bigint, (item->>'mtime_ns')::bigint, item->>'sha256',
           encode(sha256(convert_to(E'matter\n' || (item->>'sha256'), 'UTF8')), 'hex'),
           item->>'reason'
    FROM jsonb_array_elements(p_rows) WITH ORDINALITY AS entries(item, ordinal)
    ORDER BY ordinal
    ON CONFLICT (import_id, path_key) DO NOTHING;
    GET DIAGNOSTICS inserted = ROW_COUNT;
    IF inserted > 0 THEN
        UPDATE public.matter_imports SET walked_at = NULL WHERE import_id = p_import_id;
    END IF;
    already_listed := jsonb_array_length(p_rows) - inserted;
    RETURN NEXT;
END;
$function$;

CREATE OR REPLACE FUNCTION public.import_seal(p_import_id uuid)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    UPDATE public.matter_imports SET walked_at = clock_timestamp() WHERE import_id = p_import_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown import';
    END IF;
END;
$function$;

CREATE OR REPLACE FUNCTION public.import_list(p_import_id uuid, p_all boolean)
RETURNS TABLE (path text, production text, outcome text, reason text)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF p_import_id IS NULL THEN
        RAISE EXCEPTION 'invalid import id';
    END IF;
    IF p_all IS NULL THEN
        RAISE EXCEPTION 'invalid list flag';
    END IF;
    RETURN QUERY
    SELECT rows.path, rows.production, rows.outcome, rows.reason
    FROM (
        SELECT f.path, i.name AS production, f.position,
               CASE
                   WHEN f.reason IS NOT NULL OR d.status IN ('failed', 'withdrawn') THEN 'not read'
                   WHEN d.doc_id IS NULL THEN 'waiting'
                   WHEN d.status = 'processing' THEN 'reading'
                   WHEN d.status = 'ready' AND b.state = 'indexed' THEN 'searchable'
                   WHEN d.status = 'ready' THEN 'read'
               END AS outcome,
               coalesce(f.reason, CASE d.status WHEN 'failed' THEN d.failure_reason
                                                WHEN 'withdrawn' THEN 'withdrawn' END) AS reason
        FROM public.matter_import_files AS f
        JOIN public.matter_imports AS i ON i.import_id = f.import_id
        LEFT JOIN public.documents AS d ON d.doc_id = f.doc_id
        LEFT JOIN public.kb_documents AS b ON b.kb_id = i.kb_id AND b.doc_id = f.doc_id
        WHERE f.import_id = p_import_id
    ) AS rows
    WHERE p_all OR rows.outcome = 'not read'
    ORDER BY rows.path, rows.position;
END;
$function$;

CREATE OR REPLACE FUNCTION public.import_counts(p_import_id uuid)
RETURNS TABLE (outcome text, reason text, files bigint)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF p_import_id IS NULL THEN
        RAISE EXCEPTION 'invalid import id';
    END IF;
    RETURN QUERY
    SELECT l.outcome, l.reason, count(*)
    FROM public.import_list(p_import_id, true) AS l
    GROUP BY l.outcome, l.reason
    ORDER BY l.outcome, l.reason;
END;
$function$;

ALTER FUNCTION public.import_begin(uuid, text, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.import_begin(uuid, text, text) FROM PUBLIC;
ALTER FUNCTION public.import_find(text, text) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.import_find(text, text) FROM PUBLIC;
ALTER FUNCTION public.import_known(uuid) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.import_known(uuid) FROM PUBLIC;
ALTER FUNCTION public.import_put(uuid, jsonb) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.import_put(uuid, jsonb) FROM PUBLIC;
ALTER FUNCTION public.import_seal(uuid) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.import_seal(uuid) FROM PUBLIC;
ALTER FUNCTION public.import_list(uuid, boolean) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.import_list(uuid, boolean) FROM PUBLIC;
ALTER FUNCTION public.import_counts(uuid) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.import_counts(uuid) FROM PUBLIC;

-- The sibling can apply this migration before the installed release knows the role.
DO $imports$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'gideon_import') THEN
        GRANT USAGE ON SCHEMA public TO gideon_import;
        GRANT EXECUTE ON FUNCTION public.import_begin(uuid, text, text) TO gideon_import;
        GRANT EXECUTE ON FUNCTION public.import_find(text, text) TO gideon_import;
        GRANT EXECUTE ON FUNCTION public.import_known(uuid) TO gideon_import;
        GRANT EXECUTE ON FUNCTION public.import_put(uuid, jsonb) TO gideon_import;
        GRANT EXECUTE ON FUNCTION public.import_seal(uuid) TO gideon_import;
        GRANT EXECUTE ON FUNCTION public.import_list(uuid, boolean) TO gideon_import;
        GRANT EXECUTE ON FUNCTION public.import_counts(uuid) TO gideon_import;
    END IF;
END;
$imports$;
