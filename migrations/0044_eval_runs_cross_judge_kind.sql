ALTER TABLE eval_runs
    DROP CONSTRAINT IF EXISTS eval_runs_kind_check;

ALTER TABLE eval_runs
    ADD CONSTRAINT eval_runs_kind_check CHECK (kind IN (
        'smoke', 'nightly', 'weekly-off', 'decision',
        'candidate', 'engine-verify', 'manual', 'cross-judge'
    ));

COMMENT ON CONSTRAINT eval_runs_kind_check ON public.eval_runs IS
    'Cross-judge rows are written by gideon_eval from eval cross-judge.';
