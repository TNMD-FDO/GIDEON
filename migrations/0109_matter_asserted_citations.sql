-- A shown matter passage's case citations, read under the turn's granted knowledge bases.
-- The runner may see this migration again under a renumbered stem.

-- One row even for a passage without a case citation, provided a granted base still binds it.
CREATE OR REPLACE FUNCTION public.matter_asserted_citations(p_kb_ids text[], p_chunk_ids text[])
RETURNS TABLE (
    chunk_id text, state text, ordinal integer, char_start integer, char_end integer,
    cite_form text, reporter_cite text
)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    SELECT c.chunk_id,
           CASE WHEN d.citations_parsed_at IS NOT NULL THEN 'read'
                WHEN d.manifest_sha256 IS NOT NULL THEN 'listing'
                ELSE 'unread' END,
           a.ordinal, a.char_start, a.char_end, a.cite_form, a.reporter_cite
    FROM public.chunks AS c
    JOIN public.documents AS d ON d.doc_id = c.doc_id
    LEFT JOIN public.document_citations AS a ON a.doc_id = c.doc_id AND a.pipeline = c.pipeline
        -- The writer keeps disjoint spans, so only the last earlier start can straddle the boundary.
        AND a.char_start >= COALESCE((
            SELECT prior.char_start FROM public.document_citations AS prior
            WHERE prior.doc_id = c.doc_id AND prior.pipeline = c.pipeline
                AND prior.char_start <= c.char_start
            ORDER BY prior.char_start DESC LIMIT 1
        ), c.char_start)
        AND a.char_start < c.char_end AND a.char_end > c.char_start
        AND (a.cite_type = 'case_cite' OR (a.cite_type = 'unknown' AND a.cite_form = 'id'))
    WHERE d.profile = 'matter' AND c.chunk_id = ANY(p_chunk_ids)
      AND EXISTS (
          SELECT 1 FROM public.kb_documents AS b
          WHERE b.doc_id = d.doc_id AND b.kb_id = ANY(p_kb_ids) AND b.state <> 'removing'
      );
$function$;

ALTER FUNCTION public.matter_asserted_citations(text[], text[]) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.matter_asserted_citations(text[], text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.matter_asserted_citations(text[], text[]) TO gideon_ro_turn;

-- Another migration may create the same index under the same name and definition.
-- Whichever runs first builds it.
CREATE INDEX IF NOT EXISTS opinions_reporter_cites_idx ON public.opinions USING gin (reporter_cites);
