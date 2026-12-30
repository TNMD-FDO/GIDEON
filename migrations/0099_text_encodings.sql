-- Record how the reader decoded a matter upload. Lock order is unchanged:
-- upload_finish_ready already holds the document row this function updates.

ALTER TABLE documents
    ADD COLUMN IF NOT EXISTS text_encoding text,
    ADD COLUMN IF NOT EXISTS text_encoding_assumed boolean,
    ADD COLUMN IF NOT EXISTS text_replaced integer,
    DROP CONSTRAINT IF EXISTS documents_text_encoding_check,
    ADD CONSTRAINT documents_text_encoding_check CHECK (
        (text_encoding IS NULL AND text_encoding_assumed IS NULL AND text_replaced IS NULL)
        OR (
            profile = 'matter' AND text_encoding IS NOT NULL
            AND text_encoding ~ '^[a-z][a-z0-9_-]{0,31}$'
            AND text_encoding_assumed IS NOT NULL AND text_replaced IS NOT NULL AND text_replaced >= 0
        )
    );

CREATE OR REPLACE FUNCTION public.upload_text_encoding(
    p_doc_id text, p_job_id bigint, p_encoding text, p_assumed boolean, p_replaced integer
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    UPDATE public.documents AS d
    SET text_encoding = p_encoding, text_encoding_assumed = p_assumed, text_replaced = p_replaced
    WHERE d.doc_id = p_doc_id AND d.profile = 'matter'
        AND d.status = 'ready' AND d.job_id = p_job_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'upload text encoding refused';
    END IF;
END;
$function$;

ALTER FUNCTION public.upload_text_encoding(text, bigint, text, boolean, integer) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.upload_text_encoding(text, bigint, text, boolean, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.upload_text_encoding(text, bigint, text, boolean, integer) TO gideon_worker;
