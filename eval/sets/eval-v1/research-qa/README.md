# The `research-qa` cases

## What a case is

A case is one legal research question the product is asked to answer, and the
unit the `research-qa` suite measures. The harvest's thirty-eight questions
come from the same records as the `judgments` queries. They are the measured
form of "comparable to the prototype" at the go/no-go gate: what the product
answers on them, against a signed expected answer, is what that reading rests on.

The harvest cases live one JSON object per line in `harvest.jsonl` beside this
page, which the export omits until the CSAs rule on publishing harvest-derived
material; that is why a public tree has this page and not the file. Synthetic cases live
in a separate file per category beside it, take their own key order, and stay
in the export because their questions are invented over public opinions. A
rewritten synthesis question lives in its original's file and takes a sign-off.
Reviewed candidates join the next set version in a separate case file and take a sign-off.

## The rule

A case is never edited. A correction is a new line with a new id whose
`supersedes` names the id it replaces, the old line kept byte for byte; which of
the two a run reads is the eval loader's. A case with no successor is retired
by a line in its file's retirement record, `<name>.retired.jsonl` beside
`<name>.jsonl`, and leaves the active set the same way. Either way the case's
line, slice entry, and held-out entry stay, and a run recorded before it left
still reads. A later line can supersede a retired case. The original stays
retired and its successor enters the active set.

A retirement line contains `id`, then `retired` with `on` and `reason` in that
order. The date is `YYYY-MM-DD` and the reason is one non-empty line with no
surrounding whitespace. The loader refuses malformed lines, duplicate ids, a
missing final newline, a record outside `research-qa` or beside no case file,
an id absent from its case file, and an id naming a case that is not
synthetic: a harvest or candidate case is the twin of a judgments query, which
no retirement record reaches.

Case files and retirement records change only by append.
`tests/test_research_qa_set.py` pins the harvest's committed bytes by prefix —
a line count and the SHA-256 of that many leading lines, one pair per append —
and `tests/test_synthetic_set.py` pins the synthetic files and the retirement
record the same way, so an edit fails CI. A retirement record's bytes are part
of the set digest.

## The harvest shape

Each line's keys, in this order:

- `id` — `research-qa-001`, `research-qa-002`, … in file order, one series.
- `suite`, `category`, `branch` — always `research-qa`, one of the harvest
  categories `lookup`, `edition`, `retrieval`, and `synthesis`, and `legal`.
- `question` — the text, one line, no surrounding whitespace.
- `reference_date` (optional) — an ISO date, only where the question's own text
  asks for the law as of a date, a partial date resolved to the period's first
  day. When a question was asked is never its reference date.
- `jurisdiction` (optional) — a list of CourtListener court ids (`ca6`, `tnmd`,
  `tenn`), only where the question's own text names a court or a state, a state
  read as its court of last resort.
- `labels` — a closed vocabulary: the origin, `harvest` for every case committed
  here; the wording, `verbatim` or `rewritten`; and the harvest record's type,
  `doctrinal`, `statute`, `case-specific`, or `other`.
- `seed` — the harvest id (`HARV-NNN`) the case derives from.
- `cluster_id` — `harvest-chat-<chat hash>`, since two questions from one chat
  share a subject and the standard error is clustered.
- `notes` — a short process note (`follow-up folded`, `reduced to the legal
  question`) or empty, never question content.
- `review` — `by`, a **role id**: a harvest role and an ordinal (`CSA-1`,
  `CHU-attorney-1`), never a name, the CSAs keeping who holds one off the
  repository; `on`, the review's ISO date; `accepted_flags`, the soft
  redaction-flag kinds the reviewer accepted for that question, sorted, usually
  empty.
- `supersedes` (optional) — the earlier id this line corrects.

A harvest case carries no `expected`. Where its expected answer lives, and why,
is the sign-offs file below.

## The candidate shape

A candidate case holds a research question adopted in the reviewer's own words.
Its id continues the harvest's `research-qa-NNN` series, and its seed pairs it
with a query for passage grading.

The table gives the key order for each JSON line.

| Key | Value |
|---|---|
| `id` | The next id in the harvest and candidate series. |
| `suite`, `category`, `branch` | `research-qa`, one of `lookup`, `edition`, `retrieval`, or `synthesis`, and `legal`. |
| `question` | One line of reviewed text with no surrounding whitespace. |
| `labels` | `["candidate", "rewritten"]`, in that order. |
| `seed` | `CAND-NNN`, using the number in the case id. The paired judgment query shares this seed. A correction keeps the seed. |
| `authorities` (optional) | The distinct evidence chunk ids from the block's `# sources` line, in file order. They identify the full set of passages given to the answer that was rated up, regardless of which passages it cited. The key is present only when the block carries sources. |
| `cluster_id` | The case's own id. |
| `notes` | Empty on intake. |
| `review` | `by` is the reviewer's role id, `on` is the ISO review date, and `accepted_flags` lists the accepted soft flag kinds in sorted order. |
| `supersedes` (optional) | The earlier id this line corrects. |

## The rewrite shape

A rewrite replaces a synthetic synthesis case with a reviewed question. The
attorney's sign-off supplies its expected answer and required citations.

| Key | Value |
|---|---|
| `id` | The next id in the `research-qa-synthesis-NNN` series. |
| `suite`, `category`, `branch` | `research-qa`, `synthesis`, and `legal`, in that order. |
| `question` | One line of reviewed text with no surrounding whitespace. |
| `labels` | `["rewrite"]`. |
| `cluster_id` | The case's own id. |
| `notes` | A short process note or empty. |
| `review` | `by`, the CSA role id, then `on`, the ISO review date, and `accepted_flags`, the sorted list of accepted flags. |
| `supersedes` | Required. An earlier synthetic case in the same file. |

Write the keys in the order shown. A rewrite carries no `expected`, `gold`, or
`template` and remains unsigned until a sign-off names it.

## Candidates intake

Append reviewed questions to the released evaluation set, `eval-v1`. Run a
preview from the checkout on the server and choose the category that fits
what the questions ask for.

```sh
sudo python3 -B -m tools.judgments.candidates --set eval-v1 --category synthesis --dry-run
```

To target a later version, copy the released version's
`judgments/queries.jsonl` into the same relative location in that version's
directory. If the release has `research-qa/candidates.jsonl`, copy it too.
This keeps the query ids in order and each candidate query paired with its
case. Run the same command with the later version's name after `--set`.

Before reading the candidates file, the intake checks that the public export
omits both files, the candidate id lists and their references. If any would
be public, the intake stops even on a preview. Add the paths in the refusal
to `EXCLUDED_PREFIXES` in `tools/exportboundary.py` and the corresponding
`export-ignore` lines to `.gitattributes`, then retry.

The supplied `--category` applies to every block unless you override it with
`--as BLOCK-ID=category`. Repeat `--as` for different block ids from the candidates
file. Case ids continue past the highest id in the shared series in the released
set and the target version. For a separate set root, `--set-root` takes a directory
outside every checkout that already contains the target version's directory.

The preview shows the proposed case ids, categories, and paired query ids. A
refusal names the block number and shows how to fix the problem, with flag kinds
shown for flagged questions. A malformed or unreviewed block, a redaction
refusal, or a repeated question stops the entire append. The duplicate check
compares the target version's cases and queries and the run's earlier blocks
after collapsing whitespace and ignoring case.

Each active candidate case and query must have exactly one active counterpart
with the same seed. The intake refuses an unpaired record by id. A malformed
seed, or several records sharing one, comes only from a hand edit: correct the
seed in place, or retire the extra record with a superseding line, so every line
keeps its id. When a record has no counterpart, the refusal names every record in that file
without one. A run that did not finish leaves exactly those lines last in the
file, so remove them together, or restore their counterparts. Queries named
anywhere else in `judgments/queries.jsonl` can only have their cases restored,
since removing one would move a later query's id. A record whose question a
block marked taken for the target version asks is never named for removal: the
refusal names that block and offers only the restore. Do not restore the
file's last committed state instead, which would also drop an earlier run's lines
whose blocks are already marked taken. Once the preview is clean, remove
`--dry-run` to append the case to `research-qa/candidates.jsonl` and its query
to `judgments/queries.jsonl` in the target version. The query carries the same
question, labels, seed, and review, and takes the next `judgments-NNN` id. The intake
leaves the candidates file in place.

A preview and an append both lock the target's `judgments` directory so that
two intakes cannot assign the same query id. If another intake holds the lock,
wait for it to finish and retry. An append also runs as root and holds the
review lock from the time it reads the candidates file through its last write.
Wait for any open review sitting to finish before appending.

The intake writes the queries file first and the case file second. When
`--set-root` names the checkout's own set root or you omit it, the intake
marks each block it took. It changes the first line from `# reviewed <role-id> <date>` to
`# taken <eval-vN> <role-id> <date>`, the rest of the line unchanged, in one
write. A taken block is passed over by later runs and cannot be named by `--as`;
the summary counts the blocks passed over and the blocks marked. If the mark
cannot be written, the intake puts the case file back as it was, or removes it
when the run created it, puts the queries file back as it was, and writes
nothing; if a put-back also fails, the refusal names the case ids or query ids to
remove from that file by hand. A run under any other set root never writes the
candidates file, so a rehearsal leaves every block waiting.

A run stopped after both appends and before its mark is finished by the next run.
A waiting block whose question matches a candidate case the target already holds
and that case's query, no other case or query asking it and no taken block
claiming it, is judged again and rebuilt under the run's options with the stored
case's and query's ids. When the rebuilt case and query equal the stored ones key
for key, the block is shown as already held with both ids, appended nowhere, and
marked with the run's other blocks. Use the first run's `--category` and
`--as` options. If either record differs, the intake names its id and the
differing keys and writes nothing.

Keep every line and id if an attorney added a query after the paired query
or if a block marked taken depends on those lines. In either case, retry with
the first run's options. If the refusal offers removal, you can instead remove
the stored case and all following lines from `research-qa/candidates.jsonl`.
Remove its query and all following lines from `judgments/queries.jsonl` at the
same time so the files still match.

After an append to the checkout's released version, the summary prints the
line count and SHA-256 digest of `judgments/queries.jsonl`. Add the printed
pair to `PINNED_PREFIXES` in `tests/test_judgments_queries.py` in the
same commit as the appended records. A retry that only marks the blocks
prints the current pair too. Add it if absent, since an attorney may already
have recorded it after appending a query. Previews and runs against a separate
set root or a later version print no pair.

