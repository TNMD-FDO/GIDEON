-- Metrics and session readers can inspect the search room reading. Only the
-- metrics reader needs room_left for status and alerts. It reads its argument alone.
-- The runner may see this migration again under a renumbered stem.

GRANT SELECT ON TABLE public.search_room TO gideon_ro_metrics, gideon_ro_session;
GRANT EXECUTE ON FUNCTION public.room_left(public.search_room) TO gideon_ro_metrics;
