-- A rule's pick stands beside the immutable edge. Each rule writes once.
CREATE TABLE IF NOT EXISTS citation_picks (
    citation_id text NOT NULL,
    pipeline text NOT NULL,
    doc_id text NOT NULL REFERENCES documents(doc_id),
    to_cluster bigint NOT NULL,
    rule text NOT NULL CHECK (rule ~ '^[a-z][a-z0-9_/-]*@[1-9][0-9]*$'),
    picked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (citation_id, pipeline, rule),
    FOREIGN KEY (citation_id, pipeline) REFERENCES citations (citation_id, pipeline)
);

CREATE INDEX IF NOT EXISTS citation_picks_to_cluster_idx ON citation_picks (to_cluster);
CREATE INDEX IF NOT EXISTS citation_picks_doc_id_idx ON citation_picks (doc_id);

-- A pick is a case-law row, refused for a document outside the case-law profiles. The function is
-- 0084's own definition, replaced unchanged, so this table's trigger stands on a schema that lacks it.
CREATE OR REPLACE FUNCTION public.case_law_only_row()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM public.documents
        WHERE doc_id = NEW.doc_id AND profile IN ('caselaw', 'authority')
    ) THEN
        RAISE EXCEPTION '% requires a caselaw or authority document', TG_TABLE_NAME
            USING ERRCODE = 'PGC01';
    END IF;
    RETURN NEW;
END;
$function$;

ALTER FUNCTION public.case_law_only_row() OWNER TO gideon;
REVOKE ALL ON FUNCTION public.case_law_only_row() FROM PUBLIC;

CREATE OR REPLACE TRIGGER case_law_only_row
BEFORE INSERT OR UPDATE OF doc_id ON public.citation_picks
FOR EACH ROW EXECUTE FUNCTION public.case_law_only_row();

GRANT SELECT, INSERT ON TABLE citation_picks TO gideon_worker;
GRANT SELECT ON TABLE citation_picks TO gideon_ro_turn;
GRANT SELECT ON TABLE citation_picks TO gideon_ro_metrics;
GRANT SELECT ON TABLE citation_picks TO gideon_ro_session;
GRANT SELECT ON TABLE citation_picks TO gideon_ro_sibling;
