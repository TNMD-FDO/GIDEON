-- Record the bound that ended a parse on its document's row.
-- The named reason lets a later upload return the same refusal.

ALTER TABLE documents
    DROP CONSTRAINT documents_failure_reason_check,
    ADD CONSTRAINT documents_failure_reason_check CHECK (failure_reason IN (
        'no-text', 'unparseable', 'empty', 'illegible', 'interrupted',
        'deadline', 'undecodable', 'memory', 'cpu', 'wall', 'written',
        'scratch', 'processes', 'pages', 'nesting'
    ));
