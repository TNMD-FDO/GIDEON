-- The turn reads the parent answer's cited passages and held thread.

GRANT SELECT ON TABLE turn_log TO gideon_ro_turn;

CREATE INDEX IF NOT EXISTS turn_log_chat_message_idx ON public.turn_log (chat_id, message_id)
    WHERE chat_id IS NOT NULL AND message_id IS NOT NULL;
