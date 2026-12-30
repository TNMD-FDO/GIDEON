-- The Grafana reader reads the upload deadline hits, as the metrics reader does,
-- for the rule and the chart that show an upload which reached its deadline.
GRANT SELECT ON TABLE public.upload_deadline_hits TO gideon_ro_grafana;
