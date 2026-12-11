# Engine verification Research streams

Each `research-<id>.sse` is an authored, fictitious generator response for the case with that id in the [engine verification sample](../../../eval/engine-verify/sample.yaml). The replay tests send the case's frozen evidence through the Research route and feed the released answer and recorded counts to the verification check.

Write the stream as Chat Completions `data:` events with the usual opening, content deltas, stop, and `[DONE]` records. Use the case's passage order for `[SRC:n]` tags. Every passage used needs a cited sentence, and a later mention of a passage from the same opinion exercises the short citation form.

When a case is superseded, give the replacement a new sample id and author a new `research-<new-id>.sse` for it. Keep each stream tied to the case and passage order it was written for.