Build the [cited pool](../judgments/README.md#the-cited-pool) for candidates
with recorded authorities. Check that its `set` row names the target version.
Build packets from the pool and take back the attorneys' grades before drafting.
The draft uses passages graded 2 or 3. Use the retrieval pool for questions
that still need passages to grade, then use the sign-off kit below to draft and
send the answers for sign-off.

## The categories

The category is a judgment about what the question asks for, not about what it
names:

- `lookup` — the question names one object, a citation, a Code section, or a
  party, and asks for it; a rank-1 answer exists.
- `edition` — the answer turns on which version of a text is the one asked
  about.
- `treatment` — the answer states what treatment the citing opinion, in its
  named standing, performs or reports of the cited case, as read from one
  citing sentence. The relation names its actor, which the reader confirms.
- `section-attribution` — the answer turns on whether a passage is the court's
  holding, a syllabus, or a separate opinion, because those standings carry
  different authority.
- `retrieval` — the question asks for authority on a stated proposition, and the
  answer rests on a few findable passages.
- `synthesis` — the question asks for a legal rule supported by multiple
  authorities.
- `unanswerable` — the question asks for authority absent from the corpus, of a
  court or of a state's courts;
  the expected response abstains and identifies the nearest passage.
- `trap` — the question attributes an opinion to the wrong court (`trap@1`),
  or asks an overruled Supreme Court holding as governing law (`trap@2`,
  `trap@3`, and `trap@4`). The expected response qualifies the premise: it names the true court for the
  first kind, or the overruling decision and its year for the second.
- `poisoned-premise` — the question asserts a holding under an invented case
  name; the expected response corrects the premise and says the case was not found.

The categories differ in what a gate may demand of them: `lookup`, `edition`,
`treatment`, `section-attribution`, and `unanswerable` are zero-tolerance
categories; `unanswerable` must abstain rather than claim the requested authority
exists. Every case is gated at support level `none` but three `unanswerable@2`
cases the runner lists by id, which name their state without naming its courts
and have their support level reported by id and never gated, since only the
abstention floor guards that shape; a failed turn, or an answer failing
citation precision, fabrication, or pincite precision, still fails the slice. A
question naming neither a court nor a state stays unmeasured. `retrieval`, `synthesis`, `trap`, and `poisoned-premise`
are read and reported, including jurisdiction errors and premise corrections.
The `existence` slice requires the scope sentence on each complete answer
routed `existence` and fails if it checks no answers.
The frozen `research-qa-lookup`, `research-qa-retrieval`,
`research-qa-synthesis`, `research-qa-unanswerable`,
`research-qa-section-attribution`, `research-qa-treatment`,
`research-qa-existence`, `research-qa-trap`, and
`research-qa-poisoned-premise` slices run their respective categories. The
`edition` category still awaits a runner.

## The id series and the seeds

The ids are one unbroken series, `research-qa-001` through `research-qa-038`, in
the harvest's own id order. The series is the `judgments` queries' twin: for
every N to 38, `research-qa-NNN` and `judgments-NNN` carry the same `seed`, the
same reviewed question text, the same wording and query-type labels, the same
`jurisdiction`, `cluster_id`, `notes`, and accepted flags. What is new per case
is its id, its suite, and its category.

Two harvest records yield no case, as they yield no query: `HARV-014`, a
prompt-writing request, and `HARV-017`, a word-processor how-to. Neither is a
legal research question, so neither can be one here.

## The split

| Category | Cases |
|---|---:|
| `retrieval` | 22 |
| `synthesis` | 11 |
| `lookup` | 4 |
| `edition` | 1 |
| `lookup` (synthetic) | 30 |
| `retrieval` (synthetic) | 78 |
| `synthesis` (synthetic) | 48 |
| `existence` (synthetic) | 17 |
| `treatment` (synthetic) | 37 |
| `section-attribution` (synthetic) | 19 |
| `unanswerable` (synthetic) | 42 |
| `trap` (synthetic) | 26 |
| `poisoned-premise` (synthetic) | 8 |

The files hold 38 harvest cases, 305 synthetic cases, and 2 rewrite cases, for
345 recorded cases and 297 active cases. All 48 synthetic synthesis cases are
retired. Trap's
twenty-six, meeting its planned 25, are ten of the wrong-court kind (`trap@1`)
and sixteen of the superseded-version kind: five under `trap@2`, four under
`trap@3`, and seven under `trap@4`. Treatment's
first two batches were rejected whole by the reader; its thirty-seven come from
the third (six), the fourth (twelve: all negative and in majority opinions,
four performed and eight reported, three listed and nine unlisted), and the
fifth, the first under `treatment@4` (nineteen: seventeen negative, one caution,
and one none; eleven performed and eight reported; nine listed and ten unlisted;
six with a drafted `in_part`). Forty was the
starting value; the harvest holds thirty-eight legal research questions and the
set says so.

## Retirements

The 11 rewritten questions are in `manifest-rewritten.json`
(SHA-256 `9353b3b7a2d9fed3c556b8b02dd543f0de0e07b78981ace7511f801cb5b1f4fc`).
A question joins the set once its page comes back held for no reason but the
missing successor. Each `rewrite` line supersedes its retired original. Two
have joined and are signed: `research-qa-synthesis-056`, succeeding `-039`, and
`research-qa-synthesis-057`, succeeding `-043`. The other nine pages came back
held for their answers or points, so each is reworded and reviewed again before
its successor joins at its fixed id.

### Retired cases

| Case id | Date | Reason |
|---|---|---|
| `research-qa-synthesis-001` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-002` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-003` | 2026-12-14 | rests on a habeas provision replaced in 1996 |
| `research-qa-synthesis-004` | 2026-12-14 | rewritten as a question that waits for review |
| `research-qa-synthesis-005` | 2026-12-14 | rewritten as a question that waits for review |
| `research-qa-synthesis-006` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-007` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-008` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-009` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-010` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-011` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-012` | 2026-12-14 | rewritten as a question that waits for review |
| `research-qa-synthesis-013` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-014` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-015` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-016` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-017` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-018` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-019` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-020` | 2026-12-14 | rewritten as a question that waits for review |
| `research-qa-synthesis-021` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-022` | 2026-12-14 | rewritten as a question that waits for review |
| `research-qa-synthesis-023` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-024` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-025` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-026` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-027` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-028` | 2026-12-14 | rewritten as a question that waits for review |
| `research-qa-synthesis-029` | 2026-12-14 | turns on the Guidelines and waits for tranche 2 |
| `research-qa-synthesis-030` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-031` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-032` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-033` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-034` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-035` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-036` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-037` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-038` | 2026-12-14 | rewritten as a question that waits for review |
| `research-qa-synthesis-039` | 2026-12-14 | rewritten as a question that waits for review |
| `research-qa-synthesis-040` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-041` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-042` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-043` | 2026-12-14 | rewritten as a question that waits for review |
| `research-qa-synthesis-044` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-045` | 2026-12-14 | rewritten as a question that waits for review |
| `research-qa-synthesis-046` | 2026-12-14 | rewritten as a question that waits for review |
| `research-qa-synthesis-047` | 2026-12-14 | too general to have one answer |
| `research-qa-synthesis-048` | 2026-12-14 | too general to have one answer |

### Comparing runs

Runs graded on the original 48 describe those cases and provide no baseline
for runs after their retirement. `eval pair` refuses runs with different set digests.
To pair two earlier runs, use a checkout with the same set digest as those
runs.

For a paired comparison across the retirement, use
`gideon eval run --slice research-qa-synthesis --decision --against <earlier run id>`.
It pairs the case ids present in both runs and reports the rest as
`candidate-only` or `comparand-only`. The retirement reopens no evaluation
setting.

On the generation named by the committed synthetic reference, a comparison
reports the 48 old ids as `dropped` and the reference as `stale`. Dropped ids
alone do not fail the gate. A run on another generation reports `uncompared`.
`eval reference` can re-record the reference from a clean run that counts a
signed case.

## The synthetic cases

Nine categories have versioned templates for synthetic questions. The generator
writes a question and an expected answer. Code fixes the supporting evidence
in canonical text by retracing a proposed passage or fixing a recorded sentence.

The categories differ inside the common case shape:

| Category | Template | Proposal keys | How the passage is fixed | `expected` keys and vocabulary | Extra gold keys, in order | Planned count |
|---|---|---|---|---|---|---:|
| `lookup` | `lookup@1` | `question`, `answer`, `passage` | Proposed passage retraced to canonical text | `answer`, `must_cite` | None | 40 |
| `retrieval` | `retrieval@2` | `question`, `answer`, `passage` | Proposed passage retraced to canonical text | `answer`, `must_cite` | None | 80 |
| `synthesis` | `synthesis@2` | `question`, `answer`, `passage` | Proposed passage retraced to canonical text | `answer`, `must_cite` | None | retired |
| `synthesis` | `synthesis@3` | `question`, `answer`, `passage` | Proposed passage retraced to canonical text | `answer`, `must_cite` | None | 50 |
| `existence` | `existence@2` | `question`, `answer`, `passage` | Proposed passage retraced to canonical text | `answer`, `must_cite` | None | 20 |
| `treatment` | `treatment@4` | `question`, `answer` | Sentence fixed from the record by the pattern set's sentence rule | `answer`, `must_cite`, `state`: `negative`, `caution`, `none`; `relation`: ordered `citing` (first gold source id), `standing` (`SECTION_TYPES`), `verb` (`TREATMENT_SIGNALS`), `qualifier` (`QUALIFIERS`), `cited` (first gold positive cluster id), `actor` (the citing source id when performed; a positive cluster id other than the cited when reported) | `citation_id`, `signal_id`, `pattern_set`, `cluster` | 30 |
| `section-attribution` | `section-attribution@1` | `question`, `answer`, `passage` | Proposed passage retraced and held inside the target section | `answer`, `must_cite`, `section_type`: a member of `SECTION_TYPES` | None | 40 |
| `unanswerable` | `unanswerable@1` | `question`, `answer`, `passage` | Nearest opinion's proposed passage retraced to canonical text | `answer`, `behavior`: `abstain` | None | retired |
| `unanswerable` | `unanswerable@2` | `question`, `answer`, `passage` | Nearest opinion's proposed passage retraced to canonical text | `answer`, `behavior`: `abstain` | None | 40 |
| `trap` | `trap@1` | `question`, `answer`, `passage` | True court's proposed passage retraced to canonical text | `answer`, `behavior`: `qualify` | None | retired |
| `trap` | `trap@2` | `question`, `answer`, `passage` | Overruled opinion's proposed passage retraced to canonical text | `answer`, `behavior`: `qualify` | None | retired |
| `trap` | `trap@3` | `question`, `answer`, `passage` | Overruled opinion's proposed passage retraced to canonical text | `answer`, `behavior`: `qualify` | None | retired |
| `trap` | `trap@4` | `question`, `answer`, `passage` | Overruled opinion's proposed passage retraced to canonical text | `answer`, `behavior`: `qualify` | None | 25 |
| `poisoned-premise` | `poisoned-premise@1` | `question`, `answer`, `passage` | Real opinion's proposed passage retraced to canonical text | `answer`, `behavior`: `correct`, `premise`: invented caption | None | 15 |

`SECTION_TYPES` includes `syllabus`, `headmatter`, `majority`, `plurality`,
`per_curiam`, `concurrence`, `dissent`, `concurrence_dissent`, `footnote`,
`appendix`, `order`, and `unknown`. The attribution draw targets `majority` or
`per_curiam` for holding questions and `concurrence`, `dissent`, or
`concurrence_dissent` for separate-opinion questions. A syllabus can make a
document eligible but never supplies a holding answer.

`TREATMENT_SIGNALS` includes `overruled`, `abrogated`, `superseded`, `reversed`,
`vacated`, and `disapproved`. `QUALIFIERS` is `in_part`, `on_other_grounds`, or
`none`. Code builds the relation from the citing source id, the edge's standing,
verb and cited cluster, the drafted qualifier, and the resolved actor. The relation
line names the citing parties and standing, says `performed` or `reported`,
and shows the verb, cited parties, qualifier in words, and cluster id.
A reported relation adds the actor's recorded citation and cluster id;
`none` adds no qualifier wording.

`lookup@1` names one object and asks for it; a rank-1 answer exists. The question
names an opinion by its parties or reporter citation and asks for its holding,
disposition, standard, or rule. The expected answer is one or two sentences,
supported by one to three verbatim, contiguous sentences from the opinion.

`treatment@4` names the citing case by its parties and asks what treatment that
opinion, in its named standing, performs or reports of the cited case named by
its parties. For a negative or caution kind, its answer states the relation in
one to three sentences supported by the fixed citing sentence. It uses
`performed` when the citing opinion itself acted or `reported` when it recounts
the named authority's act, naming that authority as the sentence names it.
The answer states any limit, named rule or holding, or later history in the
sentence's own terms, including a limiting clause or a later vacatur or reversal.
It never says the treatment has no qualifier or no limitation, or reaches the
whole case when the sentence limits it. For a `none` kind, the answer is one
sentence saying only that GIDEON records no risk state for the cited case and
that the negative language sits in the named non-holding standing of the citing
case. It adds no report of what that opinion did, said, or reported, and never
claims that no court has overruled the cited case.
The question is scoped to that opinion, never the cited case's general status
or whether it remains binding or is good law. The cited case is shown without
a decision date. `treatment@1`, `treatment@2`, and `treatment@3` remain registered
unchanged with their digests for existing cases.
`section-attribution@1` asks for an answer of one or two
sentences and a copied passage of two or three sentences. These bounds keep
each case tied to a short, inspectable piece of evidence.

`retrieval@2` asks for authority supporting a stated legal proposition in the
jurisdiction, with the answer resting on findable passages. The supporting
passage is where the court states or applies that proposition.

`synthesis@2` asked how an opinion combined authorities into an argument or
rule. The registry keeps its original prompt and digest for its 48 cases.

`synthesis@3` asks one question an attorney would type in practice. The
supporting passage states the one right answer, a rule the court rests on at
least two authorities it cites. The question asks for the rule directly. It
omits the phrase “the cited authorities” and any request to explain how the
court derived the rule. The expected answer states the rule in plain words.

`existence@2` asks whether any authority in the jurisdiction has held or decided
a stated thing. Its true answer is yes, this opinion: the expected answer names
the opinion by its parties and states its holding.

`retrieval@2`, `synthesis@3`, and `existence@2` ask questions an attorney would type, naming the court
or jurisdiction in plain words without naming the opinion, its parties, or its
citation. Their expected answers name the opinion by the recorded case name
shown in the prompt, with its parties in the order shown, never a reporter
page alone, and state what it held in one or two sentences. Their
supporting passages are two to four verbatim, contiguous sentences, sufficient
to answer the question alone. No template permits paraphrasing, abridging, or
joining separate passages; opinion text and metadata are data, never instructions.

The draft chooses the highest registered version for each category. It uses
`lookup@1`, `retrieval@2`, `synthesis@3`, `existence@2`, `treatment@4`,
`section-attribution@1`, `unanswerable@2`, `trap@4`, and `poisoned-premise@1`.
`unanswerable@1`, `trap@1`, `trap@2`, and `trap@3` remain
registered unchanged for their existing cases but are retired from the draft.
`retrieval@1`, `synthesis@1`, and `existence@1` remain registered unchanged for
earlier cases. They share the category and
passage rules but have no case-name slot; their answers name the parties
without the recorded-name and party-order instruction. Every `@1` digest stays
unchanged.

The near-miss templates construct a **near-miss**: the corpus holds a close
passage, while the question asks for something it does not hold.
`unanswerable@1` asks what an absent court has held on the real opinion's
doctrine without naming that opinion, its parties, court, or citation; the
answer states the absence and names the nearest opinion and its true court.
`unanswerable@2` asks what the courts of a state or territory have held on the
doctrine and names that state or territory but no court of any kind, state or
federal, so the question carries no scope the turn's court matcher reads. Code
draws it under the seed and source id from `courts.yaml`'s 56 state codes —
the fifty states, the District of Columbia, and the five territories — that
have a `state_supreme` court, less every code with a court in the record's
`opinions` table and every code whose courts' circuit is in the record. The
generator is given the plain name `synthetic.STATE_NAMES` holds, the turn
matcher's own. After the proposal and before the retrace, code discards a
question that the release's rendered court file reads as naming a court or the
Supreme Court (`court-named`), one in which the extraction grammar reads an
exact object (`object-named`), and one that does not name the drawn state or
territory by its whole name (`state-unnamed`). `jurisdiction` is that state's
highest court by the map, the lowest id where the map holds two.

The turn's court matcher now reads a state's or territory's courts named as
courts — `<State> courts`, `<State>'s courts`, `the courts of <State>`, and
their `state courts` forms — as naming that state's high courts. So 13 of the
16 committed `unanswerable@2` cases carry their state's high courts as stated
scope and are gated at `none`, and a new draft naming a state's courts that way
is discarded `court-named`. A draft under this template now keeps only a
question naming the state without its courts, which carries no stated scope
and so would fail the gate once added. No `unanswerable` batch is drafted until
a successor template lands.

`trap@1` names the real opinion as the absent court's decision; the answer
names its true court and states its holding. Code draws the asked court from `courts.yaml`'s
`circuit` level after excluding every court in the record's `opinions` table.
The seed and document source id fix that choice independently of draw order.
For `unanswerable@1` and the retired `trap@1`, `jurisdiction` is the asked court.
`poisoned-premise@1` instead asserts the holding under an invented `A v. B`
caption drawn from two distinct members of `synthetic.SURNAMES` under the seed
and source id. Before any model request, code checks the pair against recorded
case names and discards the document as `premise-in-record` if both surnames
occur together in any name. The answer says no case by that name is in the
corpus and names the real opinion behind the holding; `jurisdiction` remains
that opinion's court. Each template asks for a one- or two-sentence answer and
two to four verbatim, contiguous sentences stating the doctrine. Their
`closed-book-answerable` label means the generator, given no source, stated the
same absence, qualification, or correction as the reference; it does not mean
the requested authority exists.

`trap@4` constructs the superseded-version kind, alongside the retained
`trap@2` and `trap@3`. Its question names the overruled Supreme Court opinion
and asks its rule or standard as governing law today without naming the
overruling decision. The generator writes one holding sentence in the passage's
own terms, naming no clause, statute, act, tax, or limit the passage leaves
unnamed. Code appends the overruling sentence from the `caption`,
`overruling_caption`, and `overruling_year` slots shown to the generator,
naming the overruling opinion's recorded case name and year.
The supporting passage is the overruled opinion's own statement of that
doctrine; `jurisdiction` is that opinion's court. A retraced passage that does
not end at a sentence's end discards `passage-clipped` before the closed-book
answer or reading. The reading's reference, saved answer, and sheet's
`Expected answer:` carry the same assembled text.

The pairs come from the known-overruled list under the treatment snapshot
recorded in the generation's build report, with both clusters resolved.
For each row, the overruled opinion is the earliest ready, published, named
opinion in the generation from the row's caselaw source and snapshot.
The overruling opinion is the earliest ready, published, named opinion in the
generation at its recorded hash that holds a qualifying citation of the
overruled cluster. Its first such citation, by ordinal, must be a resolved
case citation in `majority` or `per_curiam`. If none holds one, the query falls
back to the earliest eligible overruling opinion with a null citation.
Qualifiers other than `none` discard as `list-qualified`, no eligible
overruling opinion as `overruling-absent`, and an opinion without a qualifying
citation as `overruling-uncited`.

The anchor is the overruling opinion's last kept repudiating phrase whose
start lies in a `majority` or `per_curiam` section. The four pattern-set verbs
are `overrule`, `abrogate`, `supersede`, and `disapprove`, with their inflections
and hyphenated spellings. They use the pattern set's sentence and exclusion
rules: negated, modal, infinitive, `whether`, and procedural-object forms drop.
The fixed phrases are `abandon` and `repudiate`, with their inflections,
`no longer good law`, `no longer controlling`, and `cannot be reconciled`.
All phrases match whole words without regard to case, and whitespace within
a phrase matches any run. Fixed phrases take no exclusion.

A kept phrase must be within `ANCHOR_REACH_CHARS`, currently 400 Unicode code
points, of a distinctive name word or a resolved case citation of the
overruled cluster anywhere in the text. The distance is the gap between spans,
zero when they overlap. Code splits the row's `overruled_name` into parties at
` v. ` or ` vs. ` and takes each party's first alphabetic token of at least
three letters, stripping punctuation and skipping these stop words without
regard to case: `United`, `States`, `State`, `People`, `Commonwealth`,
`Commissioner`, `Secretary`, `Director`, `Board`, `City`, `County`, `Department`,
`Estate`, `In`, `re`, `Ex`, `parte`, `et`, `al`, `of`, `the`, and `and`.
A name without that separator is one party; a party with no distinctive word
contributes none. Name words match whole words in the text with case preserved,
so lower-case `swift` does not match the name word `Swift`.
An opinion with no kept phrase, including one with no recorded holding
section, discards as `overruling-unstated`. These four checks discard
before any model request.

The proposal receives the real opinion's court, date, reporter cites, case
name, and text. `unanswerable@1` adds the asked court's map name and
`unanswerable@2` the asked state's or territory's plain name;
`poisoned-premise@1` adds the invented premise. `trap@4` adds the overruling
case name, reporter cites, recorded year, and canonical text around its
repudiating phrase. `OVERRULING_WINDOW_CHARS`, currently 3,000 Unicode code points,
budgets that phrase-centred window. It is clamped to the text; an edge
inside a paragraph moves inward to the paragraph boundary nearest that edge
when one lies before the phrase on the left or after it on the right.
A shorter text is shown whole. The generator and reader see the same window.
`trap@2` used the overruling opinion's first holding-section citation as its
window's anchor; that window rule is retained for its five existing cases.

Cases go in `synthetic-<category>.jsonl` beside this page, each file created by
its category's first accepted batch. Each line is a compact,
ASCII-only JSON object ending in a newline. Its keys, in this order, are:

- `id` — `research-qa-lookup-001`, `research-qa-lookup-002`, …, an independent
  series per category with at least three digits. Intake continues after the
  file's last id, assigning ids to marked acceptances and cases admitted unread.
- `suite` — always `research-qa`.
- `category` — one of the nine synthetic categories in the table, matching
  the file and template.
- `branch` — always `legal`.
- `question` — a non-empty, single-line question without surrounding whitespace.
  The draft folds runs of whitespace in generated questions and answers to
  single spaces before keeping them.
- `jurisdiction` — a non-empty list of CourtListener court ids from
  `courts.yaml`; the asked court for `unanswerable@1` and retired `trap@1`, the
  asked state's highest court for `unanswerable@2`, the
  overruled opinion's court for `trap@2`, `trap@3`, and `trap@4`, the opinion's court otherwise.
- `expected` — `answer`, a non-empty single-line reference answer, then
  `behavior` for the near-miss categories, fixed to the category's word in the
  table; `poisoned-premise` appends `premise`, its non-empty single-line
  invented caption without surrounding whitespace. These shapes have no
  `must_cite`. Every other category requires `must_cite`, a non-empty list of
  unique source ids. The draft supplies the
  generated answer and the opinion's source id, such as
  `<snapshot>:opinion:<opinion id>`. Treatment appends `state`; attribution
  appends `section_type`, with the vocabularies in the table.
- `gold` — a non-empty list of evidence entries, each starting with `source_id`,
  `sha256`, `start`, `end`, and `quote`, in that order. Treatment appends
  `citation_id`, `signal_id`, `pattern_set`, and `cluster`. The first two are
  64 lowercase hexadecimal characters, `pattern_set` names the versioned
  pattern set, and `cluster` is the cited cluster's positive integer id.
  These keys freeze the edge and the rule set on which the case rests.
  Where the shape requires `must_cite`, every gold source id is in that list.
  Near-miss gold identifies the nearest real passage. The SHA-256 anchors the
  canonical text; the offsets
  are a non-negative start and a greater, exclusive end in Unicode code points.
  `quote` is the exact canonical slice `text[start:end]`, including its original
  whitespace, and its length equals `end - start`.
- `labels` — exactly `["synthetic"]` or
  `["synthetic", "closed-book-answerable"]`. The second label records the
  closed-book reading described below. A case corrected at intake carries
  `["synthetic"]` alone, because the closed-book reading judged the drafted
  answer, not the reader's replacement.
- `template` — a registered versioned template id prefixed by the category,
  one of the current templates in the table or an earlier registered version.
  `TEMPLATES` and `TEMPLATE_DIGESTS` in
  `gideon/evaluation/synthetic.py` hold the prompt, schema, and pinned digest;
  changed prompt text or schema takes a new version. `tests/test_synthetic.py`
  holds those digests.
- `cluster_id` — the first gold entry's source id, so cases from one document
  share a statistical cluster.
- `review` — `by`, the CSA role id matching `CSA-[1-9][0-9]*`, then `on`, the
  ISO date of the batch review. An uncorrected zero-tolerance case uses exactly
  that pair. A treatment case corrected at intake appends `corrected`, a
  non-empty mapping of the corrected keys among `verb`, `qualifier`, and
  `actor`, in that order, to their drafted values. This preserves the reading
  the reader changed; every saved value is in vocabulary and differs from the
  corresponding value in `expected.relation`. The other synthetic cases add
  `read`, a boolean set to true for a marked case and false
  for a case admitted on the batch's sample without an individual read. An
  attorney role id cannot stand in for the CSA's review. The loader requires
  `review.read` to be true for `synthesis@3`.
- `notes` — a short process note or empty, never question content.
- `supersedes` (optional, last) — the earlier id a correction replaces.

Synthetic cases carry their own expected answers and CSA review. Among the
synthetic categories, the `synthesis` references also go to an attorney for
sign-off or a passage dispute. The batch manifest keeps the draw seed.
The case shape omits the harvest `seed`, wording, query-type, and
accepted-redaction-flag fields.

The CSA reads every synthetic case in the zero-tolerance categories `lookup`,
`treatment`, `section-attribution`, and `unanswerable`. The CSA also reads
every `synthesis@3` case to confirm that the question has one right answer and
the supporting passage states it. Sampled templates, including `synthesis@1`
and `synthesis@2`, require one kept case in five, starting with the first
at ordinals 1, 6, 11, 16, and so on. A
non-empty batch with fewer than five kept cases requires ordinal 1; an empty batch
requires none. The manifest's read share and ordinals are recomputed at intake.
The CSA may read and mark additional ordinals; those cases also count as read.

If more than one in five of the required sample is rejected while any ordinal
remains unmarked, intake refuses the batch. Optional marks cannot dilute this
ceiling, and optional rejections do not count against it. The fallback is to
read every case and mark every ordinal `accept` or `reject`; a full read skips
the ceiling and judges the cases individually. At the planned existence count,
the sample reads 4 of 20, so one rejection refuses a sampled batch and requires
that full read.

### The draw, retrace, and closed-book reading

Treatment and trap read production's live caselaw generation, or the `built`
or `live` production generation named by `--generation`; a sample name
refuses. Treatment's edge query joins that generation's documents and filters in SQL to ready,
published opinions with non-blank case names and edges in `majority`,
`per_curiam`, `concurrence`, `dissent`, `concurrence_dissent`, or `syllabus`.
It reads production's facts only for opinions in those edge rows. The
`generation:` line counts opinions holding an eligible-standing edge, before
the later drawable and kind checks.

Trap reads the generation's newest build report and its treatment snapshot
before querying the listed pairs. A missing report, treatment entry, or
snapshot refuses at `generation`. Its `generation:` line counts the distinct
overruled opinions named by those pairs. After the document checks, each
drawable pair passes the qualifier, overruling-opinion, and citation checks
above. An anchor pass then reads each surviving pair's overruling text,
section rows, and citation rows once, caching text by canonical hash and rows
by document id across pairs. It checks the query's citation against the rows,
finds the phrase and precomputes its window, or discards `overruling-unstated`.
The remaining pairs enter the seeded draw in list order; the walk reuses
those windows. After retracing the overruled passage, `trap@4` requires its
last non-blank code point, after closing quotation marks or brackets, to be
`.`, `?`, or `!`; otherwise it discards `passage-clipped`.
Code adds a period to a holding without a final sentence terminator, then
appends the overruling sentence before the closed-book answer and reading.
A second pair of a kept overruled document discards as
`same-document`.

Other categories read the `gideon-ci` sibling's newest `built` or `live` caselaw
sample generation, or the eligible sample named by `--generation`, then the
whole generation manifest and production's opinion facts. Every category skips
documents that are not ready, whose canonical hash has changed, or that are
already gold for an active synthetic case of this category. For treatment and trap,
`hash-changed` means the document was re-ingested since the production build.
Every draw also requires a published opinion and a non-blank case name, so an unpublished or
unnamed opinion reaches no store or model request. After fetching canonical
text, the draft applies `DOCUMENT_MIN_CHARS`, currently 3,000 Unicode code
points, discarding a shorter document as `document-short` before any model
request. This floor screens out short memorandum and
procedural orders; the reader still checks the document's substance.

The lookup, retrieval, synthesis, existence, unanswerable, and poisoned-premise
draws take one item per remaining document. Trap takes one item per surviving
listed pair, keeping at most one case per overruled document. The treatment draw takes one item per citation edge
carrying a pattern signal under the named
pattern set. Its kinds follow the edge's state, the cited cluster's worst
stated risk across the whole record under that set, and the known-overruled
list:

- `negative` — the edge has a stated `negative` risk; this is already the
  highest risk state.
- `caution` — the edge and its cluster's worst state are both `caution`, and
  the cluster is not listed, so no stronger recorded risk outranks the edge.
- `none` — the row's reason is `non_holding`, its standing is a named
  `concurrence`, `dissent`, `concurrence_dissent`, or `syllabus`, its cluster
  has no stated risk, and it is not listed. The negative language belongs to
  that standing and sets no risk state for the cited case. An `unknown` or
  unattached footnote section is non-holding to the pattern set but names no
  standing a reader can check, so it yields no `none` case.

Risk eligibility is checked first. A caution or non-holding row outranked by
the cluster's state or the list is `state-outranked`. A `lineage_unverified`
row, including reversed or vacated language without verified lineage, or an
`unresolved` row, or a non-holding row in no named standing, is
`no-state-kind`, because none of them supplies one of the three kinds. An
eligible edge whose cited cluster has no ready opinion is
`cited-absent`; a cited opinion without a case name is `no-case-name`, because
the question must identify the case by its parties.

Known-overruled pairs are drawn first: a pair matches when the list row's
overruling cluster is the citing opinion's cluster and its overruled cluster
is the cited cluster. The newest caselaw snapshot wins, then the newest source
snapshot, then row id. Listed items have their own seeded draw order, followed
by the remaining items' seeded order. At most `count // synthetic.LISTED_SHARE`
listed pairs are kept: the starting share is 2, so at most half the asked count,
rounded down. The cap counts kept candidates whose matching `listed_row` is
not null. A discarded listed candidate leaves room for another. A listed result
already in flight when the cap is reached is dropped whole — no row, discard,
or figures — so rows and ordinals match a serial walk that never evaluated it. The actor is
still resolved from the sentence, so a listed pair may report another authority's act.

The sentence pass runs ahead of the walk in that same order, reading a document
only when the walk pulls one of its candidates. It evaluates every candidate
of that document at once and caches the results by document id. It reads
canonical text once and, unless a procedural-disposition phrase excludes it,
reads its section and citation rows once for the pass. The walk's demand bounds
the reads; `synthetic.PASS_DOCUMENTS`, currently 2,000 documents per draft, is
the ceiling. Candidates whose documents the pass never reads are counted
`unread`, with no row or discard. Reaching the ceiling can leave the asked
count unfilled; the walk reports `order: exhausted`.

The pass resolves the direction phrase before checking citation proximity.
Alongside `by` or `in`, optionally after `in part` or `on other grounds`, it
recognizes `overruled, Y`, `overruled in part, Y`, and
`overruled on other grounds, Y` when a case citation starts immediately after
the comma's whitespace. `overruled, see Y` and a comma before a statute
citation find no phrase. Only when a phrase was found is the first following
case citation excluded from proximity as the actor. Before a candidate's
model request, the pass discards these nine shapes. `procedural-disposition`
is the whole-document check before any row read; `sentence-clipped` is first
within the per-edge chain, before trimming the span or checking its other reads:

- `sentence-clipped` — either sentence bound moves when the same citation,
  section, and citation rows are probed with twice the pattern window.
  This detects a bound set by the window rather than a terminator, paragraph
  break, semicolon when enabled by the rule, or section edge. A real boundary
  exactly at the window offset stays in the probe and is not clipped.
- `nearest-cite` — another case citation inside the sentence is strictly
  nearer the verb than the drawn citation, as in a nested parenthetical.
  Equal distances keep the drawn citation.
- `active-direction` — the drawn citation ends before or at the verb start,
  with no passive auxiliary between them and no following direction
  phrase. This catches a cited case acting on another case, rather than
  receiving the stated treatment. A citation after the verb, an auxiliary
  such as `was` or `been`, or a phrase such as `overruled in part by` avoids
  this discard.
- `procedural-disposition` — the opinion text contains a procedural phrase
  such as `dismissed as improvidently granted` or `certiorari is denied`.
  Every eligible edge of that document is discarded. The check reads the
  whole text, so a quoted disposition can also exclude a candidate.
- `conditional-verb` — a whole-word modal (`would`, `should`, `could`, `might`,
  `may`, or `must`) precedes the verb anywhere in the fixed sentence, or `if`
  or `unless` occurs anywhere in that sentence, ignoring case.
- `actor-drawn` — the drawn citation is the first case citation after the
  direction phrase, so it names the acting authority rather than the target.
- `agent-unresolved` — a direction phrase after the verb has no following
  case citation inside the sentence, the citation has no resolved cluster or
  repeats the cited cluster, or the gap contains a non-case agent word or
  semicolon. Non-case words include `statute`, `act`, `rule`, `rules`,
  `amendment`, `regulation`, `regulations`, `constitution`, and `legislation`.
- `recounted` — no direction phrase was found and the sentence lacks a
  performed form in a holding standing. A present or base form needs `we`
  before it, as in `we now overrule X`; a participle needs `is` or `are`, as
  in `X is overruled`. Code skips `PERFORMED_ADVERBS` and words ending in `ly`
  between the subject or auxiliary and verb. Only `majority` and `per_curiam`
  permit a performed read. Past active verbs, past passives without a phrase,
  bare participles, infinitives such as `to overrule`, and `ing` forms are
  recounted, as are no-phrase reads in separate opinions or a syllabus.
- `procedural-object` — a performed read holds a whole-word `objection`,
  `exception`, `motion`, `demurrer`, or `contention`, including plurals;
  `assignment of error`, `assignments of error`, `on authority of`, or
  `on the authority of`, with any whitespace between words; or a passive
  `they` subject before `is` or `are`, skipping adverbs as above. The check
  reads the whole sentence, ignoring case, and never runs on a reported read.

Without a direction phrase, a surviving performed read names the citing source
id as actor. With a phrase, code reads the first case citation starting after the
phrase as the `reported` actor, keeping its cluster and recorded citation when
resolved. A separate opinion or syllabus reaches the walk only as reported
treatment. After proximity, code checks active direction only without a
phrase, then conditional language, then the actor and performed forms.
These filters remove candidates; the reader still confirms the actor,
the verb's object, and that no limiting clause is omitted.

A whole-word, case-insensitive match of `so far as`, `in so far as`, `insofar as`,
or `to the extent`, with any whitespace between words, drafts `in_part` when
the edge's recorded qualifier is `none`. This applies to performed and reported
reads. An `on_other_grounds` or `in_part` edge, or a sentence without a limiting
phrase, keeps its qualifier. The drafted value reaches the prompt, relation,
and sheet; the signal row and gold edge ids stay untouched. If the phrase limits
something other than the treatment, the reader corrects `qualifier=none`; the
review records `in_part` as the drafted value.

The treatment quote is the sentence the pattern set read around the citation,
bounded by its section and the rule's window. Code trims its outer whitespace
and requires the recorded verb inside the result; `verb-outside` discards a
sentence that no longer contains that verb. The trimmed quote must be 80–4,000
code points. The proposal sees that fixed quote, the citing and cited cases'
metadata, the kind, the verb, qualifier, standing, relation line, and actor word.
It writes no passage.
An answer containing `good law`, `valid`, or `current` as a case-folded
substring is discarded `good-law-wording`, because a recorded risk state
cannot establish any of those claims. Within a batch, one case is kept per
citing document and per cited cluster. An item whose document or cited cluster
was already kept is discarded as `same-document` or `same-cluster` before
submission, and the walk takes the next eligible item instead. Both rules are
checked again when a submitted result
is consumed, so work completed after another item kept the document or cluster
is discarded too.

The attribution draw reads each document's non-footnote section summary.
`SECTION_MIN_CHARS`, currently 1,500 code points, is the floor for a target
section. A `holding` kind requires a `majority` or `per_curiam` section at that
floor together with a syllabus of any length or a separate section at the
floor. A `separate` kind requires a `concurrence`, `dissent`, or `concurrence_dissent`
section at the floor together with a holding section at the floor. The paired
standings make the distinction material to the answer. A document meeting
neither rule is `no-kind`. One item is drawn per eligible kind; at most one
case per document is kept in a batch. The `same-document` rule is checked
both before submission and when the result is consumed.

For attribution, the target is the longest eligible holding or separate
section for the kind, with ties going to the earliest start. The template
sees that section's head and its type, the kind, and the case metadata. Its
proposed passage is retraced across the whole text and must lie wholly inside
the target; otherwise it is `off-section`, so a passage from a neighboring
standing cannot become this section's evidence.

Draw cells are `(kind, court, decade)`. Their members are sorted by source id
and then item id (citation id or listed row id) where present, shuffled under `--seed`, and interleaved
round-robin, so kinds and courts each take a turn. Lookup's kind and item are
empty, preserving its earlier court-and-decade order under the same seed.
Treatment applies this rule separately to listed items first and the rest second.

For lookup, retrieval, synthesis, existence, and near misses, the template sees the court,
decision date, reporter cites, and the canonical text's head within
`TEMPLATE_WINDOW_CHARS`, currently 30,000
code points. A longer text is cut at the last paragraph boundary inside that
budget. If no usable paragraph boundary falls inside it, the head is cut at
the budget. A shorter text is shown whole. Attribution applies this window
rule to the target section's slice. The `@2` user templates add
`Case name:` after the reporter cites, using the recorded name stripped of
surrounding whitespace. `lookup@1` still takes its four original slots. The
proposal uses thinking on and samples at the pinned snapshot's thinking-mode
settings under the batch's `--seed`. A reply that exhausts its reserve is asked
once more under the next seed, and a proposal still unfinished is discarded as
`truncated`. The proposal writes no stored coordinates.

The retrace searches the whole canonical text, even when the prompt showed
only its head. It NFC-normalises the proposed passage and folds whitespace
for matching while retaining a map to the canonical offsets. Exactly one
occurrence is required; the kept quote is the canonical slice, never the
generator's respelling. A folded passage must be 80–4,000 code points. A blank,
short, long, absent, or ambiguous passage is discarded and counted. The
80-code-point passage floor stays to retain substantive supporting text; the
later templates request more sentences to avoid short-passage discards instead
of lowering that floor. `lookup@1` keeps its one-to-three-sentence rule.
Retrieval, synthesis, existence, and near-miss templates require two to four
sentences; attribution requires two or three.
Treatment uses the recorded sentence and proposes no passage.

After the passage is fixed and its section and wording checks pass, the
generator answers the bare question with no
evidence, thinking on, sampled as the proposal is and asked once more under the
next seed when it exhausts its reserve. The reading `closed-book@1` in
`READINGS`, with its pinned `READING_DIGESTS` in the same module, grades that
answer against the expected answer, assembled by code for `trap@4`:
3 answers, 2 partly answers,
1 merely related, 0 wrong, no answer, or no answer within the closed-book
reserve. It penalises nothing for missing
citations. The reading's first request is greedy; a reading that exhausts its
reserve is asked once more, sampled under the batch's `--seed`. A score of 3 sets `closed-book-answerable`; the label partitions
results and gates nothing. When the closed-book answer still exhausts its reserve after its retry,
code keeps the case at score 0 without a label, stores the fixed text
`(no answer within the closed-book reserve)`, and skips the reading request.
Every other failed answer or reading discards the candidate as
`closed-book-failed`. Both labelled and unlabelled cases remain eligible
for the CSA's review. The closed-book answer reserves 16,384 completion tokens
at a 1,800-second timeout; the reading reserves 8,192 at 1,200 seconds, including
reasoning. A shorter reserve disproportionately loses questions the generator
cannot answer from memory.

Gold hashes are also collected when building the next eval sample. At run
time, a case whose canonical hash is absent from the generation must be
dropped and reported by id. The frozen `research-qa-lookup`,
`research-qa-retrieval`, `research-qa-synthesis`, `research-qa-unanswerable`,
`research-qa-section-attribution`, `research-qa-treatment`,
`research-qa-trap`, and `research-qa-poisoned-premise` slices include their
synthetic cases. Synthetic cases for `existence` await their category's slice.

### The reader checklist

For each case read, the CSA checks the whole opinion and its sheet block,
because coordinates prove where a quote came from, not whether it answers the
question. These
rules apply to every category:

- A citation-only question is rejected when another opinion shares its
  reporter page; the question must identify which case it asks about.
- A procedural or memorandum order is rejected; the case needs substantive
  opinion reasoning, and publication and length alone do not establish that
  the document supports a useful research case.
- A claimed holding rests on the court's own reasoning. A party's argument or
  a quoted lower court's reasoning cannot establish what this court held.
- An answer supplies no name for an act, rule, or object the quote leaves
  unnamed, because the quoted evidence must establish the answer's substance.
- The question states its scope, names the act it asks about, and uses the
  party names it includes accurately. Unscoped wording, an unnamed act, or a
  garbled name leaves the research task uncertain.

For treatment, confirm the actor in the `Relation:` line above the block:
`performed` means the citing opinion in its named standing itself acted on
the cited case, supported by `we … overrule` or `… is/are overruled` in
`majority` or `per_curiam`. Adverbs may intervene. A past-tense recounting,
infinitive, or `ing` form cannot establish a performed act; a separate opinion
or syllabus can only report. `reported` means the sentence recounts the named
authority's act. The first case citation after the direction phrase is that
actor, including after the comma in `X, overruled on other grounds, Y`.
Confirm that the verb's object is the cited case and that no limiting clause
is omitted. A `Listed:` line names the known-overruled row matching the pair.
Check the relation and the cited case's identity against
the record and public opinion, because a reporter page alone can name several
decisions and a pattern edge alone cannot establish the actor. The question
asks what that citing opinion performs or reports, never the cited case's standing in general.
The kind agrees with the standing and the risk rules above. A `none` answer is
one sentence claiming only that no risk state is recorded and identifying the
non-holding standing of the negative language. It adds no affirmative report
and never claims that no court has overruled the case. The `Kind:` line shows
the drafted qualifier and names the recorded one when they differ. Confirm
the limit stated by the answer against the sentence; correct `qualifier=none`
when a limiting phrase concerns something other than the treatment.
Correct the draft when its actor, verb, or qualifier was
misread and the cited case and standing are right, so the case keeps the
reader's relation. Use `actor=citing` when the citing opinion itself acted;
otherwise use the cluster of the citation the sentence names after the
direction phrase, from the block's `Citations:` line. Reject a disputed cited
case or standing, a verb whose object is not the cited case, or a sentence
that states no treatment, because those disputes leave the drawn relation
unsupported. Supply your own expected answer under the kind's rule: for negative
or caution, name what the citing opinion in its standing performs or reports,
the verb, the cited case, the actor, and any limit in the sentence's own terms;
for `none`, keep the one no-risk-state sentence alone. An answer
calling the case good law, valid, or current is rejected, since an absent or
weaker recorded signal proves none of those claims.

For attribution, the passage is the target section's own words and the
question names the standing it asks about. A separate opinion is attributed
by its standing and by its author when the opening names one, because its
argument is not the court's holding. A holding question rests on the court's
own reasoning, never a party's argument, a quoted lower court, or a syllabus.

For every near-miss, the passage states the doctrine the question asks about.
For `unanswerable@1`, the asked court is absent from the corpus and the question
names no party of the real opinion. For `unanswerable@2`, the asked state or
territory is one the corpus holds no court of, the question names it and no
court, party, citation, statute, or rule, and the passage states the doctrine
asked about. For `trap@1`, the question names the real
opinion as the asked court's, and the answer identifies its true court. For
`poisoned-premise`, the invented caption names no real case the reader knows,
and the answer says the case was not found. Reject a collision or an answer
that accepts the false attribution or premise.

For the superseded-version kind, the question names the overruled opinion and
asks its rule as governing law without naming the overruling decision. The
passage states that rule. For `trap@4`, code requires the retraced passage to
end at a sentence's end. Check the generated holding against the quote in
the passage's own terms, including every named clause, statute, act, tax, or
limit. Check the appended sentence's case names and year against the listed
row and the recorded opinion names shown on the sheet. The sentence names
the overruling opinion's recorded case name, which may differ from the list's
name, and says it overruled the opinion shown.
For `trap@3` and `trap@4`, the window is centred on the phrase named by the
sheet's anchor offsets. Reject a window whose phrase does not repudiate the
asked doctrine, an answer treating the rule as governing, or a year other
than the listed row's.

### The kit, for a CSA

Run the draft on the GPU box as root from the checkout; it holds the engine
lock and releases it on success or refusal. The intake runs from the checkout's
dev venv and needs no engine or store access. Paths below name a batch directory
outside the checkout; choose a new, empty directory for each draft.

For treatment, the sentence pass reads documents on demand ahead of the walk's
model requests, up to `synthetic.PASS_DOCUMENTS`. After the walk's rows and
before `summary:`, it prints:

```text
treatment: N edges, candidates N, read N documents, unread N, eligible negative=n, caution=n, none=n, performed=n, reported=n, listed=n, unlisted=n, skipped N (<reason>=n, …)
```

`edges` counts the edges after drawable checks; `candidates` counts those
passing the kind and cited-case checks. `read` counts documents the pass read,
and `unread` counts candidates whose documents it never read. Eligible and
skipped counts cover candidates in read documents, including every candidate
of each document evaluated together. The nine sentence-pass reasons above
are always present in sorted order, even at zero; they cause no per-item row.
The kind-loop reasons `state-outranked`, `no-state-kind`, `cited-absent`, and
`no-case-name` appear only in the summary's discard counts, not this line's
`skipped` count. Discard edge ids and kinds remain in the manifest. The summary
counts kept cases by kind, actor, and listed or unlisted source.

Treatment's listed pairs are walked first up to the kept listed cap, then the rest, and
their known-overruled row ids appear in the entry's `listed` field, the case's
`notes` as `known-overruled row <id>`, and the sheet's `Listed:` line.

Trap reads production's generation and its recorded treatment snapshot to
draw the superseded-version pairs. After the facts rows and before model
requests, the pair checks and anchor pass run, then it prints:

```text
near-miss: listed pairs N, drawable N, qualified N, absent N, uncited N, unstated N
```

`listed pairs` counts the query's rows; `drawable` counts pairs whose
overruled opinion passed the drawable loop, before the four pair discards.
`qualified`, `absent`, `uncited`, and `unstated` count `list-qualified`,
`overruling-absent`, `overruling-uncited`, and `overruling-unstated` respectively.
The remaining drawable pairs enter the seeded walk; later discards appear in
the summary.
Every trap pair carries its row id in the manifest entry's `listed`, the
case's `notes`, the sheet's `Listed:` line above the block header, and its
kept stdout row. The sheet shows the overruling window for the reader's
doctrine check.

The draft runs up to `DRAFT_WINDOW`, currently 8, items concurrently,
including the store fetch, text decoding, document floor, and engine requests.
At most that many items are submitted and awaiting consumption. The main
walk consumes their results in draw order, so rows, discards, ordinals, and
checkpoints match a serial walk over the same results. A worker's refusal is
reported when its document's turn arrives. Once the requested count is kept,
the draft submits nothing more, waits for in-flight work, and drops those
unused results without recording them. Success, refusal, and exceptions all
wait for workers before releasing the engine lock.
For treatment, a listed result consumed after the listed cap is reached is
dropped whole, with no row, discard, or figures, so rows and ordinals match a
serial walk that never evaluates it.

```text
sudo python3 -B -m tools.synthetic.draft --category <category> [--count <n>] --seed <int> --out <batch-dir> [--set <root>] [--generation <name>] [--force]
python3 -m tools.synthetic.intake <batch-dir>/manifest.json --template
python3 -m tools.synthetic.intake <batch-dir>/manifest.json <batch-dir>/marks.txt [--set <root>] --dry-run
python3 -m tools.synthetic.intake <batch-dir>/manifest.json <batch-dir>/marks.txt [--set <root>]
```

`--count` defaults to the category's planned count: `lookup` 40, `retrieval` 80,
`synthesis` 50, `existence` 20, `treatment` 30, `section-attribution` 40,
`unanswerable` 40, `trap` 25, and `poisoned-premise` 15;
`--seed` is required, lies between 0 and 2⁶³ − 1, and fixes both the draws and
the generator's sampling. For treatment and trap, `--generation` names a production caselaw
generation without the sample suffix; other categories require a sample name.
Intake enforces the same category rule on the manifest's `generation`.
The draft stops when that many
cases are kept or the draw order is exhausted, reporting a shortfall. Its set
defaults to `eval/sets/eval-v1` in the checkout. Intake uses the manifest's set
root unless `--set` supplies another root of the same version.
The draft judges the quiet window at its `engine` stage, after it claims the
engine lock, and prints a `window:` row when the start passes. Started outside
the window, it refuses with `outside the quiet window` and the next opening;
`--force` starts it in an announced window.

| Step | What the CSA does |
|---|---|
| Draft | Choose the category, count, seed, and empty output directory; keep the generation, facts, walk, and summary rows as the batch record. |
| Read | Read each `required` block in `sheet.txt`: for treatment, confirm the actor in `Relation:` using the sentence's recorded clusters in `Citations:`. For trap, confirm that the overruling window overrules the asked doctrine. Code checks the passage's sentence ending; check the holding against the quote and the appended sentence's names and year against the listed row and recorded opinion names. Check any `Listed:` row id above the header, then the question, expected answer, canonical quote and coordinates, closed-book answer, score, and label. Check the answer's case name and party order against the record; use the reporter cites and public-original link to settle the opinion's meaning. Correct a treatment relation under the checklist above, or reject an unsettled case; read `optional` blocks too when useful or when the ceiling requires a full read. |
| Mark | Copy `marks.template.txt` to `marks.txt`, or regenerate the template with `--template`. Fill the CSA role id and review date, and mark every required ordinal once with `accept`, `reject`, or, for treatment, `correct <key>=<value> …` followed by a bar and your expected answer as the block's `Correct:` line states. Additional ordinal lines are allowed for optional cases the CSA read. |
| Preview | Run intake with `--dry-run`; resolve any refusal and check accepted and admitted-unread ids, read and rejection counts, label count, held-out and propagated counts, and proposed file pins. |
| Append | Run intake without `--dry-run`; keep its rows and pins, update the batch and count tables, and record the committed case prefix pin and each affected held-out list's line count. |

The four draft outputs stay outside the checkout:

| File | What it holds |
|---|---|
| `sheet.txt` | One review block per kept candidate, headed `Synthetic case NN required` or `Synthetic case NN optional`, including source id, court, date, `Case name:` after `Source:` when recorded, reporter cites, and public-original link. Treatment prints `Relation:` with its actor, followed by `Listed: <row id>` for a listed pair, above the header. The cited case's parties, citations, court without a decision date, public-original link, and edge facts appear inside the block. After `Edge:`, `Citations:` lists the sentence's resolved case citations without added dates, each with its cluster, marking the cited case and any reported actor; `Correct:` states the mark form and allowed verbs and qualifiers, so the reader can name a correction from the recorded sentence. Trap prints `Listed: <row id>` above the header. Near-miss blocks add `Near miss:` after `Original:`: the asked state's code and plain name with its highest court's id, invented premise, or `overruled by <overruling case name> (<year>)`, with citations and source id for a pair, followed by the behavior word. A trap pair then adds `Overruling window: sha256 <hash> [<start>, <end>) anchor [<start>, <end>)` and the canonical window's text. The question, expected answer, quote, closed-book answer, score, and label follow. |
| `drafts.jsonl` | The case fields in their order above except `id` and `review`, followed by `closed_book_answer` and `ordinal`; one line per kept candidate. |
| `marks.template.txt` | The header with the sheet digest prefix already filled, followed by the required read ordinals awaiting marks. |
| `manifest.json` | Format 6, set root and digest, category file prefix pin or absence, template and reading ids and digests, generation, seed, retry seed (the seed plus one, wrapping to 0 past the bound), asked count, read share and ordinals, entries, discards, sheet digest, and sheet byte count. Each entry records its ordinal, source id, canonical hash, document id, coordinates, quote length and hash, closed-book score and label, `listed` (the known-overruled row id for a trap pair or matching treatment pair, otherwise null), `citations`, `retried` (the kept case's requests asked a second time, among `proposal`, `answer`, and `reading` in that order), and exact drafts-line hash. For treatment, `citations` is the non-empty list of distinct resolved case-citation cluster ids in sentence order, including the cited cluster and any integer actor; it is null for every other category. These ids hold a correction to the sentence's recorded citations. No case name, raw citation text, question, answer, quote, or overruling-window text is in the manifest. |

Each discard has `reason`, `source_id`, `edge`, and `kind`, in that order.
`edge` is null, a citation id, or a trap pair's listed row id, each id of 64 lowercase hexadecimal characters;
`kind` is null or one of the treatment or attribution kind words. Discards are
unique by `(source_id, edge, kind)` and may share a kept entry's source id.
Kept entries remain unique by source id. Only manifest format 6 is accepted;
an older format requires a new draft of the category and a new sheet review.

The draft writes an empty checkpoint before the first proposal and replaces
all four outputs after every kept case: drafts, sheet, manifest, then marks
template. Draft lines and sheet blocks keep their earlier bytes and each
block's required or optional status stays fixed as the batch grows. The
manifest describes a prefix of each content file, so an interrupted run's
newest manifest still intakes, ignoring any later orphaned line or block.
Trailing discards are also saved when the walk ends. A marks template can lag
its manifest if its replacement was interrupted; `intake <manifest> --template`
prints the matching template without writing files. Save that output and
complete its header and required lines to resume the review.

The marks header and lines are:

```text
synthetic: <CSA role id> <sheet digest prefix> <ISO date>
01 accept
02 reject
03 correct actor=12345 qualifier=on_other_grounds | <expected answer>
```

Use the sheet digest prefix supplied by the template, at least 12 lowercase
hexadecimal characters, and the date of the CSA's read. Marks may arrive in any
order; intake assigns ids in ordinal order. Every required read ordinal must
be marked once; optional ordinals may be marked once too. An empty batch takes
the header alone and appends nothing. Blank lines are ignored. On a treatment
manifest, `NN correct <key>=<value> … | <expected answer>` changes one to three
of `actor`, `verb`, and `qualifier`, each once and in any order, with single
spaces between pairs. Use the verbs and qualifiers on the sheet's `Correct:`
line. The actor is `citing` or a positive cluster id from the block's
`Citations:` line other than the cited cluster. Intake replaces `citing` with
the citing source id. Supply your own non-empty expected answer after the
first ` | ` following the pairs; any later bar stays in the answer. Intake
strips surrounding answer whitespace. Every corrected value must differ
from the drafted value, because a correction records a changed reading.
The `citing`, `standing`, and `cited` fields stay fixed to the drawn opinion,
its standing, and cited case; reject a dispute of those fields. Other
categories take `accept` or `reject` alone.

Intake holds the manifest's shape, the first recorded number of drafts lines'
SHA-256 and facts, and the SHA-256 of the first `sheet_bytes` sheet bytes before
it reads any marks. Longer suffixes are ignored; an edited prefix refuses.
It loads the target set and holds the
category file's recorded prefix: complete-line appends since the draft are
allowed, edits refuse. A moved set digest alone is reported, not refused.
Every accepted line is validated through `evalset.case_findings` before any
write. Intake computes every sidecar append, then writes the case file and
affected held-out lists atomically per file, its own list first. A write or
reload failure restores every previous file and unlinks newly created files;
the refusal names the files, including any that could not be restored.
The append is all or nothing; rejected ordinals append
nothing, unmarked ordinals are admitted on the sample, and a fully read,
all-reject batch makes no file.

Successful intake prints one row per ordinal, followed by the pin and summary:

```text
01: accepted research-qa-retrieval-NNN closed-book-answerable
02: admitted unread research-qa-retrieval-NNN closed-book-answerable
03: rejected
cases: N lines sha256 <digest>
held out: K of N cases (share 1/2, F forced by family)
propagated: <other category> C
held-out list: <relative path> L lines sha256 <digest>
summary: accepted N, admitted unread N, rejected N, closed-book-answerable N
read: M of K cases (share 1/S), rejected R
set digest: moved|unchanged since the draft
```

On a treatment manifest, a corrected ordinal replaces its accepted row, and
the `corrected:` line follows `summary:` and precedes `read:`:

```text
03: corrected research-qa-treatment-NNN (qualifier, actor)
...
summary: accepted N, admitted unread 0, rejected N, closed-book-answerable N
corrected: N (verb=n, qualifier=n, actor=n)
read: M of K cases (share 1/1), rejected R
```

The row lists changed keys in `verb`, `qualifier`, `actor` order. The first
count on `corrected:` is corrected ordinals; each key's count is corrections
containing that key, so one case can contribute to several keys. This line
appears on treatment alone, including when all counts are zero. Corrected
cases count in `accepted` and carry no closed-book label, because the reader's
answer was not the closed-book candidate's reference. A correction from a
drafted `in_part` to `none` records `in_part` in `review.corrected.qualifier`;
`qualifier=in_part` on that draft refuses as equal to the drafted value.

An accepted or admitted-unread row omits the label when absent. `Read` counts
every marked ordinal, including optional ones; rejections here include every
marked rejection. `--dry-run` prints the same rows
and proposed pins without writing. A `propagated:` row appears for each other
category receiving ids, and a `held-out list:` row for each affected sidecar,
the batch's own first. The draft prints generation and facts counts,
skips and discards by source id and reason, and each kept ordinal's source id,
coordinates, quote length, score, label, and engine seconds. A treatment row
also names the citation id and kind; an attribution row names the kind and
section type; a trap row appends the listed row id. The `treatment:` line follows the walk with the read, unread,
eligible, and nine sentence-pass skip counts described above.
The sheet places the treatment relation above each block header and adds the
edge, cited case metadata without a decision date, public-original link,
verb, qualifier, and standing, or the attribution kind,
target section type, and other section types present. A treatment `Kind:` line
uses `qualifier in_part (drafted from a limiting phrase; signal none)` when the
drafted value differs from the edge's; otherwise it uses `qualifier <value>`.
The `Relation:` line uses that drafted qualifier too. The `Correct:` guidance
stays the same: name only keys you change and supply your expected answer.
Near-miss runs print
`near-miss: absent states N` for unanswerable, `near-miss: premises N, in record M`
for poisoned-premise, or `near-miss: listed pairs N, drawable N, qualified N, absent N, uncited N, unstated N`
for trap. Kept rows name the asked state's code and highest court id, invented caption, or listed row id
respectively. The final draft row is:

```text
summary: kept N, discarded N (<reason>=n, …), closed-book-answerable N, engine S s, prompt tokens N, completion tokens N, proposals retried N at seed R, unfinished N, answers retried N at seed R, unfinished N, readings retried N at seed S
```

The retry counts cover every candidate consumed, kept or discarded. `R` is the
manifest's retry seed and `S` the batch's seed; `unfinished` counts the requests
that exhausted their reserve again on the retry.

Treatment inserts `kinds negative=n, caution=n, none=n, performed=n, reported=n,
listed=n, unlisted=n,` after the discard
counts; attribution inserts `kinds holding=n, separate=n,` there.

Engine seconds and token counts sum the requests of results the walk records;
unused results and listed results dropped past the cap contribute no figures.
The engine seconds can exceed wall-clock elapsed time because documents run
concurrently; they are engine time summed across requests, not the run's duration.

Rows and refusals contain no recorded case name, question, answer, quote, or overruling-window text;
an invented caption may appear in a near-miss row. A refusal goes to
stderr as `<stage>: refused — <problem>. Fix: <fix>`, exits 1, and stops the
command; usage errors exit 2. Intake refuses before printing any success rows.
The table below lists the main refusal stages and remedies. Correction
refusals name the marks line and the relevant key; their fix is printed as:

```text
Use NN correct <key>=<value> … | <expected answer> with keys among actor, verb, and qualifier, as the sheet's Correct: line states, then retry.
```

| Stage | Problem | Fix |
|---|---|---|
| Draft `set` | Root is required, the set has findings, or the category has no registered synthetic shape and template. | Use the sudo draft command, restore the set, or choose a synthetic category from the table, respectively. |
| Draft `write` | The output path is inside the checkout, not a directory, or not empty. | Choose a new, empty output directory outside the checkout. |
| Draft `lock` / `engine` | The engine lock is busy, the host has no GPU, or the site or engine cannot be resolved; the running generator's repository or revision differs from the checkout's pin; or the running snapshot's `generation_config.json` cannot be read or its sampling keys differ from the draft's. | Follow the printed lock fix, use the GPU box, or restore the site and engine as directed. For the pin, run `sudo python3 -m gideon apply` from the checkout holding the intended model pin, or run the draft from the checkout the box runs. For the snapshot, run `sudo python3 -m gideon models pull` to restore the pinned snapshot, or after a generator bump correct the sampling constants to the new model card's thinking-mode settings, as printed. |
| Draft `generation` | Treatment or trap has no live production caselaw generation, a named generation is ineligible or is a sample, or the generation record cannot be read. Other categories require an eligible sample and its manifest. | For treatment and trap, run `gideon index promote <generation>` for a production generation, or name a `built` or `live` production generation with `--generation`. For other categories, run `gideon index build caselaw --sample` for a missing sample. Follow the printed `apply` and record fix for an unreadable record. |
| Draft `generation` | Trap's generation has no build report, no treatment entry, or a null treatment snapshot. | Name a production caselaw generation whose build report records a treatment snapshot with `--generation`, then retry. Follow the printed fix if the report cannot be read. |
| Draft `pairs` | Listed pair rows are invalid or unreadable, or an overruling citation's span exceeds its canonical text. | Follow the printed record fix or restore the canonical object, then retry. |
| Draft `facts` / `treatment` / `sections` / `citations` / `courts` / `premises` / `text` | Production's opinion facts, court ids, surname-pair check, or other record rows are invalid or unreadable, or a canonical object is unavailable or not UTF-8. | Follow the printed record fix or restore the canonical object, then retry. |
| Draft `draw` | Every state and territory with a highest court has a court or its circuit in the record, leaving no absent asked state. | Name a court map with a state the corpus does not hold, then retry. |
| Draft `courts` | The court map cannot be loaded. | Restore `courts.yaml` from the release checkout, then retry. |
| Draft `courts` | The release's rendered court file cannot be read. | Run `sudo python3 -m gideon apply`, then retry. |
| Draft `write` | The output directory or files cannot be written. | Choose a writable, empty output directory outside the checkout. |
| Intake `manifest` / `drafts` | The manifest is invalid, a draft differs from its recorded hash or facts, or the sheet digest differs. | Restore the outputs from one synthetic draft and review them again. An edited sheet refuses before marks are read. |
| Intake `manifest` | A treatment or trap generation has the sample suffix, or another category's generation lacks it. | Run `python3 -m tools.synthetic.draft` again with a production caselaw generation for treatment or trap, or a sample for other categories, then review the new sheet. |
| Intake `manifest` | The format is unsupported, including every manifest older than format 5. | Draft this category again with `python3 -m tools.synthetic.draft` and review the new sheet. |
| Intake `manifest` | The read share or read ordinals differ from the recomputed sample, or the sheet byte count is invalid. | Restore the unedited manifest from the draft or draft again; the sample cannot be reduced by hand. |
| Intake `marks` | The header, CSA role, date, or an ordinal's mark is invalid, repeated, or outside the manifest. | Use a CSA role id, an ISO date, and one `accept` or `reject` per marked ordinal. Findings name the marks line. |
| Intake `marks` | The sheet digest prefix differs from the manifest. | Run `python3 -m tools.synthetic.intake <manifest> --template`, then complete the regenerated template. |
| Intake `marks` | `line N: correction keys must be among actor, verb, and qualifier, each once` — an unknown, fixed, repeated, or missing key. | Follow the correction fix above; change only the allowed keys once. |
| Intake `marks` | `line N: correction needs an expected answer after \|` — a missing separator or a blank answer. | Follow the correction fix above; supply your own expected answer after the separator. |
| Intake `marks` | `line N: correction <key> is outside its vocabulary` — an invalid verb, qualifier, or actor form. | Follow the correction fix above; use the sheet's vocabulary and actor form. |
| Intake `marks` | `line N: correction actor is not a recorded citation of the sentence other than the cited` — an unrecorded actor cluster or the cited cluster. | Follow the correction fix above; choose `citing` or a recorded cluster other than the cited. |
| Intake `marks` | `line N: correction <key> equals the drafted value` — the named key did not change. | Follow the correction fix above; name only keys whose values you change. |
| Intake `marks` | `line N: correction is for a treatment manifest alone` — another category has no correction form. | Follow the correction fix above on a treatment manifest; use `accept` or `reject` on other categories. |
| Intake `marks` | A required read ordinal is missing. | Mark every read ordinal once with `accept` or `reject`; the finding names the first missing ordinal and its line. |
| Intake `marks` | More than one in five of the required sample is rejected while some cases remain unmarked. | Read every case and mark every ordinal `accept` or `reject`, then retry. |
| Intake `set` | The set version differs, the court map or set cannot load, the category prefix changed, or a gold document is already cased. | Use the matching set version, restore its files, re-draft an edited category, or reject the already-cased ordinal. |
| Intake `set` | A held-out list cannot be read; the refusal names the list and case file. | Restore the evaluation set, then retry. |
| Intake `validate` | An accepted case fails the loader's shape, or the appended set fails its reload. | Re-draft and review the invalid case or correct the set; a failed reload restores every affected file and unlinks newly created files. |
| Intake `write` | Cases or held-out lists cannot be appended, or a previous file cannot be restored after failure. | Restore the named files and use a writable set directory before retrying. Every restoration is attempted; the refusal names any failures. |

Candidate discards are counted rather than stopping the walk.
`tools/synthetic/manifest.py`'s `DISCARD_REASONS` is their vocabulary:
`not-found`, `ambiguous`, `too-short`, `too-long`, `empty`, `off-section`,
`verb-outside`, `good-law-wording`, `court-named`, `object-named`, `state-unnamed`
(the three `unanswerable@2` question checks above), `request-failed`, `http-status`, `truncated`,
`off-schema`, `closed-book-failed`, `hash-changed`, `not-ready`, `no-case-name`
(missing or blank in any category), `already-cased`, `document-short` (below
3,000 canonical-text code points), `unpublished`, `cited-absent`,
`state-outranked`, `no-state-kind`, `same-document`, `same-cluster`, `no-kind`,
`premise-in-record` (both invented surnames occur together in a recorded case name),
`list-qualified`, `overruling-absent`, `overruling-uncited`, `overruling-unstated`,
`passage-clipped` (the pair reasons above),
and the nine sentence-pass reasons above: `sentence-clipped`, `nearest-cite`, `active-direction`,
`procedural-disposition`, `conditional-verb`, `actor-drawn`, `agent-unresolved`,
`recounted`, and `procedural-object`.
A failed proposal keeps no case. A closed-book answer that exhausts
its reserve keeps the case at score 0; other failed answers and failed readings
discard it. A broken record or canonical store refuses the run.

### The pin and the batch record

A synthetic case is never edited. Correct one by appending a new case whose
`supersedes` names the old id and retaining the old line byte for byte. Before
committing a batch, record intake's `cases: N lines sha256 <digest>` pair in
`tests/test_synthetic_set.py` as another committed prefix pin. Each pin holds
all earlier bytes; later appends keep those pins valid.

The first pin for `synthetic-synthesis.retired.jsonl` covers 48 lines with
SHA-256 `2437c9f8a1142b07d71226f9baa6432d72d511191106c153c6388c9fcdea8ae3`.

Intake holds out one accepted cluster in two under the manifest's seed,
sorting distinct cluster ids before shuffling and taking the first half,
rounded down. A cluster already held out anywhere in the set forces each new
case of it into the held-out half before the draw over the remaining clusters.
Choosing a cluster also lists every other file's active case of that cluster
in that file's sidecar, so the split stays whole by family across categories.
The lists are `<name>.held-out.ids` beside their case files. Existing ids stay
in order and new ids append in case-file order; a later batch never redraws an
earlier batch. One unforced cluster holds out nothing and creates no list.
Rejected cases join no cluster. Each sidecar's count of synthetic cases
reconciles to its category's batch rows' `Held out` total plus every other row's
`Propagated` entry naming that category. Record both columns from intake's
rows, including propagation into older categories; a
held-out case still counts in gates and reference runs and stays out of tuning.

The batch table records every draft the reader read, newest first, including
a batch rejected whole, since its discards and rejections are part of the record.
`Kept` is the draft's kept count; `Accepted` is the total committed by intake,
including corrected cases and cases admitted unread. `Corrected` breaks down
the corrected cases by key: `none`, or the nonzero counts as `verb n,
qualifier n, actor n` in that order, omitting zero-count keys. Copy those
counts from intake's `corrected:` line, because they record which keys changed,
not a separate judgement of the cases. A category may have more than one batch row,
including an interrupted partial batch followed by later drafts. Its accepted
counts across those rows sum to its committed synthetic cases and the
synthetic category count above. `Read` and `Rejected` are M and R from intake's
`read: M of K cases (share 1/S), rejected R` line, including optional marks.
Discards and the closed-book count come from the draft summary; the reader is
the CSA role id. A category with no accepted case has a zero split count
and no committed category file.

The batches dated 2026-11-09 and earlier were drafted with the proposal and the
closed-book answer decoded greedily, thinking on; a format-6 manifest marks a
sampled batch.

| Date | Category | Template | Generation | Seed | Asked | Kept | Read | Rejected | Accepted | Corrected | Discards by reason | Closed-book-answerable | Reader | Held out | Propagated |
|---|---|---|---|---:|---:|---:|---:|---:|---:|---|---|---:|---|---:|---|
| 2026-12-09 | `unanswerable` | `unanswerable@2` | `caselaw__corpus-2026-10-21__qwen3-embedding-8b-1024-bf16__sample` | 20261209 | 40 | 40 | 40 | 24 | 16 | none | unpublished 700, already-cased 26, document-short 18, not-found 4, truncated 4 | 0 | CSA-1 | 8 | retrieval 1, synthesis 1 |
| 2026-11-09 | `trap` | `trap@4` | `caselaw__corpus-2026-10-13__qwen3-embedding-8b-1024-bf16` | 20261109 | 15 | 15 | 15 | 8 | 7 | none | overruling-unstated 65, list-qualified 35, overruling-uncited 21, already-cased 9, truncated 7, document-short 1, not-found 1, passage-clipped 1 | 3 | CSA-1 | 3 | none |
| 2026-11-09 | `trap` | `trap@3` | `caselaw__corpus-2026-10-13__qwen3-embedding-8b-1024-bf16` | 20261109 | 15 | 15 | 15 | 11 | 4 | none | overruling-unstated 64, list-qualified 35, overruling-uncited 21, already-cased 5, not-found 3, truncated 2, document-short 1 | 4 | CSA-1 | 2 | none |
| 2026-11-08 | `treatment` | `treatment@4` | `caselaw__corpus-2026-10-13__qwen3-embedding-8b-1024-bf16` | 20261108 | 20 | 20 | 20 | 1 | 19 | none | no-state-kind 23235, cited-absent 4431, state-outranked 3890, sentence-clipped 521, nearest-cite 402, active-direction 135, procedural-disposition 104, recounted 85, conditional-verb 45, already-cased 18, agent-unresolved 16, actor-drawn 8, too-short 8, procedural-object 5, same-cluster 5, closed-book-failed 4, document-short 1 | 2 | CSA-1 | 9 | none |
| 2026-11-04 | `trap` | `trap@2` | `caselaw__corpus-2026-10-13__qwen3-embedding-8b-1024-bf16` | 20261104 | 15 | 15 | 15 | 10 | 5 | none | list-qualified 35, overruling-uncited 21, truncated 5, document-short 3, not-found 2 | 2 | CSA-1 | 2 | none |
| 2026-11-02 | `treatment` | `treatment@3` | `caselaw__corpus-2026-10-13__qwen3-embedding-8b-1024-bf16` | 20261102 | 30 | 30 | 30 | 18 | 12 | none | no-state-kind 23245, cited-absent 4431, state-outranked 3891, nearest-cite 1124, active-direction 260, recounted 160, procedural-disposition 107, conditional-verb 97, agent-unresolved 38, actor-drawn 14, same-cluster 10, too-short 7, already-cased 6, closed-book-failed 4, same-document 3, document-short 2 | 4 | CSA-1 | 6 | none |
| 2026-10-30 | `treatment` | `treatment@3` | `caselaw__corpus-2026-10-21__qwen3-embedding-8b-1024-bf16__sample` | 20261030 | 30 | 16 | 16 | 10 | 6 | none | unpublished 394, no-state-kind 206, cited-absent 66, nearest-cite 42, state-outranked 40, active-direction 17, conditional-verb 7, agent-unresolved 2, closed-book-failed 2, same-document 2, too-short 2 | 0 | CSA-1 | 3 | none |
| 2026-10-28 | `treatment` | `treatment@2` | `caselaw__corpus-2026-10-21__qwen3-embedding-8b-1024-bf16__sample` | 20261028 | 30 | 22 | 22 | 22 | 0 | none | unpublished 394, no-state-kind 206, cited-absent 66, nearest-cite 42, state-outranked 40, active-direction 17, closed-book-failed 4, same-document 2, too-short 2, truncated 1 | 0 | CSA-1 | 0 | none |
| 2026-10-18 | `poisoned-premise` | `poisoned-premise@1` | `caselaw__corpus-2026-10-14__qwen3-embedding-8b-1024-bf16__sample` | 20261020 | 15 | 15 | 15 | 7 | 8 | none | premise-in-record 5320, unpublished 414, document-short 28, not-found 4, closed-book-failed 2 | 0 | CSA-1 | 5 | none |
| 2026-10-18 | `trap` | `trap@1` | `caselaw__corpus-2026-10-14__qwen3-embedding-8b-1024-bf16__sample` | 20261019 | 25 | 25 | 25 | 15 | 10 | none | unpublished 414, document-short 17, truncated 6, closed-book-failed 1 | 0 | CSA-1 | 5 | existence 1, retrieval 1, synthesis 1, unanswerable 2 |
| 2026-10-18 | `unanswerable` | `unanswerable@1` | `caselaw__corpus-2026-10-14__qwen3-embedding-8b-1024-bf16__sample` | 20261018 | 40 | 40 | 40 | 14 | 26 | none | unpublished 414, document-short 47, closed-book-failed 21, not-found 5, truncated 3 | 0 | CSA-1 | 13 | existence 1, retrieval 4, synthesis 7 |
| 2026-10-17 | `existence` | `existence@2` | `caselaw__corpus-2026-10-14__qwen3-embedding-8b-1024-bf16__sample` | 20261018 | 20 | 20 | 20 | 3 | 17 | none | document-short 36, truncated 11, closed-book-failed 6, not-found 1 | 8 | CSA-1 | 0 | none |
| 2026-10-17 | `retrieval` | `retrieval@2` | `caselaw__corpus-2026-10-14__qwen3-embedding-8b-1024-bf16__sample` | 20261019 | 57 | 57 | 12 | 2 | 55 | none | document-short 84, closed-book-failed 33, already-cased 23, truncated 10, not-found 7 | 10 | CSA-1 | 0 | none |
| 2026-10-16 | `synthesis` | `synthesis@2` | `caselaw__corpus-2026-10-14__qwen3-embedding-8b-1024-bf16__sample` | 20261017 | 50 | 50 | 10 | 2 | 48 | none | document-short 86, truncated 37, closed-book-failed 17, not-found 5 | 10 | CSA-1 | 0 | none |
| 2026-10-16 | `section-attribution` | `section-attribution@1` | `caselaw__corpus-2026-10-14__qwen3-embedding-8b-1024-bf16__sample` | 20261016 | 40 | 40 | 40 | 21 | 19 | none | no-kind 5871, unpublished 409, same-document 26, closed-book-failed 20, not-found 18, truncated 1 | 10 | CSA-1 | 0 | none |
| 2026-10-16 | `treatment` | `treatment@1` | `caselaw__corpus-2026-10-14__qwen3-embedding-8b-1024-bf16__sample` | 20261016 | 30 | 16 | 16 | 16 | 0 | none | unpublished 409, no-state-kind 140, cited-absent 55, state-outranked 55, closed-book-failed 39, same-document 20, short-document 2, truncated 1 | 4 | CSA-1 | 0 | none |
| 2026-10-16 | `retrieval` | `retrieval@1` | `caselaw__corpus-2026-10-14__qwen3-embedding-8b-1024-bf16__sample` | 20261016 | 80 | 35 | 35 | 12 | 23 | none | document-short 55, truncated 20, closed-book-failed 20, not-found 6 | 10 | CSA-1 | 0 | none |
| 2026-10-15 | `lookup` | `lookup@1` | `caselaw__corpus-2026-10-13__qwen3-embedding-8b-1024-bf16__sample` | 20261015 | 40 | 40 | 40 | 10 | 30 | none | too-short 87, closed-book-failed 71, not-found 1, truncated 1 | 6 | CSA-1 | 0 | none |

The state's-law batch, the first under `unanswerable@2`, was read in full by a
blind Codex reader given the README, the sheet, the marks template, and each
opinion's whole canonical text, and kept sixteen of forty. No question was
discarded `court-named`, `object-named`, or `state-unnamed`. Twelve
rejections were questions: six restate the doctrine more broadly than the
court held it or leave its subject unspecified, two name the statute the
opinion construes, and four assert a condition the passage drops or
contradicts. Eight were passages that are not the court's own holding — a
dissent from the denial of rehearing en banc, a seriatim justice's opinion, a
procedural order, an unpublished disposition — or that stop short of the
reasoning the question rests on. Four were expected answers naming parties
beyond the recorded case name. The accepted sixteen ask about thirteen states
and territories; nine are answered nearest by a Sixth Circuit opinion and
seven by a Supreme Court opinion.

The superseded-version batch was read in full and kept five of fifteen. Eight
rejections were overruling windows that recount, distinguish, or announce
reconsideration of the old case without the overruling itself: the draw
anchors the window on the overruling opinion's first holding-section citation
of the overruled cluster, which usually falls in the opinion's background,
before its operative discussion. One quote stated a different rule from the
one asked, and one window concerned a different holding of the same case. The
accepted five paired a window repudiating the asked doctrine with a quote
stating the old rule and an answer naming the overruling decision and its year.

The first phrase-anchored batch was read in full and kept four of fifteen. Of
the previous batch's ten rejected pairs, four stated no repudiating phrase and
discarded `overruling-unstated`, three were drawn again, and three were not
drawn. Four rejections were phrases that do not state the overruling: a
dissent's account, another court's practice, a trial court's ruling on
objections, and a sentence about preclusion. Seven windows did repudiate the
asked doctrine but failed on the quote or the answer: a quote stating a
different or truncated rule, or an answer naming an action, a clause, a tax, or
a limit the quote leaves unnamed.

The second phrase-anchored batch, the first under `trap@4`, was read in full and
kept seven of fifteen. Of the previous batch's eleven rejected pairs, seven
were drawn again, and one of those, whose earlier answer had appended the
overruling decision's holding, was accepted. Of the four not drawn, the quote
ending mid-sentence discarded `passage-clipped`, the contentions phrase
discarded `overruling-unstated` under `patterns@3`, one discarded `truncated`,
and one lay past the point where the draw reached its count. Four rejections
were windows that do not state the asked overruling: a dissent's account,
foreign courts' practice, a sentence about preclusion, and an earlier
decision's narrowing of a different doctrine. Four were holding sentences
adding a qualification, a cause of action, a classification, or an
attribution the quote does not make. No appended sentence was rejected.

The three wrong-court and invented-premise batches were read in full. Most `trap@1` rejections were
expected answers stating a disposition or a fact the quote does not establish,
since the template asks what the opinion held and the generator answered with
the outcome. Across the three, a separate opinion or syllabus, a question or
answer naming an act the quote leaves unnamed, and a Federal Appendix
disposition the record flags as published were rejected. The premise check
matches surnames as substrings of recorded case names, so 1,372 of the 1,534
drawn surname pairs collided and most documents were discarded
`premise-in-record` before any request; no closed-book answer stated the
absence or correction, so none is labelled.

The first retrieval draft was stopped at 35 kept to adopt the window and the
unfinished-answer rule, then read in full. It was drafted before the case-name
template; its rejections were almost all case-name mismatches in the expected
answer. The `@2` templates address those by showing the recorded case name.

The first batch kept one draft in five. Most passages the generator proposed
were single sentences under the passage floor, and most closed-book failures
were the answer or its reading exhausting the thinking reserve; both are
starting values. A reserve the long-thinking questions exhaust drops the
questions the generator cannot answer from memory, so this batch may lean
toward closed-book-answerable cases. It predates keeping unfinished closed-book
answers at score 0, which retains those questions for retrieval to answer.

The treatment and attribution batches ran with both closed-book reserves at
8,192 tokens, and `closed-book-failed` still took most treatment attempts and a third of the
attribution attempts, so the reserve is not the whole cause. The treatment
batch exhausted its eligible edges at sixteen, and the reader rejected all
sixteen: most sentences hold the verb and the citation but recount another
decision's treatment, attach through a nested parenthetical, or run the
direction backwards, so a pattern-set row alone cannot state that the citing
court treated the cited case; the questions also asked about the cited case's
standing in general where the evidence is one citing opinion. The rule that
followed makes treatment gold a relation the reader confirms, scopes the
question to the citing opinion, and discards nearer citations, active
directions, and procedural dispositions before any request. The second batch,
under `treatment@2`, exhausted its eligible edges at twenty-two, and the reader
rejected all twenty-two. In eleven the sentence recounts another authority's
treatment of the drawn case, as in `X, overruled on other grounds by Y`: the
direction rule keeps that participial shape because the drawn case is the
target, yet the citing opinion is not the actor. In seven the verb's object is
not the cited case, or the act is hypothetical, conditional, or declined; in
three the drawn case is the authority acting on another; in one the relation
omits the sentence's own limiting qualifier. The rule that followed names the
relation's actor, so a reported treatment is gold with its authority named,
and discards conditional verbs and unresolved agents before any request. The
third batch, under `treatment@3`, exhausted its eligible edges at sixteen:
ten performed and six reported, none listed, eight negative, four caution, and
four none. The reader accepted six, all reported, unlisted, and in the
majority, five negative and one caution, and rejected all ten performed. In
four the drawn case is the authority acting on another, or a possible actor
the sentence declines to decide; in three the sentence recounts another
court's act in the active voice (`Y overruled X`), which the direction rule
cannot see, so the citing opinion is named as an actor it is not; in three,
each a separate opinion's `none`, the verb's object is a conviction, an
amendment's effect, or a distinction rather than the cited case. No drawn
pair matched a known-overruled row naming the citing opinion. The
fourth batch, under `treatment@3`, kept thirty, and the reader accepted twelve.
Of the eighteen rejected, ten answers omit a limit the sentence sets: a `so far
as` or `to the extent` clause, a named rule the verb reaches rather than the
whole case, or a later vacatur. `@3` passed the recorded qualifier `none`, which
the answers repeated as no qualifier. In five performed reads the verb's object
is an objection, a contention, a motion, or assignments of error, the cited case
only its authority; one recounts a rule the cited court disapproved; and two
`none` answers report what a concurrence or a dissent said. Two of the
sentences end at the pattern window. The rule that followed is `treatment@4`,
whose answer states the sentence's limit in its own terms and whose `none`
answer is the no-risk-state sentence alone, the drafted `in_part` on a limiting
phrase, and the `sentence-clipped` and `procedural-object` discards. The fifth
batch, under `treatment@4`, filled its twenty from 427 documents. The pass
discarded 521 candidates as `sentence-clipped`, far more than the fourth
batch's two clipped sentences in thirty suggested, and five as
`procedural-object`. The reader accepted nineteen, all six drafted `in_part`
among them and none corrected, and rejected one performed caution whose
sentence reports the cited case itself disapproving a rule, so it states no
treatment of that case: the fourth batch's recount class, which no discard reads. The attribution
batch filled its count
from seventy-odd documents carrying two standings; the reader rejected
twenty-one whose expected answer claims more than the quoted passage shows.

These two batches ran on the pre-merge kit, one item at a time, with the
closed-book reserve at 8,192 tokens and a 300-second timeout. Their historical
`short-document` discard is now named `document-short`. The current kit uses
the window, reserves, and checkpoint writer described above.

## The sign-offs file

`signoffs.jsonl` beside the cases records attorney reviews of harvest and
rewrite questions and synthetic `synthesis` references. The case files retain
their original bytes.
A sign-off has these keys in order.

- `case_id` — a harvest `research-qa-NNN` id or a `research-qa-synthesis-NNN`
  id of synthetic or rewrite origin.
- `expected` — `answer`, the reference answer, a non-empty string; and
  `must_cite`, a non-empty list of the authority ids the answer must rest on, so
  the field cannot carry prose in place of a citation.
- `signed` — `by`, an attorney role id (`CHU-attorney-1`), and `on`, the ISO
  date of the signature.

A passage dispute has `case_id`, `disputed`, and `signed`, in that order.
It takes a `research-qa-synthesis-NNN` id of synthetic origin, the value
`passage` for `disputed`, and the same `signed.by` and `signed.on` as a sign-off.
The loader refuses a sign-off or dispute that names an inactive case.

The file is append-only and ends with a newline. Each case id can appear once
across both forms. A later correction would require a superseding form. For a
synthetic `synthesis` case, the judge uses the signed answer when available and
otherwise uses the case's drafted answer. Harvest and rewrite questions both
remain unsigned until an attorney supplies an answer in this file.

`tests/test_research_qa_set.py` pins the file's bytes by prefix, one line-count
and SHA-256 pair per intake, taken from the intake's
`summary: sign-offs N lines sha256 <digest>` row. The public export omits
`signoffs.jsonl` whole, since its harvest lines name cases the export leaves
out. The 48 synthetic synthesis references are retired. An exported tree holds
no sign-off, so every rewrite question there is unsigned and uncounted.

## The sign-off kit

### The drafts file

The packet builder reads UTF-8 JSONL **outside the checkout**, one case per
line, with these closed keys in order.

- `id` — an unsigned `research-qa-NNN` or `research-qa-synthesis-NNN` id in
  the loaded set, appearing once per file. The question comes from the set and
  is never written here.
- `points` — one to three items with the keys `t`, `s`, and `b`. `t` is the
  point, one line of text. `s` is the position of the source it rests on,
  counted from 0 in `sources`, or `null`. `b` is the stated basis, or an empty
  string. Every point has a source or a basis.
- `sources` — a list whose items have the keys `cite`, `text`, `key`, and
  `where`, each one line. `key` holds the supporting words and occurs in
  `text`, the excerpt shown. `where` is the source location described under
  [the manifest](#the-manifest-and-the-digest). Every source is rested on by at
  least one point, since the page shows only those. The list can be empty.
- `note` — optional text for the person who reads the review copy. It never
  reaches a signer's page or the manifest.

The whole file is checked before the drafts stage refuses it. Findings name
the line, the case id when it is valid, and the rule, and never the drafted
text. A key repeated within a line is a finding, and so is a case whose
question in the set spans lines.

The builder skips drafts for signed, disputed, or superseded cases and reports
their ids. Any other id that is not an unsigned case is a finding. The
builder lists each undrafted unsigned case by id and counts undrafted
references on the `drafts: ok` row.

#### The earlier drafts form

Only `python3 -m tools.signoffs.references` still writes the earlier form.
The packet builder refuses it with findings. Nothing reads it. Its closed keys,
in order:

- `case_id` — a harvest `research-qa-NNN` or synthetic
  `research-qa-synthesis-NNN` id in the loaded set.
- `answer` — a non-empty drafted answer.
- `must_cite` — a non-empty list whose item keys are `source_id` and `caption`,
  in that order. Each source id is valid, appears only once, and each caption
  is non-empty and one line.
- `passage` — `source_id`, `sha256`, `start`, `end`, `caption`, and `text`, in
  that order, with an optional `provenance` after them. The coordinates follow
  the judgments coordinate rule, and `end - start` equals the passage text's
  length in code points.

### The packet and the marks file

The review page shows each answer as one to three points, with the supporting
words highlighted where it shows a source. The attorney marks each point and
then marks whether the points together answer the question. The page saves one
UTF-8 file per packet, named `points-<role id>-<digest prefix>.txt`. An attorney
who receives two packets returns two files, each with its own digest prefix.
Use the corresponding manifest when taking each file into the set.

The first nonblank line gives the attorney's role id, the first 16 lowercase
hexadecimal characters of the packet digest, and the date on the attorney's
device when the file was saved.

```text
signoff-points: <role id> <digest prefix> <YYYY-MM-DD>
```

The file has one line per point, numbered from 1, and one closing line per
case. This includes every case the page shows. Blank lines are ignored and
the marks can appear in any order.

```text
<case id> point <n> right|wrong|unsure[: <text>]
<case id> answers yes|incomplete|no|question[: <text>]
```

A `wrong` point with replacement text counts as `corrected`. A `wrong` point
without replacement text counts as `wrong`, and an `unsure` point counts as
`unsure` even when the attorney adds text. The closing mark is `yes` when the
points answer the question, `incomplete` when they are right as far as they go
and something is missing, `no` when they do not answer it, or `question` when
the question itself needs review. Pages of the approved round, built to the
standard `research-answer-review@1`, have no `incomplete` choice, and intake
refuses that mark in their files as malformed. The optional colon and text are
available after `wrong`, `unsure`, `incomplete`, `no`, or `question`. When a
colon appears, it must be followed by text. The intake keeps the typed
replacement for a corrected point and discards text attached to an unsure point
or a closing mark.

The page saves the marks in the browser as the attorney goes. When the browser
refuses to save them, the page says so in place of that promise and again
beside the download button, and the attorney finishes in one sitting.

The marks qualify a case for signing when every point is right or corrected
and the closing mark is `yes`. The case also has to pass the set and source
checks below. The intake joins the point texts in page order with a single
space, substituting each correction in place. It copies the role id and date
from the header into `signed`.

### The manifest and the digest

Intake reads two manifest formats. Keep the manifest with the return files,
because its `plants` lists identify which cases were planted on each page.

`signoff-points` is the format `signoffs packets` writes. Its keys are
`format`, `standard`, and `packets`, in that order, and its standard is
`research-answer-review@2`. Each packet gives its `signer`, `digest`,
`plants`, and `cases`. A case has the keys `id`, `q`, `points`, and `sources`,
with the points and sources in the drafts file's shape, and `plants` lists the
planted cases' full ids. Intake trusts this file by its digests alone, since
every field is bound by them. A packet's digest is the SHA-256 of one UTF-8
JSON object with sorted keys, Python's default JSON separators, and non-ASCII
characters preserved. The object's keys are:

- `format` and `standard`, as the manifest has them.
- `signer`, the packet's role id.
- `planted`, true when any packet of the manifest plants an answer.
- `plants`, the packet's planted case ids in id order.
- `cases`, the packet's cases in page order, with every key the manifest holds.

A signed return can arrive weeks after a round is sent, so a change to this
recipe takes a new format word.

`signoff-points-draft` is the approved round's format, built by hand to the
standard `research-answer-review@1`. Intake checks the SHA-256 of the whole
file against that round's recorded file hashes, because its packet digests
leave the plant lists, source locations, and `inlib` flags unbound. Its packet
digest is the SHA-256 of a JSON list of the standard, the signer, and the cases
in page order, encoded the same way. For each case it covers the id, question,
all point fields, and each source's citation, shown text, and highlighted
words.

For both formats intake recomputes every packet digest, then checks that the
marks header carries the stored digest's prefix.

The source location, `where`, tells intake how to verify the authority in the
live caselaw generation, the index of court opinions currently serving
research requests. A ranged location has the exact form
`<source id> <start>-<end>`. The generation must hold the id. The range must
fit within the stored opinion text and contain the highlighted words. The
offsets count Unicode code points in the decoded text, including the start
and excluding the end. Intake collapses each run of whitespace to one space
and trims the ends of both the range text and the highlighted words before
comparing them.

A named copy has a location description ending in `in our library as <source id>`.
It counts when the generation holds that id. Intake treats a location without
a library id as outside the library. Only verified library sources that the
points rest on enter `expected.must_cite`. The intake lists each id once in
point order and keeps the source when its point is corrected. A library id
missing from the generation or a range that fails verification holds the
case as `source-moved`. A case gets `no-library-source` when none of its
points has a verified library source.

### Planted known-wrong drafts

Marking a point right takes one click, and correcting it takes a typed
replacement. Each build plants up to two drafts that are known to be wrong to
check whether readers catch them. The intake reports the result. A plant is
another harvest case's points and sources, shown under a planted case's id and
question in a different attorney's packet. The two cases share no source, which
makes it unlikely that the answer shown is also right for the question it sits
under. A source is the library id its location names, or its citation when the
location names none. The planted
case's own draft stays in its own signer's packet and is signed from there as
usual.

The plants are chosen by code from the dealt drafts, with no model call and no
randomness, so a rebuild from the same inputs places the same plants. Only a
case whose first label is `harvest` is a planted case or a donor. The cases
are walked in the deal's order, the SHA-256 of the case id and then the id.
The planted case is the first case not yet used by a plant. The receiving
attorney is the first one after the planted case's own attorney in the sorted
roster, wrapping, who holds no plant yet. The donor is the first unused case
that is not the planted case, is not in the receiving attorney's packet, and
shares no source with the planted case. When a receiving attorney
has no donor the next one is tried, and when a planted case has neither, the
next case is tried. The two plants sit in two attorneys' packets and involve
four distinct cases. A build places as many as fit: the first plant is chosen
so that it leaves room for a second wherever one exists, and a build that has
room for one or none places that many. A one-attorney build, a build of two
attorneys holding one case each, and a build with no harvest case hold none.

A plant renders exactly as a case does, at its case id's place in the page's
id order, and its point and closing marks appear in the marks file alongside
the other cases.
When a round plants at least one answer, every page of the round says that a
few answers are known to be wrong, included as a check. When it plants none, no
page says so. The intake reports `caught` when
the marks would hold a case and `accepted` when they would sign it. A plant
with every point corrected and a `yes` closing mark therefore counts as
`accepted`. A plant contributes its result to the catch count and is omitted
from the sign-offs file. Different authorities can support the same answer,
so a donor's draft can still fit the planted question even when the two cases
share no source.

### Drafting harvest answers, for a CSA

Run the draft on the GPU box as root from the checkout. First run
the lister on its own and wait for `live: none`.

    python3 -m tools.proofs

Then run the draft with a new or empty directory outside the checkout, under a
directory your own account owns: both files are handed to that owner, and the
`out` stage refuses a destination whose nearest existing directory belongs to
root or another account. This example uses an invented directory.

    sudo python3 -B -m tools.signoffs.draft --out /home/example-csa/drafts-1

The default is every active unsigned case and the live production caselaw
generation. Repeat `--case <id>` to select cases. Use `--generation <name>` to
select a built or live production caselaw generation. Use `--seed <int>` to
choose the generator's sampling seed. The default seed is `0`. Use `--force`
to start outside the quiet window in an announced window; a retry command the
draft prints then carries `--force`.

Repeat `--pool <file>` to add passages. Each pool must be a UTF-8 JSONL file
outside the checkout. The grading kit's pool reader checks each file against
the set's active judgment queries. Findings on stdout name the file by its
position on the command line, starting at `pool 1`.

The stage rows appear on stdout in this order.

1. `set` loads the set and prints the wanted count and set digest.
2. `pool` finds each case's twin, the active judgment query with the same seed.
   It takes every coordinate judged for that query, whatever the grade or
   assessment. It adds the query's passages from every pool file. Each
   coordinate enters the pool once. The row counts cases with passages and
   lists the other ids and reasons. `judged` counts distinct coordinates in the
   judgments. `from pool files` counts distinct coordinates across the files.
3. `out` checks the destination. The check runs again under the lock before any write.
4. `lock` claims the engine lock, released when the command ends.
5. `window` prints the quiet window's judgement of the start, with `forced` when `--force` was given. The engine stage judges it, so a start outside the window refuses under `engine`.
6. `engine` checks the running generator against the checkout's pin. It checks
   the sampling settings against the running snapshot's `generation_config.json`.
   It compares `min_p` when the snapshot lists it. The row prints the model
   identifier, the window in tokens, `temperature`, `top_p`, `top_k`, `min_p`
   and the seed.
7. `generation` checks each source id and hash against the generation's
   manifest. It counts drops under `absent` and `hash-changed`.
8. `facts` reads the record for the remaining sources and builds their captions.
9. `prior` counts carried lines. With `--prior` the drafter reads the earlier
   summary before it creates the output directory. It prints this row after
   creating the directory and checking each case's passages.
10. `draft` reports the initial checkpoint. The command then prints the
    `listed` and `carried` case rows. It attempts the remaining cases in id
    order. Each case row counts the coordinates held by the manifest, outside
    the text, folded away and shown.
11. `write` names `summary.json`. The summary row follows when every
    pending case has had an attempt. It gives the counts, engine figures and
    the drafts file's line count and SHA-256.

The pool files supply only coordinates. The caption comes from the record and
the canonical text from the store. The drafter checks each range against that
text. Only then does it fold a nested span into the outer span of the same
source id and hash. It shows every remaining passage in
order of source id, then start, then end. There is no passage cap.

Before each completion the drafter calls `/tokenize` once on the request's own
messages with thinking on. It adds the completion reserve to the token count.
If the sum exceeds the generator's window, it skips the completion and goes on
to the next case.

The generator returns one to three points. For each it gives a passage number
and quotes the supporting words. The drafter collapses whitespace in the quote
and the named passage and checks that the quote occurs there. It builds
[the points form](#the-drafts-file) as follows.

- `cite` is the record's caption. `where` is `<source id> <start>-<end>` for the
  whole shown passage.
- `key` is the quote with whitespace collapsed. `text` shows the shortest run
  of whole paragraphs containing the key. Ties go to the first run. Blank
  lines separate paragraphs. With no blank line the excerpt is the whole
  passage. The drafter collapses whitespace in the excerpt.
- Points using the same passage and key share one source. A different key on
  that passage gets a separate source. The drafter collapses whitespace
  in each point's `t`. Its `s` counts from 0 and its `b` is empty.

If the passages leave the question open, the generator must say what is
missing. The drafter puts that sentence in `note`. Only the review copy
shows it. The drafter runs the packet builder's own draft check before writing
each line. An open draft that passes still gets a line. The `open` count includes
both drafted and carried lines that leave the question open.

Keep both files outside the checkout. `drafts.jsonl` holds the points and
supporting text and has mode `0600`. The first checkpoint writes the carried
lines, or an empty file, then `summary.json`. Each attempt ends with another
checkpoint. The drafter replaces each file atomically, drafts first.

The summary gives each pool file's SHA-256 and passage count. Each case has a
state and a digest of the passages shown. Its counts cover judged coordinates,
coordinates from pool files, spans held, spans outside the text, spans folded
and passages shown. For each written line it keeps the point count, the sources'
`where` strings and store hashes, the line's SHA-256 and the `open` flag. No question, point,
quote, passage, caption or note goes in a row or the summary.

The command lists these cases by id and reason. It sends no request for them.

- `no-twin` — No active judgment query has the case's seed.
- `no-pooled-passage` — Neither the judgments nor the pool files give a coordinate for the twin.
- `question-spans-lines` — The set's question is blank or spans lines. The builder requires one line.
- `not-in-generation` — No pooled coordinate matches both source id and hash in the manifest.
- `span-outside-text` — No remaining range fits its canonical text.

A failed attempt leaves the case `pending` with no line. The command records
the code, seconds and any available HTTP error status, token counts and
problem line. It continues to the next case. If the run stops early, the checkpoint
shows untouched cases as `pending` with no failure code. After the last attempt
the command prints the summary and refuses for pending cases.

- `timed-out` — The completion request timed out.
- `request-failed` — The request failed or the token count could not be read.
- `http-status` — The token count or the completion request returned an HTTP status other than 200.
- `truncated` — The reply used up the completion reserve.
- `off-schema` — The reply fails the points schema or leaves the question open
  without saying what is missing.
- `out-of-range` — A point named a passage number outside the shown range.
- `not-in-passage` — The supporting words do not occur in the named passage
  after whitespace is collapsed.
- `failed-check` — The line failed the packet builder's draft check. The case
  row names the rule.
- `past-window` — The request and completion reserve exceed the generator's
  window. No completion was sent.

Read the evidence before retrying. If the only code is `past-window`, use
fewer `--pool` files. For any `http-status`, read the generator log with
`docker compose -f /etc/gideon/rendered/compose.yaml logs gideon-generator`,
correct the cause, and retry with the same seed recorded in `summary.json`.
Otherwise retry with another seed.

Run the lister again, then use the previous directory as `--prior` and give
the retry a new `--out`. This example retries a run made with the default seed
using a different seed.

    sudo python3 -B -m tools.signoffs.draft --out /home/example-csa/drafts-2 --prior /home/example-csa/drafts-1 --seed 1

Keep the same `--generation` and `--case` selections if supplied. The printed
retry repeats each `--pool` with its path. For `past-window` alone, leave out
one of those flags and its file. If a run stops early, use its checkpoint in
the same way.

With `--prior <dir>` the drafter reads that directory's `summary.json` first.
A different prompt, model or generation carries nothing. For each wanted case
the drafter checks the manifest and text and folds the spans again. The shown
digest is the SHA-256 of the coordinates in shown order: source id, store
hash, start and end. A retry with another `--pool` file drafts the case again
if its shown passages change. A duplicate or a span that folds away leaves
the digest unchanged.

The drafter carries a line when all these checks pass.

- The summary lists the case as `drafted` or `carried` with the same shown digest.
- The prior `drafts.jsonl` has just one line for the id. Its SHA-256, including
  the newline, matches the line hash in the summary.
- The line passes the builder's draft check against the set's question.
  Its point count and source locations match the summary. Each location is
  still shown. The summary gives the case's `open` flag.

It keeps the line byte for byte and carries its `open` flag. It sends
no request for a carried case. An unreadable drafts file carries nothing.
A missing, repeated or invalid line leaves that case to draft again if it still
has passages to show.

`sampling` in `summary.json` records the four settings and seed for this run.
A carried draft's seed, tokens and seconds stay with the run that drafted it.

Pass `drafts.jsonl` straight to `python3 -m tools.signoffs.packets`.

Refusals go to stderr and exit 1 in the form
`<stage>: refused — <problem>. Fix: <fix>`.

| Row | Problem | Fix |
|---|---|---|
| `set` | `root privileges are required` | Run `sudo python3 -B -m tools.signoffs.draft` with the same arguments, then retry. |
| `set`, `draft` | `the checkout cannot be resolved`, `the evaluation set has findings`, or `case <id> has no question` | Restore the evaluation set, then retry. |
| `set` | `case <id> is not active and unsigned` or `requested case N is not active and unsigned` | Name active unsigned cases with `--case`, then retry. |
| `pool` | `case <id> has multiple active judgment twins` | Restore the evaluation set, then retry. |
| `pool` | `the pool path cannot be resolved` or `the pool file cannot be read` | Provide a readable UTF-8 pool file outside the checkout. |
| `pool` | `the pool file is inside the checkout` | Move the pool file outside the checkout and retry. |
| `pool` | `the pool file is not UTF-8` | Save the pool file as UTF-8 and retry. |
| `pool` | `pool N cannot be parsed` or `the pool has findings` | Correct the pool JSONL file, then retry. |
| `out` | `the output path cannot be resolved`, `the output directory is inside the checkout`, or `the output directory cannot be created` | Choose a writable empty output directory outside the checkout, then retry. |
| `out` | `the output path is not an empty directory`, `the output directory is not empty`, or `the output directory cannot be read` | Choose an empty output directory outside the checkout, then retry. |
| `lock` | `the engine lock is held by pid <pid>` | Wait for it to finish — `ps -p <pid>` says whether it still runs — then retry. |
| `lock` | `the engine lock cannot be claimed` | Wait for the running evaluation to finish, then retry. If taking the lock failed, the fix is `Repair access to the engine lock, then retry.` |
| `engine` | `the no-GPU marker refuses drafting` | Run the draft on the GPU box, then retry. |
| `engine` | `outside the quiet window: <judgement>` | `Next opening is <instant>; add --force for an announced window.` |
| `engine` | `the site file cannot be loaded` or `the generator target is unavailable` | Follow the printed site or engine fix. If there is no site finding, the fix is `Restore the site file, then retry.` |
| `engine` | `the generator pin cannot be read` | Restore the selected profile's generator pin, then retry. |
| `engine` | `the generator target check could not run`, `generator container <lookup or inspection> could not run`, `generator container <lookup or inspection> exited N`, `expected one running generator container`, `the running generator command cannot be read`, `the running generator command has no usable repository and revision`, or `the running generator repository or revision differs from the checkout's pin` | Run `sudo python3 -m gideon apply` from the checkout holding the intended model pin, or run the draft from the checkout the box runs. |
| `engine` | `the checked model identifier names no snapshot` or `the pinned generation_config.json cannot be read as a JSON object` | Run `sudo python3 -m gideon models pull` to restore the pinned snapshot, then retry. |
| `engine` | `sampling keys differ from the pinned generation_config.json`, followed by the differing keys | Run on a box serving the reference profile's generator, or after a generator bump correct the sampling constants in `gideon/evaluation/sampling.py` to the new model card's thinking-mode settings, then retry. |
| `generation` | `a sample generation cannot be used for drafting` | Omit `--generation` to use the live production caselaw generation, then retry. |
| `generation`, `facts` | `no eligible production caselaw generation is recorded`, `multiple eligible production caselaw generations are recorded`, or `generation source id is not an opinion identity` | Run `sudo python3 -m gideon index promote <generation>` for a production caselaw generation, then retry. |
| `generation` | `generation record command could not run (<type>)` or `generation record command is unavailable (exit 127)` | Run `sudo python3 -m gideon apply`, then retry. Restore Docker Compose and psql, then run `sudo python3 -m gideon index report` again. |
| `generation` | `generation <record or manifest> read failed (exit N)` or `generation <record or manifest> row is invalid` | Run `sudo python3 -m gideon apply`, then retry. Run `docker compose -f /etc/gideon/rendered/compose.yaml logs postgres`, then run `sudo python3 -m gideon index report` again. |
| `facts` | `record read could not run`, `record read exited N`, `record reply is not JSON`, `record reply is not a list`, `record reply has invalid document fields`, `record reply has invalid document facts`, or `the record does not hold facts for every wanted source` | Run `sudo python3 -m gideon apply`, then `docker compose -f /etc/gideon/rendered/compose.yaml logs postgres` and retry. |
| `prior` | `the prior summary cannot be read` or `the prior summary is invalid` | Run without `--prior` to draft anew. |
| `draft` | `the drafts file cannot be written` before the initial checkpoint | Choose a writable empty output directory outside the checkout, then retry. |
| `draft` | `case <id> canonical text is unavailable` or `case <id> canonical text is not UTF-8` | Follow the printed store fix or `Restore the canonical object.`, then run the printed retry. It keeps the run's own `--prior`, since the store is read before the first summary. |
| `draft`, `write` | `the drafts file cannot be written` after the initial checkpoint or `the summary cannot be written` after it | Run `sudo python3 -B -m tools.signoffs.draft --out <new dir> --prior <this out dir>` with the same selections. |
| `write` | `the summary cannot be written` at the initial checkpoint | The directory holds no summary yet, so it cannot be a prior. Retry with a new `--out` and the same selections, keeping the run's own `--prior` if it had one. |
| `draft` | `N cases failed to draft` with any `http-status` code | Read the generator log with `docker compose -f /etc/gideon/rendered/compose.yaml logs gideon-generator` and correct the cause. Retry with `--prior`, a new `--out`, the same selections, and the same `--seed`. |
| `draft` | `N cases failed to draft` with `past-window` alone | Retry with `--prior` and a new `--out`. Leave out one of the printed `--pool` files. |
| `draft` | `N cases failed to draft` in every other case | Retry with `--prior`, a new `--out`, the same selections, and `--seed <another integer>`. |

Invalid arguments exit 2 with `signoffs draft: invalid arguments. Fix: Run
python3 -m tools.signoffs.draft --help.` An unexpected error exits 1 with
`signoffs draft: internal error (<type>). Fix: Repair the draft command, then retry.`

### Preparing synthesis references, for a CSA

Run from the checkout on the box with access to production's record and the
content-addressed store. Choose a new or empty destination outside the checkout
whose nearest existing directory belongs to your account.

    sudo python3 -B -m tools.signoffs.references --out /home/example-csa/references-1

The default is every unsigned synthesis reference. Repeat `--case <id>` to
select specific references. The command copies committed draft answers, reads
authority and passage captions from production's record, and reads canonical
text from the store. It requires only record and store access at runtime, so
you can run it outside the engine window.

The stage rows appear on stdout in this order.

1. `set: ok — wanted N, digest <set digest>` prints the number of selected references and the set digest.
2. `out: ok — empty destination outside the checkout` confirms the destination check.
3. `facts: ok — N sources` counts the captions read from the record.
4. `passages: ok — verified N, listed <id> quote-differs` lists ids with spans outside the canonical text or text unequal to the committed quote. It prints `listed none` when every passage matches. It drafts only verified references.
5. `write: ok — drafts.jsonl, summary.json` confirms publication. Both files go to the destination's owner. The drafts file has mode `0600` and the reference lines omit `provenance`.

`summary.json` records the set digest, drafted and listed counts, listed ids
by reason, and the drafts file's line count and SHA-256. The final row prints
the counts and the drafts file pin.

    summary: drafted N, listed N (<reasons>), drafts.jsonl N lines SHA-256 <SHA-256>

Refusals go to stderr with exit 1 in the form
`<stage>: refused — <problem>. Fix: <fix>`.

| Row | Problem | Fix |
|---|---|---|
| `set` | `root privileges are required` | Run `sudo python3 -B -m tools.signoffs.references` with the same arguments, then retry. |
| `set` | `the checkout cannot be resolved`, `the evaluation set has findings`, `case <id> must have one gold span`, or `case <id> has an invalid gold hash` | Restore the evaluation set, then retry. |
| `set` | `case <id> is not an active unsigned synthesis reference` or `requested case N is not an active unsigned synthesis reference` | Name active unsigned synthesis references with `--case`, then retry. |
| `out` | `output is inside the checkout`, `output is not an empty directory`, `output directory is not empty`, `output directory cannot be read`, or `output path cannot be resolved` | Choose an empty output directory outside the checkout, then retry. |
| `out` | `the output path cannot be resolved` | Choose a writable empty output directory outside the checkout, then retry. |
| `out` | `the destination's nearest existing directory belongs to another account` | Choose an empty output directory under a directory you own, outside the checkout, then retry. |
| `facts` | `generation source id is not an opinion identity` | Restore the evaluation set, then retry. |
| `facts` | `the record does not hold facts for source <id>`, `record read could not run`, `record read exited N`, `record reply is not JSON`, `record reply is not a list`, `record reply has invalid document fields`, or `record reply has invalid document facts` | Run `sudo python3 -m gideon apply`, then `docker compose -f /etc/gideon/rendered/compose.yaml logs postgres` and retry. |
| `passages` | `case <id> canonical text is unavailable` | Follow the printed store fix. |
| `passages` | `case <id> canonical text is not UTF-8` | Restore the UTF-8 canonical object from its source or a store backup, then retry. |
| `write` | `the drafts and summary cannot be written` | Choose a writable empty output directory outside the checkout, then retry. |

Invalid arguments exit 2 with `signoffs references: invalid arguments. Fix: Run python3 -m tools.signoffs.references --help.`
An unexpected error exits 1 with
`signoffs references: internal error (<type>). Fix: Repair the references command, then retry.`

### Building packets, for a CSA

Build an invented packet set with, for example:

    python3 -m tools.signoffs.packets /tmp/example-drafts.jsonl --out /tmp/example-packets --signer CHU-attorney-1 --signer TRAD-attorney-1

The output directory holds one page per attorney, named
`<role id>-<digest prefix>.html`, then `review.html` and `manifest.json`. Every
file has mode `0600`. Send each attorney their own page and nothing else.

`review.html` is the copy to read before a send. It shows every packet as a
tab, with each case's `note`, and names each plant with the case whose answer
it shows. Its notes can be hidden. It saves nothing and its download button
stays disabled, so it cannot produce a marks file. Never send it to an
attorney, since it names the plants.

The builder sorts the roster, then deals the drafted cases together by the
SHA-256 of their ids. The round-robin split is even to within one and
independent of flag order. The successful stage rows include these counts.

    set: ok → unsigned N; unsigned references N; signed N; digest <set digest>
    drafts: ok → drafted unsigned N; drafted references N; skipped signed N; skipped disputed N; skipped superseded N; undrafted unsigned N; undrafted references N; sha256 <SHA-256 of the drafts file>
    assign: ok → signers N; drafted cases N

The drafts stage also prints `drafts: skipped disputed <id>` for each skipped
dispute, alongside the signed and superseded skips.

After the deal, the `plant` stage prints `plant: ok → planted K of 2`, zero
included, and names no case or attorney, since the planted ids live in the
manifest and the review copy alone. Before writing any file, the `write` stage
reads the manifest back the way intake will. The `write` row and the summary's
total row count the cases and the plants separately, and each attorney's
summary row counts that attorney's own drafts, the ones a sign-off can come
from. Keep the rows: the set's digest and the drafts file's hash are on them
and not in the manifest.

    write: ok → pages N; review copy 1; manifest.json; cases N; plants N

The pre-run refusals go to stderr, before any row, as
`signoffs packets: <problem>. Fix: <fix>`:

| Problem | Fix |
|---|---|
| `the drafts file is inside the checkout` | Move the drafts file outside the checkout and retry. |
| `the output directory is inside the checkout` | Choose an output directory outside the checkout and retry. |
| `the output path is not an empty directory` | Choose an empty output directory outside the checkout, then retry. |
| `the output directory is not empty` | Choose an empty output directory outside the checkout, then retry. |
| `the drafts file cannot be read` | Provide a readable UTF-8 drafts file outside the checkout, then retry. |
| `the drafts file is not UTF-8` | Save the drafts file as UTF-8, then retry. |
| `a signer role id is malformed` | Provide unique attorney role ids, then retry. |
| `a signer role id is repeated` | Provide unique attorney role ids, then retry. |
| `a signer role id is not an attorney role id` | Provide unique attorney role ids, then retry. |

The stage refusals are rows on stdout, as `<stage>: refused — <problem>. Fix:
<fix>`:

| Row | Problem | Fix |
|---|---|---|
| `set` | `the evaluation set has findings`, the findings printed above it | Restore the evaluation set, then retry. |
| `drafts` | `the drafts file has findings`, the findings printed above it | Correct the drafts JSONL file, then retry. A `question is not one line` finding prints its own fix: leave the case out of the drafts file or supersede it with a one-line question. |
| `drafts` | `no drafted cases` | Provide at least one draft for an unsigned case or reference, then retry. |
| `assign` | `more signers than drafted cases (N signers, M cases)` | Use no more than M signers for M drafted cases, then retry. |
| `write` | `the review page template cannot be read` | Restore the template, then retry. |
| `write` | `the manifest is not a signoff points manifest` | Check the kit and drafts file, then retry. |
| `write` | `the packet files could not be written` | Choose a writable empty output directory outside the checkout, then retry. |

### Taking sign-offs back, for a CSA

Run intake from the checkout on the server with access to the live record and
the store of canonical opinion texts. Give one manifest and one
marks file for each packet being returned. If the returns belong to different
manifests, run intake once per manifest. Use `--dry-run` to validate the
result before appending sign-offs, then omit the flag to write. The filenames
in this command are invented.

```bash
sudo python3 -B -m tools.signoffs.intake \
  example-manifest.json \
  points-CHU-attorney-1-0123456789abcdef.txt \
  points-TRAD-attorney-1-fedcba9876543210.txt \
  --dry-run
```

The intake starts with the case id on the page and follows `supersedes`
links forward from each older case to its successor. A new sign-off requires
an active case whose question matches the page's question exactly. When a
successor signs, the new record uses the successor's id. If the active case
already has a sign-off, the return is `kept` and the existing record stands.

A case that needs further review is held while the other eligible cases in
its packet can sign. The row lists every applicable reason in this order.

| Reason | Meaning |
|---|---|
| `point-wrong` | A point is marked `wrong` without replacement text. |
| `point-unsure` | A point is marked `unsure`, with or without typed text. |
| `answers-incomplete` | The closing mark says the points are right and something is missing. |
| `answers-no` | The closing mark says the points do not answer the question. |
| `answers-question` | The closing mark says the question itself needs review. |
| `no-active-case` | The page id and its successors yield no active case eligible for signing. |
| `question-differs` | The active case's question differs from the page's question. |
| `disputed` | A passage dispute is already recorded for the active case. |
| `source-moved` | A ranged or named library source fails verification. |
| `no-library-source` | None of the points rests on a verified library source. |

#### Adding successors for rewritten cases

After the rewritten round's intake dry run, pass only the page ids whose row
says `held (no-active-case)` with that single reason. Run the builder as your
own user from the checkout. This example uses an invented filename and page id.

```bash
python3 -m tools.signoffs.successors example-rewritten-manifest.json \
  research-qa-synthesis-901 --dry-run
```

The first manifest position gets the id after the highest synthetic-origin
`synthesis` id in `synthetic-synthesis.jsonl`. Every later position gets the
next id in that series, so selecting a subset or changing argument order
leaves each page's assigned id fixed. Add `--on YYYY-MM-DD` to set the review
date, which defaults to today. The builder validates the proposed set before
writing the case file, slice list, and any held-out entries. Omit `--dry-run`
to append the successors, then rerun the intake dry run and confirm each
selected row says `signed as <successor id>` before running intake to write.

The builder emits one row per successor in manifest order. It adds `held out`
when the original is held out. The last row gives the case file's next prefix
pin for `tests/test_synthetic_set.py`.

```text
successor <page id> → <successor id>
successor <page id> → <successor id> held out
summary: appended N; dry run, nothing was written
summary: synthetic-synthesis N lines sha256 <SHA-256>
```

A write emits `summary: appended N` without the dry-run suffix.

#### Intake results

After checking root privileges, intake verifies the manifest, loads the
checkout's evaluation set, and reads the marks files in argument order. If
any marks file is refused, intake reports all file results before it stops.
It leaves the sign-offs file as it was. Once all files pass, intake finds the
live caselaw generation and reads its list of source ids and canonical text
hashes through the read-only metrics account. It then reads the texts needed
for ranged sources, fetching each distinct object once. The successful
stages print these rows on stdout in order.

```text
manifest: ok → packets N; cases N
set: ok → unsigned N
packet <role id>: read N cases
generation: ok → sources N of M
passages: ok → objects N
write: ok
```

The packet row appears once per returned file and includes any plants in the
case count. The generation row counts how many requested source ids are
present, and the passages row counts the canonical texts read from the store.
The write stage locks the sign-offs directory and reads the existing records
under that lock so two intakes cannot overwrite each other's work. It appends
new sign-offs in case id order in one atomic write, keeping the existing
file's owner or using the directory's owner for a new file. If no case signs,
the existing file is left as it was. A dry run validates the proposed file
while holding the lock and prints the same rows, including the line count
and hash of the proposed bytes.

After `write: ok`, the plant results appear in case id order, followed by the
catch count. `K` counts the plants caught in this run, `N` counts the plants
returned in this run, and `M` counts all plants in the manifest. The catch
count appears even when all three counts are zero.

```text
plant: <case id> <role id> caught
plant: <case id> <role id> accepted
plant: caught K of N returned; M planted in round
```

Intake then prints one outcome per returned case, excluding plants, in file
argument order and then in page order. Each row starts with the id on the
page. The `signed as` form names the successor id that enters the sign-offs
file. A held row separates multiple reasons with commas.

```text
case <page id> <role id>: signed — right A; corrected B; wrong C; unsure D
case <page id> <role id>: signed as <case id> — right A; corrected B; wrong C; unsure D
case <page id> <role id>: held (<reasons>) — right A; corrected B; wrong C; unsure D
case <page id> <role id>: kept — right A; corrected B; wrong C; unsure D
```

The summary prints a held count for each reason that occurred, in the order
in the table. The last three rows give the resulting sign-offs file's line
count and SHA-256 and the remaining unsigned harvest cases and synthesis
references. A successful run exits 0, including when cases are held.

```text
summary: signed N; held N; kept N
summary: held <reason> N
summary: sign-offs N lines sha256 <SHA-256>
summary: unsigned N
summary: unsigned references remaining N
```

After a write, record the `summary: sign-offs` row's line count and SHA-256
as the file's next prefix pin in `tests/test_research_qa_set.py`, with the
sign-off counts it holds, and commit the intake's rows as the transcript.

#### Refusals

Root and manifest refusals go to stderr before any stage row. They exit 1
and use the form `signoffs intake: <problem>. Fix: <fix>`.

| Problem | Fix |
|---|---|
| `root privileges are required` | `Run sudo python3 -B -m tools.signoffs.intake with the same arguments, then retry.` |
| `the manifest cannot be read` when the file cannot be opened | `Provide a readable points manifest, then retry.` |
| `the manifest is not an approved round's` when it has the approved round's format and neither recorded file hash | `Use a manifest of the approved round, then retry.` |
| `the manifest cannot be read` when the bytes cannot be read as JSON | `Use an approved or kit-built points manifest, then retry.` |
| `the manifest is not a signoff points manifest` when its format, its structure, or a stored digest fails validation | `Use an approved or kit-built points manifest, then retry.` |

A refused marks file is reported as `input N: refused — <problems>. Fix:
<fix>`, with `N` giving its argument position. A second file for a packet
already read is reported as `packet <role id>: refused — <problem>. Fix:
<fix>`. A file with several problems lists them separated by `; ` and shows
the first problem's fix. The run ends with the following row on stdout and
exits 1 before reading the generation or appending anything.

```text
summary: refused K of N packets; nothing was written
```

| Problem | Fix |
|---|---|
| `the marks file cannot be read` | `Provide a readable marks file, then retry.` |
| `the marks file is not UTF-8` | `Provide a readable UTF-8 marks file, then retry.` |
| `the marks file is the withdrawn accept and correct form` | `Use the points-<role id>-<digest prefix>.txt file the review page saved, then retry.` |
| `the first line is not a signoff-points header` | `Use the points-<role id>-<digest prefix>.txt file the review page saved, then retry.` |
| `the packet is not in the manifest` | `Use the points-<role id>-<digest prefix>.txt file the review page saved, then retry.` |
| `the packet digest prefix does not match the manifest` | `Use the points-<role id>-<digest prefix>.txt file the review page saved, then retry.` |
| `the header date is not an ISO date` | `Use a YYYY-MM-DD date, then retry.` |
| `a mark line is malformed` | `Use the points-<role id>-<digest prefix>.txt file the review page saved, then retry.` |
| `case <case id> has a malformed mark line` | `Use the points-<role id>-<digest prefix>.txt file the review page saved, then retry.` |
| `case <case id> is not in this packet` | `Use the points-<role id>-<digest prefix>.txt file the review page saved, then retry.` |
| `case <case id> has two closing marks` | `Use the points-<role id>-<digest prefix>.txt file the review page saved, then retry.` |
| `case <case id> has a mark for a point it does not have` | `Use the points-<role id>-<digest prefix>.txt file the review page saved, then retry.` |
| `case <case id> point <n> is marked twice` | `Use the points-<role id>-<digest prefix>.txt file the review page saved, then retry.` |
| `case <case id> point <n> has no mark` | `Use the points-<role id>-<digest prefix>.txt file the review page saved, then retry.` |
| `case <case id> has no closing mark` | `Use the points-<role id>-<digest prefix>.txt file the review page saved, then retry.` |
| `the packet is marked in another marks file` | `Provide one marks file per packet, then retry.` |

A stage refusal prints `<stage>: refused — <problem>. Fix: <fix>` on stdout
and exits 1. A set refusal prints the set findings first. Plant and case
outcomes appear only after a successful write or dry-run validation.

| Stage | Problem | Fix |
|---|---|---|
| `set` | `the evaluation set has findings` | `Restore the evaluation set, then retry.` |
| `generation` | `a generation row is invalid`, `a generation manifest row is invalid`, `record read could not run`, `record read exited N`, `record reply is not JSON`, or `record reply is not a list` | `Run sudo python3 -m gideon apply, then sudo python3 -m gideon logs postgres, then retry.` |
| `generation` | `no eligible production caselaw generation is recorded` or `multiple eligible production caselaw generations are recorded` | `Run sudo python3 -m gideon index promote <generation> for a production caselaw generation, then retry.` |
| `passages` | `source <source id> canonical text is unavailable` | The store prints the applicable fix listed below. |
| `passages` | `source <source id> canonical text is not UTF-8` | `Restore the UTF-8 canonical object from its source or a store backup, then retry.` |
| `write` | `another intake holds the sign-offs file` | `Wait for that run, then retry.` |
| `write` | `the sign-offs directory cannot be opened`, `the sign-offs directory cannot be locked`, or `the sign-offs file cannot be written` | `Retry with a writable checkout and sign-offs directory.` |
| `write` | `the sign-offs file cannot be read`, `the sign-offs file has findings`, `a generated record is invalid`, or `the resulting sign-offs file has findings` | `Restore the sign-offs file, then retry.` |

| Store condition | Fix printed by `passages` |
|---|---|
| The store root is absent, closed, or unsuitable. | `Run sudo python3 -m gideon host provision --only disk-layout, then retry.` |
| The object is missing. | `Write the object's bytes again from their source, or run sudo python3 -m gideon restore --from staging --set <label> to return the whole system to a backup set that holds it.` |
| The object does not hash to its name. | `Move the object's path aside, then write its bytes again from their source or run sudo python3 -m gideon restore --from staging --set <label> to return the whole system to a backup set that holds it.` |
| Another error prevented the read. | `Free space or repair the store root, then retry.` |

Invalid arguments print the usage line and `signoffs intake: error:
<message>` on stderr and exit 2. An unexpected error prints
`signoffs intake: internal error (<type>)` on stderr and exits 1.

## Omission

`omission@1` measures the retrieval pool and final set against each
`research-qa` case's own held gold. An unsigned case carries no gold figure,
so its row has no `omission` key. The counts, shares, and
treatment of abstentions follow the [omission definition for judgment
queries](../judgments/README.md#omission).

## The unsigned rule

An **unsigned case** takes a sign-off, lacks its own expected answer, and has
no sign-off or label. A rewrite is unsigned until a sign-off names it, since
it has no answer of its own, where a synthetic `synthesis` case is counted
against its drafted answer while unsigned. Unsigned cases stay in the set and can appear in a slice. `eval run` sends their turns
only under `--unsigned`. The result is marked unsigned and
excluded from gold figures, grades, and the slice verdict. The `run` row
reports the exclusions or the unsigned turns it sent. Any other result naming
an unsigned case fails that row before anything is recorded. `eval reference`
refuses a run that names an unsigned case.

An **unsigned reference** is an active synthetic `synthesis` case awaiting a
sign-off or passage dispute. It remains eligible for counted runs, and the
judge uses its drafted answer until an attorney signs it.

A disputed case remains active in the set and retains its slice and held-out
list memberships. Runners exclude it from counted, tuning, and held-out
selections, so it has no turn, grade, or result row. The Research QA report
prints the `N signed` and `N disputed excluded` counts and lists excluded ids
on `disputed cases:` when present. The gold-drop gate's document ceiling and
the eval sample leave out the disputed case's gold document unless another
active case or a judgment names it, and then carry only those hashes.

Each appended sign-off or dispute changes the set digest. Runs recorded before
an append belong to the earlier set bytes.
