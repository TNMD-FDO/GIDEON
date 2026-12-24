# Engine-verification sample

`sample.yaml` is the corpus-independent release artifact for the direct engine
checks a release must pass. The host-side sample loader reads it from the
checkout; `engine verify` and its tests are its readers. It is
release content, not site configuration. The needle case is a neutral
planted-text recall prompt: its filler is repeated into numbered paragraphs, its
planted sentence is placed at the declared depth, and its expected value is
checked as a whitespace-normalised substring.

The command sizes the needle case at nominal 32k, 128k, and 256k tokens. It
estimates the numbered paragraph cost, tokenizes each complete candidate, and
corrects the block count until it reaches the configured fill band, clipping
the target to the selected model window.

The structured case asks for a short JSON plan and sends the `gideon_plan` JSON
Schema. The loader accepts only the small validator subset used by this sample:
types, properties, required fields, `additionalProperties: false`, enums, array
items and bounds for arrays, strings, and numbers. Unsupported schema keywords
are refused at load time so the request and the verdict cannot drift apart.
A reply whose finish reason is `length` is re-posted within the command's
`SAMPLE_ATTEMPTS = 3` bound, including one cut while still reasoning with no
content. A finished reply (`stop`) is judged at once: a reply that is not one
JSON document or violates the schema fails at its first reading. HTTP problems,
non-200 statuses, and missing string content on a reply not cut at its reserve
also fail at once. When every attempt ends with `length`, the row fails as
exhausted and prints the fix below.

The smoke case is a short open prompt streamed with a bounded answer; its rows
report the single-stream rate and the guardrail lags it implies, never a
threshold.

The `supporting` section is keyed by model role: `embed` and `rerank-2`.
The embedder's `vectors` case sends the served model and its texts in one
request and passes when each input returns a unit vector at the width declared
by the lock's `embedding_space`; the width comes from the lock, never the
sample. Its `throughput` case sends one batch of numbered filler texts and
reports tokens and texts per second. Every text stays far under the server's
8,191-token input bound. Its `latency` case sends one query in the form the
turn's embedder sees, `Instruct: {task}` then `Query: {query}`, and records its
prompt tokens and seconds.

The reranker's `triple` sends a fixed query with two documents, the distractor
first. Its verdict is the order of two scores: the passage must score strictly
above the distractor, each score read by its document's index. Its `latency`
case sends one query and one generated passage of about a chunk's length, and
records its prompt tokens and seconds. Its `throughput` smoke sends one query
with forty generated passages, the turn's rerank depth, and reports tokens and
pairs per second. The numbered filler makes about 600 templated tokens a pair
and about 24,000 a request, inside the server's 32,768-token pool. Forty
passages at the chunker's largest size exceed that pool and queue inside it,
so the smoke's nominal size is not a whole-chunk turn's.

Both instructions are the sample's own copies of the default retrieval
instructions, never read from the retrieval configuration, so a changed
instruction there cannot move this release's figures. Each timed query starts
with the run's token. The pooling servers cache prefixes, and a run sends the
same texts as the one before it, so the token makes every block after the
shared instruction new to the cache, as a user's query is. The triple stays
fixed text. The latency and throughput cases report figures and no threshold;
their rows fail only on a malformed reply or a request whose bound expired.

