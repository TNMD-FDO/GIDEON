-- The turn's opinion read looks up sibling clusters by court, docket, and date.

CREATE INDEX IF NOT EXISTS opinions_case_idx ON public.opinions (court, docket, decided_date);
