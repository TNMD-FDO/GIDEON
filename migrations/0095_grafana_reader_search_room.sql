-- The Grafana reader reads the citation picks and the search room, as the
-- metrics reader does, and computes the room left for the rule that pages on
-- low room. room_left reads its argument alone.
GRANT SELECT ON TABLE public.citation_picks, public.search_room TO gideon_ro_grafana;
GRANT EXECUTE ON FUNCTION public.room_left(public.search_room) TO gideon_ro_grafana;
