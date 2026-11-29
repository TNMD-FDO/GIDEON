# Research turn fixtures

- `courts.json` supplies the route's court names and geography and the installed courts for the fictitious pinned lockfile.
- `embedding-batch.json` supplies a five-input embeddings reply with fictitious vectors at the release width.
- `legal-prompt.json` records a fictitious Legal turn with its citation-bearing history, expected name-only answer, evidence with court-file names, retrieval provenance, question, and assembled messages.
- `passages-mget.json` supplies passage text, section types, document IDs, and token counts for three chunks, plus one missing chunk.
- `plan-completion.json` supplies a non-streamed engine completion for the fictitious follow-up, with the plan encoded in the assistant message.
- `query-plan.json` records the version, earlier user messages, and current message for a fictitious follow-up, along with the whole planner request.
- `rerank-under-floor.json` scores the endpoint fixture's four candidates below the release abstention floor.
