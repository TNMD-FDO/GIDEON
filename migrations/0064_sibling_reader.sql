-- The CI sibling reads the public corpus through a dedicated role.
-- The runner may see this migration again under a renumbered stem.

SET LOCAL lock_timeout = '5s'; -- exempt: a refusal's bound on a schema lock, not a tuned figure.

GRANT USAGE ON SCHEMA public TO gideon_ro_sibling;
GRANT SELECT ON TABLE documents, opinions, sections, section_authors,
    anchors, citations, citation_signals, chunks TO gideon_ro_sibling;

ALTER TABLE documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE sections ENABLE ROW LEVEL SECURITY;
ALTER TABLE anchors ENABLE ROW LEVEL SECURITY;
ALTER TABLE chunks ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS all_rows ON documents;
CREATE POLICY all_rows ON documents AS PERMISSIVE FOR ALL TO PUBLIC
    USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS sibling_public_rows ON documents;
CREATE POLICY sibling_public_rows ON documents AS RESTRICTIVE FOR ALL TO gideon_ro_sibling
    USING (profile IN ('caselaw', 'authority'));

DROP POLICY IF EXISTS all_rows ON sections;
CREATE POLICY all_rows ON sections AS PERMISSIVE FOR ALL TO PUBLIC
    USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS sibling_public_rows ON sections;
CREATE POLICY sibling_public_rows ON sections AS RESTRICTIVE FOR ALL TO gideon_ro_sibling
    USING (EXISTS (
        SELECT 1 FROM public.documents AS d
        WHERE d.doc_id = sections.doc_id AND d.profile IN ('caselaw', 'authority')
    ));

DROP POLICY IF EXISTS all_rows ON anchors;
CREATE POLICY all_rows ON anchors AS PERMISSIVE FOR ALL TO PUBLIC
    USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS sibling_public_rows ON anchors;
CREATE POLICY sibling_public_rows ON anchors AS RESTRICTIVE FOR ALL TO gideon_ro_sibling
    USING (EXISTS (
        SELECT 1 FROM public.documents AS d
        WHERE d.doc_id = anchors.doc_id AND d.profile IN ('caselaw', 'authority')
    ));

DROP POLICY IF EXISTS all_rows ON chunks;
CREATE POLICY all_rows ON chunks AS PERMISSIVE FOR ALL TO PUBLIC
    USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS sibling_public_rows ON chunks;
CREATE POLICY sibling_public_rows ON chunks AS RESTRICTIVE FOR ALL TO gideon_ro_sibling
    USING (EXISTS (
        SELECT 1 FROM public.documents AS d
        WHERE d.doc_id = chunks.doc_id AND d.profile IN ('caselaw', 'authority')
    ));
