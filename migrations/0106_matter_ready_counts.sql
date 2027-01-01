-- The runner may see this migration again under a renumbered stem.
-- A null group id counts distinct documents across the granted matters.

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
    WITH bound AS (
        SELECT b.kb_id, b.doc_id, d.status, d.failure_reason, b.learned
        FROM public.kb_documents AS b JOIN public.documents AS d ON d.doc_id = b.doc_id
        WHERE b.kb_id = ANY(p_kb_ids) AND b.kb_id NOT LIKE 'session:%' AND b.state <> 'removing'
    ), failures AS (
        SELECT b.kb_id, b.doc_id AS entry, b.doc_id AS item, NULL::integer AS refusal,
               false AS archive, CASE WHEN b.status = 'withdrawn' THEN 'withdrawn' ELSE b.failure_reason END AS reason
        FROM bound AS b WHERE b.status IN ('failed', 'withdrawn')
        UNION ALL
        -- A link's nesting is an archive too deep, a document's a structure too complex.
        SELECT b.kb_id, b.doc_id, coalesce(m.member, m.container),
               CASE WHEN m.member IS NULL THEN m.position END, true,
               coalesce(
                   CASE WHEN m.reason = 'nesting' THEN 'archive-nesting' ELSE m.reason END,
                   CASE WHEN d.status = 'withdrawn' THEN 'withdrawn' ELSE d.failure_reason END
               )
        FROM bound AS b JOIN public.document_members AS m ON m.container = b.doc_id
        LEFT JOIN public.documents AS d ON d.doc_id = m.member
        WHERE b.status = 'ready' AND (m.reason IS NOT NULL OR d.status IN ('failed', 'withdrawn'))
    ), labels AS (
        SELECT n.doc_id, n.name
        FROM public.matter_document_names(
            ARRAY(SELECT DISTINCT b.kb_id FROM bound AS b),
            ARRAY(SELECT DISTINCT f.entry FROM failures AS f)
        ) AS n
    ), named AS (
        -- A single matter can show only a name its own binding learned.
        SELECT f.*, CASE WHEN b.learned THEN n.name END AS local_name, n.name AS shared_name
        FROM failures AS f JOIN bound AS b ON b.kb_id = f.kb_id AND b.doc_id = f.entry
        LEFT JOIN labels AS n ON n.doc_id = f.entry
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

CREATE OR REPLACE FUNCTION public.matter_whole_documents(p_kb_ids text[], p_doc_ids text[])
RETURNS TABLE (kb_id text, doc_id text)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF p_kb_ids IS NULL OR p_doc_ids IS NULL OR cardinality(p_kb_ids) <> cardinality(p_doc_ids) THEN
        RAISE EXCEPTION 'invalid matter document pairs';
    END IF;
    RETURN QUERY
    SELECT DISTINCT b.kb_id, b.doc_id
    FROM unnest(p_kb_ids, p_doc_ids) AS asked(kb_id, doc_id)
    JOIN public.kb_documents AS b ON b.kb_id = asked.kb_id AND b.doc_id = asked.doc_id
    JOIN public.documents AS d ON d.doc_id = b.doc_id
    WHERE b.kb_id NOT LIKE 'session:%' AND b.state = 'indexed' AND d.status = 'ready';
END;
$function$;

ALTER FUNCTION public.matter_document_counts(text[]) OWNER TO gideon;
ALTER FUNCTION public.matter_failed_documents(text[], integer) OWNER TO gideon;
ALTER FUNCTION public.matter_whole_documents(text[], text[]) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.matter_document_counts(text[]) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.matter_failed_documents(text[], integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.matter_whole_documents(text[], text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.matter_document_counts(text[]) TO gideon_ro_turn;
GRANT EXECUTE ON FUNCTION public.matter_failed_documents(text[], integer) TO gideon_ro_turn;
GRANT EXECUTE ON FUNCTION public.matter_whole_documents(text[], text[]) TO gideon_ro_turn;
