-- The turn's _SIBLINGS_SQL and the measure's _SIBLINGS_SQL look up sibling
-- clusters by court, decided date, and the digits of the docket.

CREATE INDEX IF NOT EXISTS opinions_case_digits_idx ON public.opinions
    (court, decided_date, regexp_replace(COALESCE(docket, ''), '[^0-9]', '', 'g'));
