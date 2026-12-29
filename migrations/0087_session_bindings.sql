-- Commit after each file so one binding's room lock never precedes
-- the next document lock. Only binding_open takes row locks here.

CREATE OR REPLACE FUNCTION public.session_bind(p_chat_id text, p_file_id text, p_added_by text)
RETURNS TABLE (doc_id text, state text)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_status text;
BEGIN
    IF p_chat_id IS NULL OR p_chat_id !~ '^[A-Za-z0-9_-]{1,128}$' THEN
        RAISE EXCEPTION 'invalid chat id';
    END IF;
    IF p_file_id IS NULL OR p_file_id !~ '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$' THEN
        RAISE EXCEPTION 'invalid upload file id';
    END IF;
    IF p_added_by IS NULL OR p_added_by !~ '^[A-Za-z0-9_-]{1,128}$' THEN
        RAISE EXCEPTION 'invalid adder id';
    END IF;

    SELECT d.doc_id, d.status INTO doc_id, v_status
    FROM public.owui_files AS f JOIN public.documents AS d ON d.doc_id = f.doc_id
    WHERE f.file_id = p_file_id AND d.profile = 'matter';
    IF NOT FOUND THEN
        state := 'unrecorded';
    ELSIF v_status = 'processing' THEN
        state := 'processing';
    ELSIF v_status = 'ready' THEN
        BEGIN
            state := public.binding_open('session:' || p_chat_id, doc_id, p_added_by);
        EXCEPTION
            WHEN raise_exception THEN
                IF SQLERRM <> 'binding room unread' THEN
                    RAISE;
                END IF;
                state := 'unread';
        END;
    ELSE
        state := 'failed';
    END IF;
    RETURN NEXT;
END;
$function$;

CREATE OR REPLACE FUNCTION public.session_binding_states(p_chat_id text, p_doc_ids text[])
RETURNS TABLE (doc_id text, state text)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    SELECT b.doc_id, b.state FROM public.kb_documents AS b
    WHERE b.kb_id = 'session:' || p_chat_id AND b.doc_id = ANY(p_doc_ids);
$function$;

ALTER FUNCTION public.session_bind(text, text, text) OWNER TO gideon;
ALTER FUNCTION public.session_binding_states(text, text[]) OWNER TO gideon;
REVOKE ALL ON FUNCTION public.session_bind(text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.session_binding_states(text, text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.session_bind(text, text, text) TO gideon_upload;
GRANT EXECUTE ON FUNCTION public.session_binding_states(text, text[]) TO gideon_upload;
