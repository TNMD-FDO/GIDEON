-- The latest later copy of a passage is derived per generation.

CREATE TABLE IF NOT EXISTS dupe_later_copies (
    gen_id text NOT NULL REFERENCES index_generations(gen_id) ON DELETE CASCADE,
    chunk_id text NOT NULL CHECK (chunk_id ~ '^[0-9a-f]{64}$'),
    later_chunk_id text NOT NULL CHECK (later_chunk_id ~ '^[0-9a-f]{64}$'),
    later_precedential text NOT NULL CHECK (later_precedential IN (
        'published', 'unpublished', 'unknown'
    )),
    PRIMARY KEY (gen_id, chunk_id),
    CHECK (chunk_id <> later_chunk_id)
);

GRANT SELECT, INSERT, DELETE ON TABLE dupe_later_copies TO gideon_worker;
GRANT SELECT ON TABLE dupe_later_copies TO gideon_ro_metrics, gideon_ro_session, gideon_ro_turn;

-- exempt: this one-time fill is bounded within the apply window.
SET LOCAL statement_timeout = '15min';

WITH eligible AS MATERIALIZED (
    SELECT g.gen_id, g.pipeline
    FROM index_generations AS g
    WHERE g.clustered_at IS NOT NULL
      AND g.state IN ('built', 'live')
      AND NOT (g.counts ? 'cluster_later_copies')
      AND EXISTS (
          SELECT 1 FROM generation_documents AS d WHERE d.gen_id = g.gen_id
      )
      AND NOT EXISTS (
          SELECT 1
          FROM generation_documents AS d
          WHERE d.gen_id = g.gen_id
            AND NOT EXISTS (SELECT 1 FROM opinions AS o WHERE o.doc_id = d.doc_id)
      )
    FOR NO KEY UPDATE OF g
),
manifest AS (
    SELECT DISTINCT g.gen_id, g.pipeline, d.doc_id
    FROM eligible AS g
    JOIN generation_documents AS d ON d.gen_id = g.gen_id
),
opinion_keys AS MATERIALIZED (
    SELECT o.gen_id, o.pipeline, o.doc_id, o.court, o.decided_date, o.precedential,
           ARRAY[o.digits] || ARRAY(
               SELECT DISTINCT found.parts[1]
               FROM regexp_matches(o.docket, '[0-9]+(?:-+[0-9]+)+', 'g') AS found(parts)
           ) AS docket_keys
    FROM (
        SELECT d.gen_id, d.pipeline, o.doc_id, o.court, o.decided_date, o.precedential,
               o.docket, regexp_replace(o.docket, '[^0-9]', '', 'g') AS digits
        FROM manifest AS d
        JOIN opinions AS o ON o.doc_id = d.doc_id
        WHERE NOT o.decided_date_is_approximate AND o.docket IS NOT NULL
    ) AS o
    WHERE o.digits <> ''
),
keyed_members AS MATERIALIZED (
    SELECT o.gen_id, k.cluster_id, o.court, docket.value COLLATE "C" AS docket_key,
           o.doc_id, o.decided_date, o.precedential, c.chunk_id, c.ordinal
    FROM opinion_keys AS o
    JOIN chunks AS c ON c.doc_id = o.doc_id AND c.pipeline = o.pipeline
    LEFT JOIN dupe_members AS m ON m.gen_id = o.gen_id AND m.content_hash = c.content_hash
    JOIN dupe_clusters AS k
      ON k.gen_id = o.gen_id AND k.cluster_id = COALESCE(m.cluster_id, c.content_hash)
     -- A cluster within one opinion pairs nothing.
     AND k.opinion_count > 1
    CROSS JOIN LATERAL unnest(o.docket_keys) AS docket(value)
),
latest_by_key AS (
    -- Digits keys have no hyphen and docket numbers always have one. Each key
    -- gets one winner before the join. All chunks of a document share its date,
    -- so a key whose winner is on the same date has no later candidate.
    SELECT DISTINCT ON (gen_id, cluster_id, court, docket_key)
           gen_id, cluster_id, court, docket_key, doc_id, decided_date, precedential, chunk_id, ordinal
    FROM keyed_members
    ORDER BY gen_id, cluster_id, court, docket_key, decided_date DESC, doc_id COLLATE "C" ASC, ordinal ASC
),
inserted AS (
    INSERT INTO dupe_later_copies (gen_id, chunk_id, later_chunk_id, later_precedential)
    SELECT DISTINCT ON (earlier.gen_id, earlier.chunk_id)
           earlier.gen_id, earlier.chunk_id, later.chunk_id, later.precedential
    FROM keyed_members AS earlier
    JOIN latest_by_key AS later USING (gen_id, cluster_id, court, docket_key)
    WHERE later.decided_date > earlier.decided_date
      AND later.doc_id <> earlier.doc_id
    ORDER BY earlier.gen_id, earlier.chunk_id,
             later.decided_date DESC, later.doc_id COLLATE "C" ASC, later.ordinal ASC
    RETURNING gen_id
),
inserted_counts AS (
    SELECT gen_id, COUNT(*) AS copies FROM inserted GROUP BY gen_id
)
UPDATE index_generations AS g
SET counts = g.counts || jsonb_build_object('cluster_later_copies', COALESCE(n.copies, 0))
FROM eligible AS e
LEFT JOIN inserted_counts AS n ON n.gen_id = e.gen_id
WHERE g.gen_id = e.gen_id;
