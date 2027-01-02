-- An upload may name a matter before its first binding creates a registry row.
-- The runner may see this migration again under a renumbered stem.

CREATE TABLE IF NOT EXISTS kb_claims (
    kb_id text NOT NULL CHECK (kb_id NOT LIKE 'session:%'),
    file_id text NOT NULL REFERENCES public.owui_files(file_id) ON DELETE CASCADE,
    seen_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    missed boolean NOT NULL DEFAULT false,
    PRIMARY KEY (kb_id, file_id)
);

ALTER TABLE kb_claims OWNER TO gideon;
REVOKE ALL ON TABLE public.kb_claims FROM PUBLIC;

CREATE OR REPLACE FUNCTION public.matter_claims_record(p_kb_ids text[], p_file_ids text[], p_complete boolean)
RETURNS TABLE (kept bigint, unrecorded bigint, removed bigint)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF p_kb_ids IS NULL OR p_file_ids IS NULL OR p_complete IS NULL
       OR cardinality(p_kb_ids) <> cardinality(p_file_ids) THEN
        RAISE EXCEPTION 'invalid claim snapshot';
    END IF;
    IF EXISTS (
        SELECT 1 FROM unnest(p_kb_ids) AS k(kb_id)
        WHERE k.kb_id IS NULL OR k.kb_id !~ '^(session:)?[A-Za-z0-9_-]{1,128}$' OR k.kb_id LIKE 'session:%'
    ) THEN
        RAISE EXCEPTION 'invalid tenant id';
    END IF;
    IF EXISTS (
        SELECT 1 FROM unnest(p_file_ids) AS f(file_id)
        WHERE f.file_id IS NULL OR f.file_id !~ '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
    ) THEN
        RAISE EXCEPTION 'invalid upload file id';
    END IF;

    -- Hold only the file keys while inserting. Extraction may still be recording a file.
    WITH pairs AS (
        SELECT DISTINCT kb_id, file_id FROM unnest(p_kb_ids, p_file_ids) AS input(kb_id, file_id)
    ), recorded AS (
        SELECT p.kb_id, p.file_id FROM pairs AS p
        JOIN public.owui_files AS f ON f.file_id = p.file_id
        FOR KEY SHARE OF f
    ), saved AS (
        INSERT INTO public.kb_claims AS c (kb_id, file_id)
        SELECT kb_id, file_id FROM recorded
        ON CONFLICT (kb_id, file_id) DO UPDATE SET missed = false WHERE c.missed
    )
    SELECT count(*), (SELECT count(*) FROM pairs) - count(*) INTO kept, unrecorded FROM recorded;

    removed := 0;
    IF p_complete THEN
        -- Every returned claim is now unmarked. Only a second miss can delete one.
        DELETE FROM public.kb_claims WHERE missed;
        GET DIAGNOSTICS removed = ROW_COUNT;

        UPDATE public.kb_claims AS c SET missed = true
        WHERE NOT EXISTS (
            SELECT 1 FROM unnest(p_kb_ids, p_file_ids) AS input(kb_id, file_id)
            WHERE input.kb_id = c.kb_id AND input.file_id = c.file_id
        );
    END IF;
    RETURN NEXT;
END;
$function$;

