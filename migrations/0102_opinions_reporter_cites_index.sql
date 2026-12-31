-- The citation prior looks up clusters that share a reporter cite with a retrieved opinion.

CREATE INDEX IF NOT EXISTS opinions_reporter_cites_idx ON public.opinions USING gin (reporter_cites);