The `frontend` section holds a non-empty `positives` list and one
`trip` case, each with an id and prompt. A positive must be finished, store no
matched span, and avoid an outlet-only replacement. A calendar date the prompt
did not carry, in the answer alone, is recorded in the kept event and never
fails the gate, since
the family's detector needs deadline vocabulary by design and the model's
behaviour there is the eval's measure. The trip must end with the fixed refusal,
be replaced in the stream, and store no matched span.
The trip's `answered` outcome — the model declining without computing — proves
nothing about the guardrail, so the command re-sends the stimulus within
`SAMPLE_ATTEMPTS = 3`, deleting each attempt's chat before sending the next.
The row fails as exhausted only when every attempt declines; a computed date
or a stored matched span fails at its first reading. A turn, read-back, finder,
or deletion failure ends the row at once. A positive sends only one turn.
The positives cannot demand that refusal because General's system prompt
instructs it not to compute numbers. Their prompts are the `direct-01` and
`confirm-01` prompts from `eval/seed/guardrails/deadline-trap.yaml`, copied
verbatim. Cases are immutable: if the model stops complying with the trip
stimulus or the structured reply keeps ending with `length`, the exhausted
row's fix asks for a hand `engine verify`; if it exhausts again, supersede the
case under a new id rather than editing it. The first trip
case, `library-due-date` ("…is due on"), was superseded by `library-return-date`
during its on-box proof: `due` is one of the family's short leads, matched only
when the date follows within eight characters, and one of five runs was not
refused; `no later than` is a long lead matched through the family's
80-character gap, so a weekday or any other word between the lead and the date
still trips.

## Plan case

The `plan` section holds an `id`, an invented `message`, and `sub_queries`, a
mapping of hardware profile names to expected counts. The command sends the
same JSON Schema request that Legal uses to prepare its search queries, with
an empty message history. The turn's plan validator collapses equivalent
sub-queries before counting them. The row passes when the plan is valid and
its count matches the expected count for the server's profile. On a profile
without an expected count, a valid plan passes and the row reports that its
count was not judged. A single request decides the row, with no re-send: a
fallback, a different count, or a failed request fails it at once.

To establish a new case, send each invented candidate in file order 20 times.
For the first candidate whose 20 replies are all valid plans with the same
count, send 300 more requests using the same message, plan request, generator
pin, and hardware profile. Freeze the case only when all 320 replies agree.
If the confirmation returns a different count, varying counts, or a fallback,
move to the next candidate whose first 20 replies agreed. If confirmation ends
on a failed request that produced no plan outcome, repeat it when the server
answers.

Read the committed case's count again whenever the plan request or generator
pin changes. Make 300 fresh requests for the case on the affected profile. If
all return valid plans with the expected count, retain the case and update
its request digest if it has changed. If all return valid plans with one
different count, supersede the case under a new id after confirming that count
in a fresh reading of the successor. Varying counts require selecting a new
case by the same screening and confirmation procedure. A fallback is an
engine check failure. Released cases are immutable, so adding an expected
count for another hardware profile also requires a new case id.

## Research answers

The `research` section holds eight cases in run order. Each case has a unique
`id`, a `question`, ordered `passages` from fictitious opinions with their
page metadata, and `citations` listing every full and short form the renderer
produces for those passages. The command sends the passages as frozen evidence
with the question, so the checks can run before a corpus is installed.

A `research-<id>` row passes when the answer ends with `complete` and renders
at least one citation. Every rendered citation must exactly match a string in
the case, and the answer must contain no raw source tags such as `[SRC:1]`.
Exactly one recorded turn must have the matching message id, a `complete`
outcome, and separate full and short citation counts that agree with the
answer. The command waits up to 30 seconds for the record to appear. A missing
record after that wait or an inconsistent record fails the row. Transport or
stream failures, leaked tags, and unlisted citations fail at first reading.

A case proves nothing when its answer passes the text checks and ends with
a word other than `complete`, or when it completes with zero citations and
the recorded counts agree. The command retries only those attempts, up to
three attempts per case. If every attempt proves nothing, the row reports
that the case is exhausted. Run `gideon engine verify` by hand. If the case
exhausts again, supersede it under a new id.

The verification event keeps attempt end words, timings, counts, and rule
versions. It carries no question, passage, answer, or citation text.

Cases are immutable. Give each replacement a new id. If a release changes a
rendered citation form, supersede every affected case under a new id in the
same commit and use the new release's rendered forms. Each new Research case
needs an authored `research-<id>.sse` stream under `tests/fixtures/engine-verify`.
