-- The Grafana reader can read the same tables as the metrics reader.
-- Grant both roles access in each migration that adds a table for them.
-- The Grafana reader holds no predefined role.
GRANT USAGE ON SCHEMA public TO gideon_ro_grafana;
GRANT SELECT ON TABLE
    anchors,
    audit_log,
    build_reports,
    chunk_embeddings,
    chunks,
    citation_signals,
    citations,
    cluster_treatment,
    corpus_lockfiles,
    documents,
    dupe_clusters,
    dupe_later_copies,
    dupe_members,
    eval_results,
    eval_runs,
    generation_documents,
    generation_gold,
    guardrail_trips,
    index_generations,
    known_overruled,
    lockfile_sources,
    maintenance_window_events,
    opinions,
    panel_claims,
    panel_grades,
    search_turns,
    section_authors,
    section_forms,
    sections,
    source_snapshots,
    stage_counts,
    turn_log,
    upstream_observations
TO gideon_ro_grafana;