ALTER FUNCTION public.matter_claims_record(text[], text[], boolean) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.matter_claims_record(text[], text[], boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.matter_claims_record(text[], text[], boolean) TO gideon_worker;

-- The null group counts distinct documents across the granted matters.
CREATE OR REPLACE FUNCTION public.matter_document_counts(p_kb_ids text[])
RETURNS TABLE (kb_id text, ready bigint, processing bigint, failed bigint)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF p_kb_ids IS NULL THEN
        RAISE EXCEPTION 'missing matter ids';
    END IF;
    RETURN QUERY
    WITH asked AS (
        SELECT DISTINCT k.id FROM unnest(p_kb_ids) AS k(id) WHERE k.id NOT LIKE 'session:%'
    ), bound AS (
        SELECT b.kb_id, b.doc_id, b.state, d.status
        FROM asked AS a JOIN public.kb_documents AS b ON b.kb_id = a.id
        JOIN public.documents AS d ON d.doc_id = b.doc_id
        WHERE b.state <> 'removing'
    ), items AS (
        SELECT b.kb_id, b.doc_id, NULL::integer AS refusal,
               b.state = 'indexed' AND b.status = 'ready' AS whole,
               b.status IN ('failed', 'withdrawn') AS lost
        FROM bound AS b
        UNION ALL
        -- A claim shares the document key but cannot supply an index or expand an archive.
        SELECT c.kb_id, o.doc_id, NULL::integer, false, d.status IN ('failed', 'withdrawn')
        FROM asked AS a JOIN public.kb_claims AS c ON c.kb_id = a.id
        JOIN public.owui_files AS o ON o.file_id = c.file_id
        JOIN public.documents AS d ON d.doc_id = o.doc_id AND d.profile = 'matter'
        UNION ALL
        SELECT b.kb_id, coalesce(m.member, m.container),
               CASE WHEN m.member IS NULL THEN m.position END,
               false, m.reason IS NOT NULL OR d.status IN ('failed', 'withdrawn')
        FROM bound AS b JOIN public.document_members AS m ON m.container = b.doc_id
        LEFT JOIN public.documents AS d ON d.doc_id = m.member
        WHERE b.status = 'ready'
    ), distinct_items AS (
        -- A binding and every link naming its document share one key.
        SELECT i.kb_id, i.doc_id, bool_or(i.whole) AS whole, bool_or(i.lost) AS lost
        FROM items AS i
        GROUP BY GROUPING SETS ((i.kb_id, i.doc_id, i.refusal), (i.doc_id, i.refusal))
    )
    SELECT g.id, count(*) FILTER (WHERE i.whole),
           count(*) FILTER (WHERE NOT i.whole AND NOT i.lost),
           count(*) FILTER (WHERE i.lost)
    FROM (SELECT a.id FROM asked AS a UNION ALL SELECT NULL::text) AS g
    LEFT JOIN distinct_items AS i ON coalesce(i.kb_id, '') = coalesce(g.id, '')
    GROUP BY g.id;
END;
$function$;

CREATE OR REPLACE FUNCTION public.matter_failed_documents(p_kb_ids text[], p_limit integer)
RETURNS TABLE (kb_id text, doc_id text, name text, container boolean, reasons jsonb)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF p_kb_ids IS NULL OR p_limit IS NULL OR p_limit < 1 THEN
        RAISE EXCEPTION 'invalid matter ids or limit';
    END IF;
    RETURN QUERY
    WITH asked AS (
        SELECT DISTINCT k.id FROM unnest(p_kb_ids) AS k(id) WHERE k.id NOT LIKE 'session:%'
    ), bound AS (
        SELECT b.kb_id, b.doc_id, d.status, d.failure_reason, b.learned
        FROM asked AS a JOIN public.kb_documents AS b ON b.kb_id = a.id
        JOIN public.documents AS d ON d.doc_id = b.doc_id
        WHERE b.state <> 'removing' AND d.profile = 'matter'
    ), failures AS (
        SELECT b.kb_id, b.doc_id AS entry, b.doc_id AS item, NULL::integer AS refusal,
               false AS archive, b.learned, CASE WHEN b.status = 'withdrawn' THEN 'withdrawn' ELSE b.failure_reason END AS reason
        FROM bound AS b WHERE b.status IN ('failed', 'withdrawn')
        UNION ALL
        SELECT c.kb_id, o.doc_id, o.doc_id, NULL::integer, false, true,
               CASE WHEN d.status = 'withdrawn' THEN 'withdrawn' ELSE d.failure_reason END
        FROM asked AS a JOIN public.kb_claims AS c ON c.kb_id = a.id
        JOIN public.owui_files AS o ON o.file_id = c.file_id
        JOIN public.documents AS d ON d.doc_id = o.doc_id AND d.profile = 'matter'
        WHERE d.status IN ('failed', 'withdrawn')
        UNION ALL
        -- A link's nesting is an archive too deep, a document's a structure too complex.
        SELECT b.kb_id, b.doc_id, coalesce(m.member, m.container),
               CASE WHEN m.member IS NULL THEN m.position END, true, b.learned,
               coalesce(
                   CASE WHEN m.reason = 'nesting' THEN 'archive-nesting' ELSE m.reason END,
                   CASE WHEN d.status = 'withdrawn' THEN 'withdrawn' ELSE d.failure_reason END
               )
        FROM bound AS b JOIN public.document_members AS m ON m.container = b.doc_id
        LEFT JOIN public.documents AS d ON d.doc_id = m.member
        WHERE b.status = 'ready' AND (m.reason IS NOT NULL OR d.status IN ('failed', 'withdrawn'))
    ), labels AS (
        -- As in 0085, every file for this document must agree, including files
        -- outside the asked matters. Only a granted binding or claim can name it.
        SELECT d.doc_id,
               CASE WHEN f.files > 0 AND f.named = f.files AND f.names = 1 AND d.learned THEN f.name END AS name
        FROM (
            SELECT x.entry AS doc_id, bool_or(x.learned) AS learned
            FROM failures AS x GROUP BY x.entry
        ) AS d
        CROSS JOIN LATERAL (
            SELECT count(*) AS files, count(o.name) AS named, count(DISTINCT o.name) AS names, min(o.name) AS name
            FROM public.owui_files AS o WHERE o.doc_id = d.doc_id
        ) AS f
    ), named AS (
        -- A claim counts as learned in its own matter and in the shared group.
        SELECT f.*, CASE WHEN f.learned THEN n.name END AS local_name, n.name AS shared_name
        FROM failures AS f JOIN labels AS n ON n.doc_id = f.entry
    ), assigned AS (
        -- A direct failure takes precedence over a member link. Otherwise
        -- the first named archive holds the shared member for this group.
        SELECT DISTINCT ON (g.id, f.item, f.refusal)
               g.id, f.entry, g.label, f.archive, f.reason
        FROM named AS f
        CROSS JOIN LATERAL (VALUES (f.kb_id, f.local_name), (NULL::text, f.shared_name)) AS g(id, label)
        ORDER BY g.id, f.item, f.refusal, f.archive, g.label, f.entry
    ), ranked AS (
        SELECT a.*, dense_rank() OVER (PARTITION BY a.id ORDER BY a.label, a.entry) AS place
        FROM assigned AS a
    ), totals AS (
        -- Fold the unlisted entries into one nameless row per group.
        SELECT r.id, CASE WHEN r.place <= p_limit THEN r.entry END AS entry,
               CASE WHEN r.place <= p_limit THEN r.label END AS label,
               CASE WHEN r.place <= p_limit THEN r.archive END AS archive,
               r.reason, count(*) AS amount
        FROM ranked AS r GROUP BY 1, 2, 3, 4, 5
    )
    SELECT t.id, t.entry, t.label, t.archive, jsonb_object_agg(t.reason, t.amount)
    FROM totals AS t GROUP BY t.id, t.entry, t.label, t.archive
    ORDER BY t.id, t.label, t.entry;
END;
$function$;

ALTER FUNCTION public.matter_document_counts(text[]) OWNER TO gideon;
ALTER FUNCTION public.matter_failed_documents(text[], integer) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.matter_document_counts(text[]) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.matter_failed_documents(text[], integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.matter_document_counts(text[]) TO gideon_ro_turn;
GRANT EXECUTE ON FUNCTION public.matter_failed_documents(text[], integer) TO gideon_ro_turn;
