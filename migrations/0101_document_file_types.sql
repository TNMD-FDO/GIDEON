-- A matter document gets its detected file type in the ready transaction.
ALTER TABLE documents
    ADD COLUMN IF NOT EXISTS file_type text,
    DROP CONSTRAINT IF EXISTS documents_file_type_check,
    ADD CONSTRAINT documents_file_type_check CHECK (
        file_type IS NULL OR (profile = 'matter' AND file_type ~ '^[a-z]{1,32}$')
    );

CREATE OR REPLACE FUNCTION public.upload_finish_ready(
    p_doc_id text, p_job_id bigint, p_sha256 text, p_canonical_text_sha256 text,
    p_at timestamptz, p_file_type text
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
        ingested_at = p_at, anchored_at = p_at, file_type = p_file_type
    WHERE d.doc_id = p_doc_id;
END;
$function$;

-- Workers that receive only a reader key have no file type to supply.
CREATE OR REPLACE FUNCTION public.upload_finish_ready(
    p_doc_id text, p_job_id bigint, p_sha256 text, p_canonical_text_sha256 text,
    p_at timestamptz
)
RETURNS void
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    SELECT public.upload_finish_ready(
        p_doc_id, p_job_id, p_sha256, p_canonical_text_sha256, p_at, NULL
    );
$function$;

ALTER FUNCTION public.upload_finish_ready(text, bigint, text, text, timestamptz, text) OWNER TO gideon;
ALTER FUNCTION public.upload_finish_ready(text, bigint, text, text, timestamptz) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.upload_finish_ready(text, bigint, text, text, timestamptz, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.upload_finish_ready(text, bigint, text, text, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.upload_finish_ready(text, bigint, text, text, timestamptz, text) TO gideon_worker;
GRANT EXECUTE ON FUNCTION public.upload_finish_ready(text, bigint, text, text, timestamptz) TO gideon_worker;

-- Only one anchor kind can decide a document's type. A workbook row
-- carries the sheet name's range even when the row itself is hidden.
WITH inferred AS (
    SELECT a.doc_id,
        CASE min(a.kind)
            WHEN 'pdf_page' THEN 'pdf'
            WHEN 'paragraph' THEN 'word'
            WHEN 'sheet_row' THEN CASE WHEN bool_or(a.attrs ? 'name') THEN 'excel' ELSE 'delimited' END
        END AS file_type
    FROM documents AS d
    JOIN anchors AS a ON a.doc_id = d.doc_id
    WHERE d.profile = 'matter' AND d.status = 'ready' AND d.file_type IS NULL
        AND a.kind IN ('pdf_page', 'paragraph', 'sheet_row')
    GROUP BY a.doc_id
    HAVING count(DISTINCT a.kind) = 1
)
UPDATE documents AS d
SET file_type = inferred.file_type
FROM inferred
WHERE d.doc_id = inferred.doc_id AND d.file_type IS NULL;
