-- Panel rows carry identifiers, role ids, dates, and grades, never a question,
-- an answer, a passage, or a judge reason. Corrections are appended later.
-- IF NOT EXISTS lets a renumbered file run again after an earlier apply.

CREATE TABLE IF NOT EXISTS panel_grades (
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
    part text NOT NULL CHECK (part IN ('random', 'failure-enriched')),
    reader text NOT NULL,
    reader_grade integer NOT NULL CHECK (reader_grade BETWEEN 0 AND 3),
    judge_grade integer NOT NULL CHECK (judge_grade BETWEEN 0 AND 3),
    judge_prompt text NOT NULL,
    PRIMARY KEY (packet_digest, ordinal, run_started_at)
) PARTITION BY RANGE (run_started_at);

ALTER TABLE eval_runs
    ADD COLUMN IF NOT EXISTS kept_lines integer,
    ADD COLUMN IF NOT EXISTS kept_sha256 text;

CREATE OR REPLACE FUNCTION panel_grades_ensure_partition(moment timestamptz)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    -- Use the same month boundaries as eval_results_ensure_partition.
    month_start timestamptz := date_trunc('month', moment);
    month_end timestamptz := month_start + interval '1 month';
    partition_name text := format('panel_grades_%s', to_char(month_start, 'YYYYMM'));
BEGIN
    EXECUTE format(
        'CREATE TABLE IF NOT EXISTS public.%I PARTITION OF public.panel_grades '
        'FOR VALUES FROM (%L) TO (%L)',
        partition_name,
        month_start,
        month_end
    );
END;
$function$;

ALTER FUNCTION panel_grades_ensure_partition(timestamptz) OWNER TO gideon;
REVOKE ALL ON FUNCTION panel_grades_ensure_partition(timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION panel_grades_ensure_partition(timestamptz) TO gideon_eval;
GRANT INSERT ON TABLE panel_grades TO gideon_eval;
GRANT SELECT ON TABLE panel_grades TO gideon_ro_metrics;
GRANT SELECT ON TABLE panel_grades TO gideon_ro_session;
