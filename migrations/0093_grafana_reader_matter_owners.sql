-- The Grafana reader reads the unowned-matters view, as the metrics reader does,
-- for the rule that pages on a matter whose owner has left.
GRANT SELECT ON TABLE public.unowned_matters TO gideon_ro_grafana;
