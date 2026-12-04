-- A pattern signal can name the citation of the decision that acted.
-- Existing signals keep a null actor. This migration is forward-only.

ALTER TABLE citation_signals ADD COLUMN actor_citation_id text;

ALTER TABLE citation_signals
    ADD FOREIGN KEY (actor_citation_id, pipeline)
        REFERENCES citations (citation_id, pipeline),
    ADD CONSTRAINT citation_signals_actor_check CHECK (
        actor_citation_id IS NULL
        OR (signal_source = 'pattern' AND actor_citation_id <> citation_id)
    );
