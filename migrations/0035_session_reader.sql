-- The session reader can read the same tables as the metrics reader.
-- Grant both roles access in each migration that adds a table for them.
-- The session reader holds no predefined role.
GRANT USAGE ON SCHEMA public TO gideon_ro_session;
GRANT SELECT ON TABLE
    audit_log,
    guardrail_trips,
    eval_runs,
    eval_results,
    upstream_observations,
    corpus_lockfiles,
    source_snapshots,
    lockfile_sources,
    documents,
    opinions,
    sections,
    anchors,
    citations,
    citation_signals,
    search_turns,
    chunks,
    index_generations,
    chunk_embeddings,
    known_overruled,
    build_reports,
    dupe_clusters,
    dupe_members,
    cluster_treatment,
    generation_documents,
    stage_counts,
    generation_gold,
    maintenance_window_events,
    turn_log
TO gideon_ro_session;
