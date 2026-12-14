-- Claims rows carry identifiers, role ids, dates, and verdicts. A row never
-- holds a claim's text, a passage, an answer, or a reason.
-- IF NOT EXISTS lets a renumbered file run again after an earlier apply.

CREATE TABLE IF NOT EXISTS panel_claims (
    sitting uuid NOT NULL,
    kind text NOT NULL CHECK (kind IN ('sitting', 'rehearsal')),
    at timestamptz NOT NULL DEFAULT now(),
    sat_on date NOT NULL,
    packet_digest text NOT NULL,
    ordinal integer NOT NULL CHECK (ordinal >= 1),
    run_id uuid NOT NULL,
    run_started_at timestamptz NOT NULL,
    product_version text NOT NULL,
    stack text NOT NULL CHECK (stack IN ('production', 'ci')),
    case_id text NOT NULL,
    repeat integer NOT NULL CHECK (repeat >= 1),
    claim integer NOT NULL CHECK (claim >= 1),
    part text NOT NULL CHECK (part IN ('random', 'failure-enriched')),
    reader text NOT NULL,
    reader_verdict text NOT NULL CHECK (reader_verdict IN ('supported', 'unsupported')),
    judge_verdict text NOT NULL CHECK (judge_verdict IN ('supported', 'unsupported')),
    support_prompt text NOT NULL,
    PRIMARY KEY (packet_digest, ordinal, run_started_at)
) PARTITION BY RANGE (run_started_at);

CREATE OR REPLACE FUNCTION panel_claims_ensure_partition(moment timestamptz)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    month_start timestamptz := date_trunc('month', moment);
    month_end timestamptz := month_start + interval '1 month';
    partition_name text := format('panel_claims_%s', to_char(month_start, 'YYYYMM'));
BEGIN
    EXECUTE format(
        'CREATE TABLE IF NOT EXISTS public.%I PARTITION OF public.panel_claims '
        'FOR VALUES FROM (%L) TO (%L)',
        partition_name,
        month_start,
        month_end
    );
END;
$function$;

ALTER FUNCTION panel_claims_ensure_partition(timestamptz) OWNER TO gideon;
REVOKE ALL ON FUNCTION panel_claims_ensure_partition(timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION panel_claims_ensure_partition(timestamptz) TO gideon_eval;
GRANT INSERT ON TABLE panel_claims TO gideon_eval;
GRANT SELECT ON TABLE panel_claims TO gideon_ro_metrics;
GRANT SELECT ON TABLE panel_claims TO gideon_ro_session;
