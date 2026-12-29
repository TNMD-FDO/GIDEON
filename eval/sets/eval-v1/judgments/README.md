# The `judgments` queries

## What a query is

A query is a real question as a person would put it to the Legal chat — the judgment set's unit. Thirty-eight derive from the prototype harvest and fifteen are written by CHU attorneys. They live one JSON object per line in `queries.jsonl` beside this page, which the export omits until the CSAs rule on publishing harvest-derived material; that is why a public tree has this page and not the file.

## The rule

A query is never edited. A correction is a new line with a new id whose `supersedes` names the id it replaces, the old line kept byte for byte; which of the two a run reads is the eval loader's. `tests/test_judgments_queries.py` pins every committed line's bytes by prefix — `PINNED_PREFIXES`, a line count and the SHA-256 of that many leading lines, one pair per append — so an edit fails CI.

## The shape

Each line's keys, in this order:

- `id` — `judgments-001`, `judgments-002`, … in file order, one series.
- `suite`, `category`, `branch` — always `judgments`, `judgments`, and `legal` for a query.
- `question` — the text, one line, no surrounding whitespace.
- `reference_date` (optional, harvest only) — an ISO date, only where the question's own text asks for the law as of a date, a partial date resolved to the period's first day. When a question was asked is never its reference date.
- `jurisdiction` (optional, harvest only) — a list of CourtListener court ids (`ca6`, `tnmd`, `tenn`), only where the question's own text names a court or a state, a state read as its court of last resort.
- `labels` — a closed vocabulary: the origin, `harvest`, `chu-written`, or `candidate`; the wording, `verbatim` or `rewritten`; and for a harvest query its record's type, `doctrinal`, `statute`, `case-specific`, or `other`. A candidate query's labels are exactly `candidate` and `rewritten`.
- `seed` — a harvest query's harvest id (`HARV-NNN`), or a candidate query's `CAND-NNN`, shared with its research case; absent on a CHU-written query.
- `cluster_id` — `harvest-chat-<chat hash>` for a harvest query, since two questions from one chat share a subject and the standard error is clustered; a CHU-written or candidate query is its own cluster, its `cluster_id` its `id`.
- `notes` — a short process note (`follow-up folded`, `reduced to the legal question`) or empty, never question content.
- `review` — `by`, a **role id**: a harvest role and an ordinal (`CSA-1`, `CHU-attorney-1`), never a name, the CSAs keeping who holds one off the repository; `on`, the review's ISO date; `accepted_flags`, the soft redaction-flag kinds the reviewer accepted for that question, sorted, usually empty.
- `supersedes` (optional) — the earlier id this line corrects.

A query carries no `expected`, `gold`, `history`, or `kb_ids`: its relevance truth is the judgments file, and a rewritten query stands alone.
See [Follow-up cases](#follow-up-cases) for the same question asked over several messages.
For a candidate query, `authorities` belongs on the paired research case.

## The wording rule

A harvest record that is a first-turn, self-contained research question is its query verbatim, the user's cite forms and typing kept. Every other record is a minimal standalone rewrite: a follow-up folds in what its context note establishes, a `case-specific` or `other` record is reduced to the legal question underneath it, the user's phrasing kept wherever it survives, no fact added that the record does not carry, and the prototype's answer never a source.

Two records yield no query: `HARV-014`, a prompt-writing request, and `HARV-017`, a word-processor how-to.

## Follow-up cases

A follow-up case asks one active query's question across several user messages.
The reader needs the earlier messages to understand the last one. The case's
gold is the passage grades of the base query named in `judged_as`. No line in
the judgments file names a follow-up as its `query_id`.

The cases go in `followups.jsonl` beside this page, one JSON object per line.
The export omits the file. A follow-up is never edited. To correct one, append
a new line with a new id and name the old id in `supersedes`. Keep the old line
byte for byte. Only one active follow-up may name a given base query.

### The follow-up shape

Each line's keys, in this order:

- `id` — `followup-001`, `followup-002`, … in one series. The initial batch numbers the cases in active base query id order.
- `suite`, `category`, `branch` — always `judgments`, `followup`, and `legal`.
- `question` — the final user message.
- `history` — a list of one to six earlier user messages, oldest first. Each message, including `question`, is a non-empty string on one line with no surrounding whitespace.
- `judged_as` — the id of the active base query.
- `labels` — a list with one origin, `harvest-verbatim` or `written`.
- `cluster_id` — the base query's `cluster_id`.
- `notes` — the harvest turn for a verbatim case, free text or an empty string for a written case.
- `review` — `by`, the reader's role id, then `on`, the local date of import in `YYYY-MM-DD` form.
- `supersedes` (optional) — the earlier follow-up id this line corrects.

### How to word the exchange

Keep the user's phrasing wherever it survives. The exchange as a whole must
ask the base question without adding facts.

- **`harvest-verbatim`** — When the base query's `seed` names a harvest record with `turn_index` above 1, copy its `question` exactly after stripping surrounding whitespace. Write exactly one history message opening on the subject of the record's context note. Set `notes` to exactly `harvest turn N`, replacing `N` with that record's `turn_index`. The kit reports missing objects for review and keeps the user's wording.
- **`written`** — For every other query, split the whole base question between the earlier messages and a follow-up that says too little on its own. Put every exact object in the history, including its subsections. Leave the provision out of the follow-up even if it would name a different subsection. Check that the follow-up needs its history even when the base names no exact object.

### Reviewing the cases

Keep the drafts and workbook outside any checkout. Supply one UTF-8 JSONL
draft per active query with `judged_as`, `history`, `question`, and `notes`.
From the checkout, choose a new workbook name and run:

```text
python3 -m tools.judgments.followups export <drafts file> <workbook>
```

On **Cases**, compare each exchange with its base question and check the soft
redaction flags. Edit the follow-up, history and notes as needed. Mark each
verdict `read` to accept it or `redo` to request a new draft and another
export. Once every row reads `read`, import the returned workbook:

```text
python3 -m tools.judgments.followups import <workbook> --by <role id> [--dry-run]
```

Both commands refuse hard redaction flags in the follow-up, history or notes.
Import checks the whole workbook before writing. `--dry-run` runs the checks
without writing. A successful write prints the line count and SHA-256.

## Where grades come from

Grades come through the **grading kit**. The kit turns a **pool** of candidate
passages into one **packet** per query per grader. Graders return small
**grades files**, and the intake appends to the **judgments file** beside this
page. Build a retrieval pool from either stack or a cited pool from production
for the passages recorded on candidate cases. Keep packets, their manifest, and
returned grades files outside any checkout. Commit the judgments file alone.

The export omits the committed judgments file along with the queries it names. A public tree keeps this page and omits both files.

A passage is identified by its **gold-evidence coordinates** — source id,
canonical-text SHA-256, and a code-point offset range — and never by a chunk id,
because the corpus is later re-chunked and a grade must survive that change.

### The pool file

The pool file is UTF-8 JSONL kept outside the checkout, with one line per pooled query and two keys, `query_id` and `passages`. Each passage carries `source_id`, `sha256`, `start`, `end`, `caption`, `text`, and an optional `provenance` object. The builder records each retrieval stage that lists the passage and its stated rank, even beyond that stage's pool depth. The packet builder validates `provenance` as an object and omits it from the packet.

The pool builder runs on the box as root. The selected stack's Research API serves the turns. The default stack is `ci`.

```
sudo python3 -B -m tools.judgments.pool <generation> [--stack ci|production] --out <dir>
```

For each active query the builder sends one retrieve-only turn (`POST /turn`, `stop_after: retrieve`) as the eval identity on the named generation. The turn takes its scope from courts it recognizes in the question; the case's `jurisdiction` field does not narrow the pool.

The builder takes passages from the reply in this order, keeping the first occurrence of each set of coordinates.

| Stage | Pool depth |
| --- | --- |
| Dense | First 10 surviving entries in dense rank order |
| Lexical | First 10 surviving entries in lexical rank order |
| Controlling | First 5 surviving controlling seats in seat order |
| Fused | First 10 in fused order |
| Reranked | First 10 in reranked order |
| Final set | Every hit in order |

Rank gaps leave the stated ranks intact. A reply with an empty final set can still contribute passages from earlier stages. The builder reads text from the canonical text store, checks each slice against the chunk's recorded hash, and composes captions from the opinion record.

The builder publishes `pool.jsonl`, the five ranked lists below, and a content-free `summary.json` together after checking the files. The destination may be absent or empty and must be outside the checkout. A query with no passages has an empty list in every ranked file and is omitted from `pool.jsonl`. Earlier pools drew candidates from three independent builder queries for dense, lexical, and controlling retrieval.

A grader who already graded a query against one pool takes the rest of a fuller pool as a top-up, run from a checkout without root:

```
python3 -m tools.judgments.topup <full pool> <seen pool> --query <id> [--query <id> …] --out <file>
```

For each named query, active and present in both pools, it writes the full pool's passages whose coordinates the seen pool lacks, in the full pool's order with their `provenance`, as one pool-file line; a query with nothing new gets no line. The output is an absent file outside the checkout, and the packet builder reads it as any pool file. A top-up's packets are built with an `--assign` per query, naming the grader who graded it before, so the deal never hands it to someone else.

The file is checked whole, every finding reported at once, each located by
line, query id, and passage ordinal alone: the query id is a known active id
and appears once; the coordinates are valid by
`gideon/evaluation/judgments.py`'s rule; `end − start` equals the length of
`text` **in code points**; the caption is non-empty and one line; and no
coordinate repeats within a query. The builder reports the pool size per query.

### The cited pool

After switching the checkout to the new evaluation set version, run the cited
pool writer on the server from that checkout. It reads the checkout's set, so
check that the `set` row names the version holding the candidate queries.

```sh
sudo python3 -B -m tools.judgments.cited --out <file>
```

The writer takes active candidate queries paired with unsigned research cases
that carry `authorities`. It skips queries that already have a primary grade.
It resolves the recorded chunk ids on the live production caselaw generation
and its recorded chunking pipeline. A chunk id absent from that generation or
pipeline is reported by id and left out. Each query's resolved passages follow
the authorities' order, with repeated coordinates kept once.

Choose a new file in an existing directory outside the checkout. The writer
publishes one pool line per query with a resolved passage and leaves the output
absent when none resolve. Build grading packets from this file using the same
procedure as for any pool.

### Choosing the next batch, for a CSA

Attorney hours are the scarce input, so a selector proposes which queries to send next. It runs from a checkout without root, over a pool directory the pool builder wrote:

```text
python3 -m tools.judgments.batch <pool dir> --passages <n> --out <dir>
```

A pooled passage is a **hole** when no primary grade of its query has its coordinates or meets them by the metrics' overlap rule; a hole found by any stage counts. A **candidate** is an active query with at least one hole, and a query with no primary grade is a candidate whole. Each candidate is scored by how far its dense, lexical, and controlling lists disagree: the mean, over the three pairs, of one minus the shared passages over the distinct passages, each pair cut at the shorter of the two legs' longest lists in the directory. The rule is `grading-batch@1`, and its one definition is the `tools.judgments.batch` module's docstring.

Candidates are taken in score order, ties by query id, while their holes fit within `--passages`; the walk stops at the first that does not fit, so a batch is always the top of the ranking. `--passages` has no default: 96 passages is about one attorney-hour.

The output directory, absent or empty and outside the checkout, receives two files published together. `batch.jsonl` is a pool file holding each proposed query's holes in the pool's order with their `provenance`. `proposal.json` is content-free: the rule, the budget, the pool's facts, every input's digest, every candidate's rank, score, and distances, and the grader pins. A run stopped while its rows print has lost only the rows, since `proposal.json` holds everything they say. The pool directory is held to its `summary.json`'s file digests and to the checkout's queries file, so a directory altered after its draw, or a queries file appended to since, is refused with the fix to pool again.

The selector proposes and a person sends: it builds no packet and writes nothing in the checkout.

### The packet and the grades file

A packet is one query for one grader: a self-contained HTML page, no external reference of any kind, showing the role id, the query id, the question, a graded-of-total count, and per passage its ordinal, caption, text, and four grade buttons. It shows no coordinates and no provenance. Its passage order is the SHA-256 of the query id with the passage's coordinates, so both readers of a double-graded query see one order and a pool shuffled on input yields byte-identical packets. Progress survives a closed tab through the browser's storage, every access guarded so the page works without it.

Each grader's folder holds `00-instructions.html` — the scale with one worked example per grade, drawn from a published case — and one `<query id>.html` per packet, with `manifest.json` beside the folders. The manifest is content-free: the packet format number, the queries file's SHA-256, a canonical pool digest, the roster, and per packet its query id, grader, assessment, digest, and coordinates in display order.

The **packet digest** binds what the reader saw — the format number, the query id, the grader, the assessment, the question, and each passage's coordinates, caption, and text in display order — so a changed question, caption, passage, order, or assessment changes the digest and an old grades file is refused rather than joined.

What comes back is `grades-<query id>-<role id>.txt`: a first line `packet: <query id> <role id> <digest prefix>`, the prefix the digest's first sixteen hex characters, then one `<ordinal> <grade>` line per passage. It carries no text of any kind, so it can travel by any route, and is simple enough to type by hand; the intake tolerates a byte order mark, CRLF, blank lines, and a colon or tab between ordinal and grade.

### The judgments file

`judgments/judgments.jsonl` under the set root, its shape owned by `gideon/evaluation/judgments.py`. Each line's keys, in this order:

- `query_id` — the judgments id pattern, resolving to an active query.
- `source_id`, `sha256`, `start`, `end` — the gold-evidence coordinates; `sha256` sixty-four lowercase hex, `0 ≤ start < end`.
- `grade` — an integer 0–3 on UMBRELA's scale: 0 irrelevant, 1 related but does not answer, 2 partly answers, 3 answers.
- `grader` — an **attorney role id**, `CHU-attorney-N` or `TRAD-attorney-N`, never a name.
- `assessment` — `primary` or `second`. Primary lines are the yardstick; second lines exist for κ.

A (query, coordinates, grader) triple appears once, and there is at most one `primary` and one `second` line per (query, coordinates). A line carries nothing of a passage, a question, or a person. A grade is never edited: the supersede rule governs, and the first correction needed opens a ticket that adds a superseding form.

`tests/test_judgments_file.py` pins every committed line by prefix. `PINNED_PREFIXES` holds one pair per successful intake run with the file's line count and the SHA-256 of that many leading lines.

Agreement is Cohen's κ, unweighted over the four grades and again with grades collapsed at relevant = grade ≥ 2 (recall@50's line), primary against second, pooled over every passage both graded. It is computed from the file's own lines, so it is recomputable at any time.

### Building packets, for a CSA

Put the pool file outside any checkout, then run from a checkout:

```text
python3 -m tools.judgments.packets <pool file> --out <dir> --grader CHU-attorney-1 --grader TRAD-attorney-1
```

Name every grader with a repeated `--grader`; flag order does not matter, since
the roster is sorted. A grader must be an attorney role id, and the roster must
hold at least one CHU and at least one TRAD attorney. Queries with a pool are
split evenly, `chu-written` queries dealt first to the CHU attorneys, and
⌈n ∕ 10⌉ of them drawn for a second reader. The run prints a row per stage,
then the queries with and without a pool, the packets per grader, and the
double-graded query ids — ids and counts only, never a question or a passage.

Three optional, repeatable flags shape the deal:

- `--skip <query id>` leaves a pooled query out of every packet and the manifest, for a query already graded elsewhere.
- `--assign <query id>=<role id>` gives a query to a named grader, outside the even split and the second-reader draw.
- `--second <query id>=<role id>` names a second reader for an assigned query; the second reader must be someone other than the assigned grader.

When any of them is given, the summary adds the skipped ids and the assigned primaries and seconds. A top-up run names every query and its grader, for example:

```text
python3 -m tools.judgments.packets <top-up file> --out <dir> --grader CHU-attorney-1 --grader CHU-attorney-2 --grader TRAD-attorney-1 --grader TRAD-attorney-2 --assign judgments-008=CHU-attorney-1 --second judgments-008=TRAD-attorney-1
```

A batch file is built as a top-up file is, with the `--assign` and `--second` flags the selector's `next:` line prints.

The refusals, each printed with its fix:

- **the pool file is inside the checkout**, **cannot be read**, or **is not UTF-8** — move it outside and save it as UTF-8.
- **the output directory is inside the checkout**, or **is not empty** — choose an empty directory outside; a build is never merged into an existing one.
- **a grader role id is malformed**, **repeated**, or **not an attorney role id** — give unique CHU and TRAD attorney role ids.
- **the grader roster lacks a CHU attorney** or **lacks a TRAD attorney** — add one of the missing unit.
- **the pool has findings** — every finding is printed above the refusal with its line, query id, and passage ordinal; correct the pool file and run again.
- **a `--skip`, `--assign`, or `--second` is malformed, repeated, names a grader not in the roster, or conflicts with another** (a skipped query assigned, a second without an assignment, a second the same as the primary) — give each query at most one skip, one assignment, and one other second reader.
- **a named query has no pool line**, or **no pooled query remains after `--skip`** — name only queries the pool holds, and leave at least one to build.

Give each grader their own folder and the instruction page with it. Keep the manifest: the intake cannot join grades without it.

### Taking grades back, for a CSA

```text
python3 -m tools.judgments.grades <manifest> <grades file> [<grades file> …] --dry-run
python3 -m tools.judgments.grades <manifest> <grades file> [<grades file> …]
```

The intake reads the manifest and the grades files and opens no file holding a question or a passage. Each grades file is one packet and one unit: a run is **all or nothing**, so any refusal appends nothing and exits 1, with every packet's row printed first so all the problems are visible at once. Fix the named files and run again. `--dry-run` prints the same rows, summary, and κ lines and writes nothing.

The refusals, each naming the packet by query id and role id and carrying ordinals and grades only:

- **the first line is not a packet header** — the file must begin `packet: <query id> <role id> <digest prefix>`.
- **the packet is not in the manifest** — the grades file belongs to another build; use the manifest that built it.
- **the packet digest prefix does not match the manifest** — the packets were rebuilt from another pool; return the grades file from this build, or rebuild and regrade.
- **ordinal N has no grade** — every passage is graded before a packet comes back.
- **grade N is outside 0 to 3** — the scale is 0, 1, 2, 3.
- **ordinal N is not in the packet** or **is given twice** — correct the line.
- **the packet lines are already in the judgments file** — a packet is taken in once; a regrade is not an edit under the supersede rule.
- **the judgments file has findings** — restore it before appending.

A successful run appends lines ordered by query id, grader, then coordinates, and prints the count appended, the file's line count and SHA-256, and both κ lines with their pair count, query count, and the role ids that contributed pairs. Where there is no pair, or no variation, the line says so in words and prints no number.

Append the summary's file line count and SHA-256 as a pair in `PINNED_PREFIXES` in `tests/test_judgments_file.py`, after the earlier pairs and in the same commit as the appended grades. Then refill the CI sibling's sample with `index build caselaw --sample` so it holds the judged documents as gold. Check the `gold` row for the number present, any missing documents, and any changed hashes.

## What the grades measure

### The ranked list

`gideon eval run --slice judgments` scores the suite through `/turn` with
`stop_after: retrieve` by default: each query is sent to the Research service
as the eval identity and the returned pool is scored on the selected stack's
live generation. Use `--ranked <file>` to score a single stage separately or to
score a file drawn from a built generation before promotion.

The pool builder writes `ranked-dense.jsonl`, `ranked-lexical.jsonl`,
`ranked-controlling.jsonl`, `ranked-fused.jsonl`, and `ranked-reranked.jsonl`.
Each file holds the whole list for its stage as the turn's pool holds it.
The files are UTF-8 JSONL kept outside the checkout, with one line per query and
two keys, `query_id` and `ranked`. Each entry of `ranked` carries only
`source_id`, `sha256`, `start`, and `end`. The scorer uses list position as rank,
starting at 1.

The file is checked whole, every finding reported at once, each located by line,
query id, and entry ordinal alone: the query id is of the judgments pattern,
appears once, and names an active query of the slice; the coordinates are valid
by `gideon/evaluation/judgments.py`'s rule; and no coordinate repeats within a
query. A list may be empty. Length is never bounded — the metrics read the first
fifty — and the run reports the file's SHA-256, which the run row keeps beside
the definition id.

Run it with `gideon eval run --slice judgments --ranked <file> --generation <name>`,
once per stage's file, adding `--stack ci` when the file was drawn from the CI
sibling. The run needs root and the record, because it scores the file against
the generation it was drawn from: it reads that generation's manifest, and an
entry the manifest does not hold fails the run. The file names no generation,
so the pairing is kept by procedure. The pool builder writes a `summary.json`
beside the ranked files naming the stack and generation, with a line count and
SHA-256 for each file. Take `--stack` and `--generation` from the summary and
compare the SHA-256 the run's `ranked` row prints with the entry for that file. The check
against the manifest cannot do this alone, since two generations holding the
same documents under the same hashes, such as two arms built over one sample,
pass each other's files.

### The metrics, `judgments@1`

The definition's one home is the docstring of
`gideon/evaluation/rankmetrics.py`; this section states it for a driver's
author. A rule or threshold that changes takes the next `@N` rather than an edit,
as a grammar pattern and a judge prompt do, so a run recorded under one
definition is never paired with a run under another.

**Meets.** A ranked chunk meets a judged passage when both carry the same
`source_id` and the same `sha256`, and their half-open code-point ranges overlap
by at least **half of the shorter of the two ranges**. A chunk inside a judged
passage and a judged passage inside a larger chunk both meet at 1.0, which is
what lets a re-chunked index be measured against grades given under another
chunking; equal offsets in another source never meet. The threshold is a
starting value.

**Crediting.** The list is walked from rank 1, and a judged passage is credited
at most once. A chunk's gain is the highest grade among the not-yet-credited
passages it meets, and that passage becomes credited; ties break by the larger
overlap, then the lower coordinates. A chunk meeting only already-credited
passages keeps its rank, counts as judged, and gains 0; one meeting no judged
passage is unjudged and gains 0. So every gain is a distinct passage's grade,
and a run cannot be paid twice for one passage it returned in two pieces.

**The three figures**, each a **judged query's** — one with at least one primary
grade. Only `primary` lines are read; `second` lines exist for κ alone.

- **nDCG@10** — gain is the credited grade itself, the discount is
  `log2(rank + 1)`, and the ideal ranking is the query's primary grades in
  descending order, first ten. An unjudged passage holds its rank and gains 0,
  which is trec_eval's and BEIR's definition.
- **recall@50** — the relevant passages (grade 2 or more) met by at least one
  chunk among ranks 1–50, over the query's relevant passages. Meeting alone
  counts; crediting does not enter.
- **Hole@10** — the unjudged chunks among ranks 1–10 over the chunks present
  there. It qualifies nDCG@10's pessimism: a high hole means the ranking was
  measured largely against passages nobody has graded.

**An undefined figure is null**, enters no mean, and is reported by id: nDCG@10
where the ideal is 0 (no grade above 0), recall@50 where no passage is relevant,
Hole@10 for an empty list. A query with no grades yet is null on all three,
Hole@10 included — counting its trivially whole hole would let the state of the
grading, not the retriever, move the number while the set is graded a few
queries at a time. Each mean is taken over the queries where its own figure is
defined and prints that count, so the three populations differ at those edges.

**Below twenty-five judged queries** the set detects regressions and ranks
nothing, which the run's summary says whenever it applies.

**Three known limits under `judgments@1`.** A chunk that swallows two graded
passages earns the higher grade alone, so a large-chunk arm cannot reach 1.0 on
such a query; the gold-span crossing rate is the companion figure to read beside
it. And a judged passage whose canonical text the index under test does not hold
reads as not retrieved, since a ranked list states nothing about what that index
holds: it deflates recall@50 and nDCG@10 without a word. That bites at a corpus
bump or a canonicalizer change, not at Phase A, whose pools are drawn from the
very index its arms are scored on; `judgments@2` removes it. And a chunk wholly
inside a graded passage meets it at the passage's grade even when the chunk
omits the sentence that earned it, so a small-target arm can be paid for
geometry rather than evidence; a sample of such hits is read by hand before the
target is decided (the grilling session of 2026-10-16).

### The metrics, `judgments@2`

The current definition, and the one every run computes. Its one home is the
docstring of `gideon/evaluation/rankmetrics2.py`. It is `judgments@1` with the
generation's manifest as a second input, the manifest mapping each source id to
the one canonical-text SHA-256 the generation holds for it. Meets, crediting,
the three figures, and their depths and thresholds are `@1`'s, so with nothing
dropped every figure equals `@1`'s. A run recorded under one definition is
never compared with a run under the other.

**Held and dropped.** A judged passage is held when the manifest maps its
`source_id` to its own `sha256`, and dropped otherwise: *absent* when the
manifest has no row for the id, *changed* when it holds the id under another
hash. Both kinds drop, and each is reported. The unit is the passage, so two
spans of one changed document are two drops, and a document judged under two
hashes keeps the passages whose hash the manifest carries. The `gold-drop`
slice counts such a document dropped once, because it asks whether the
generation holds the set's gold documents, while this slice asks what each
query can still be scored on.

**The figures over held passages.** A query's three figures are computed over
its held passages alone, so the ideal ranking and recall's denominator count
held passages and a passage no retriever over that generation could return
does not count against it. A judged query with no held passage is a
**dropped query**: null on all three figures, in no mean, and listed. The floor
of twenty-five counts judged queries with at least one held passage.

**The report.** After the means, one line gives the dropped-passage count, its
absent and changed split, and the number of queries touched; one line per
touched query gives its id and each dropped passage as
`<source id>@<sha256>:<start>-<end>`; one line lists the dropped queries. Each
result row carries `dropped_passages`, the `dropped` list of those strings, and
`foreign_ranked`, and its `relevant_passages` counts held passages. Drops are
reported and never gated.

**A foreign entry.** A ranked entry whose `source_id` and `sha256` the manifest
does not carry, at any rank, proves the file was not drawn from that
generation. Its query is not scored, its row fails, and so does the run, as an
input error and never a metric; the report lists the query ids with the count.

**The limit that remains** is `@1`'s first and third: a chunk that swallows two
graded passages, and a chunk inside a passage paid at its grade.

The figures are reported and compared paired, and **never gated**. The slice's
own verdict is coverage and input validity: it passes when every judged query
has a ranked list and every ranked entry is held by the generation, a dropped
query passing with its null figures, and fails when a judged query has no
ranked list or a list holds a foreign entry.

### Omission

`omission@1` measures how much relevant gold a turn leaves out of its candidate
pool and final set. The pool contains the retrieved chunks, and the final set
contains the chunks selected as evidence for the answer. Relevant gold consists
of held passages with a primary grade of 2 or 3. If a turn has a stated court
scope, `out_of_scope` counts gold from known courts outside that scope.
`counted_gold` counts the remaining passages. Gold whose court is unknown stays
in that total and is also tallied in `court_unknown` on scoped turns. In the
result row's `omission` mapping, `scoped` marks turns with a stated court scope,
and `scope_out_of_corpus` marks scopes that name a court outside the corpus.

`absent_from_pool` and `absent_from_final_set` count the gold passages with no
matching chunk in the respective sets. `pool_share` and `final_set_share`
divide those counts by `counted_gold`. Both shares are null when the total is
zero. For a passage missing from the final set that has a match in the pool,
the rank of its first match in the combined retrieval order determines whether
it contributes to `outside_final_set_within_depth` or
`outside_final_set_beyond_depth`. The boundary is the turn's stage-2 reranking
`depth`, and a match at that rank counts within depth. The separate
`outside_final_set_under_floor` count records passages in this group matched
by an unpinned chunk with a reranker score below the turn's score floor. The
depth counts also cover passages lost to the document cap or token budget.

The report pools answered turns across the judgment set and gives separate
lines for scoped turns, unscoped turns, and the harvest subset. Each pooled
share divides the group's total missing passages by its total counted gold.
For a harvest query, `seed` identifies the matching harvest case, which asks the same
question. The harvest line uses the judgment query's grades because they
record passage relevance for that question. The report lists harvest queries
that hold no relevant gold and measured queries whose scopes name a court
outside the corpus.

A row marked `abstained` still carries its counts. The abstained line gives
the case IDs, counted gold, pool misses, and the depth and floor counts.
Because an abstained turn produced no answer, the pooled shares cover answered
turns alone, and no line adds omission to an abstention count or averages
the two. Omission is reported and never gates: coverage and input validity
determine the verdict. A ranked file
provides a ranked list alone, so the report marks omission as unavailable.

The stage-1 reranker trigger reads `outside_final_set_beyond_depth` across
every measured row, including abstained turns, to track gold that reached the
pool past the reranking depth and was left out of the final set. The bounded
re-plan trigger reads individual rows where `abstained` is true and
`absent_from_pool` is above zero. Those rows identify unanswered turns whose
pool missed relevant gold held by the generation.

### The model assessor

The model assessor supplements the Hole@10 report with relevance grades for
unjudged passages. It also grades passages attorneys already judged so the run
can measure disagreement on exact matches. Model grades stay in a separate
assessments file, and the judgments file holds attorney grades. Grading packets,
including supplementary packets, draw from a pool file alone, so attorneys
receive the passages without the model's grades.

On the server, run the assessor from a checkout with the grading kit. Give it
one or more pool files and an empty output directory, all outside the checkout.

```text
sudo python3 -B -m tools.judgments.assess <pool file> … --out <dir> [--prior <dir>] [--seed <int>] [--force]
```

The assessor judges the quiet window at its `engine` stage, after the `lock:`
row, and prints a `window:` row when the start passes. Started outside the
window, it refuses with `outside the quiet window` and the next opening.
`--force` starts it in an announced window, and a retry command it prints then
carries `--force`.

The output directory holds `journal.jsonl` with the grades and reasons, readable
by its owner alone, `assessments.jsonl` with the grades and coordinates, and
`summary.json` with counts, costs, and digests. The assessments file is written
when the journal holds a grade. Use `--prior` with a previous output directory
to carry forward its journal into a new run; a passage it holds is not graded
again.

A grade whose first reply runs out its token reserve unfinished is asked once
more, sampled at the generator's thinking-mode settings under a seed: `0` by
default, or the one `--seed` names. Before grading, the assessor checks those
settings against the running snapshot's `generation_config.json`. A retried
grade's journal line ends with its `retry_seed`, and `summary.json` counts the
retried grades. A grade still unfinished after its retry fails, and the
printed fix names `--seed <another integer>` for the next run.

The human core is graded once from the pool files used for the attorneys'
packets, into a directory of its own. An arm run with `--holes-only` names that
core directory or the newest `--holes-only` directory descended from it as
`--prior`. It carries every grade from the prior journal and grades only holes
it has yet to assess, so the newest `assessments.jsonl` holds all grades in the
chain so far.

The assessor writes `core.json` when a core run finishes with no failed
gradings and before a `--holes-only` run starts grading. It checks the record
against the count and digest of core grades in the prior journal. A finished
core run or a `--holes-only` run started from one can serve as a prior under
the same prompt and model. A directory written before `core.json` can serve
as a prior if its `summary.json` names the same prompt and model and matches
the journal's assessments count and digest. The journal must also cover every
primary passage, and the summary of an older core run must show no failed
gradings. The `prior:` row reports the core count and digest and whether they
were read from a record or computed from a summary. If the journal holds no
core grades or a check fails, the assessor refuses at `prior` before creating
any output files or starting to grade.

The hole writer takes one or more recorded judgments runs from the same
generation and stack. For rows that report Hole@10, it pools passages from the
top ten that match no primary judgment for the query. Each passage appears
once per query with its caption, text, and rank in each run that found it.
Choose a new file in an existing directory outside the checkout. The pool
file has mode `0600`. The writer reports IDs, counts, and the file's SHA-256
on stdout.

With `--assessed`, `eval pair` reads two runs on the same recorded generation
and stack. It prints the attorney-only verdicts first, followed by a block
that combines attorney grades with model grades for the pair's top-ten holes.
The second block reports each arm's pooled nDCG@10 and Hole@10, a paired
verdict for pooled nDCG@10, and counts of assessed and unassessed holes, with
assessed holes counted by grade and relevance. It reports the number of exact
attorney and model grade pairs and Cohen's κ on the four-grade and
relevant-or-irrelevant scales. Recall@50 is not pooled because each row records
only ten ranks. The pooled figures rest on a judge model's grades and set no
pass or fail.

```text
sudo python3 -B -m tools.judgments.holes \
    <tested run id> <comparand run id> --out <hole pool file>
sudo python3 -B -m tools.judgments.assess <hole pool file> --holes-only \
    --prior <prior dir> --out <arm dir>
gideon eval pair --run <tested run id> --against <comparand run id> \
    --assessed <arm dir>/assessments.jsonl
```

The same assessments file can accompany a ranked-list run.

```text
sudo python3 -B -m gideon eval run --slice judgments --ranked <arm ranked file> --assessed <arm dir>/assessments.jsonl --generation <arm generation>
```

The `--assessed` flag adds to the ranked-list run above. The two
lines below Hole@10 report assessed and unassessed hole counts, the distribution
of grades among assessed holes, and the disagreement rate and Cohen's κ against
attorney grades on the four-grade and relevant-or-irrelevant scales. The run
computes its metrics and verdict from the ranked list, attorney grades, and
generation manifest.

## The intake, for a CSA

The CHU attorney's questions enter through the intake, which checks each for client or case material and appends the reviewed ones. Put them in a UTF-8 text file **outside the checkout** — the intake refuses one inside it — one question per paragraph, blank lines between, each paragraph's first line the review marker `# reviewed <role id> <YYYY-MM-DD>`, with `accept=<kind>[,<kind>…]` naming any soft flag kinds accepted for that question. An invented example:

```text
# reviewed CSA-1 2026-09-22
Does an invented rule of the Example Circuit bar a second
petition filed after the example deadline?

# reviewed CSA-1 2026-09-22 accept=caption_without_reporter
What did the court hold in State v. Example about the invented doctrine?
```

A question may span lines; they are joined by one space. The intake is omitted from the export with the queries file; run from a checkout:

```text
python3 -m tools.judgments.intake <questions file> --dry-run
python3 -m tools.judgments.intake <questions file>
```

Each question gets one row — its ordinal and line, then `ok → <id>` or `refused — <reason>` and the fix — and no row or message ever prints a question's text or a flagged span. The refusals:

- **unreviewed** — the paragraph has no marker: add one.
- **malformed marker** — the `#` line is not the marker's form, or its role id or date is wrong: correct the line named.
- **accept names a hard kind** or **an unknown kind** — only the flagger's soft kinds can be accepted: take the kind out of `accept`.
- **hard flag** — a docket number, SSN, register number, phone, or email: remove or reword it; a hard kind can never be accepted.
- **soft flag not accepted** — a kind such as `caption_without_reporter` or `honorific_name`: reword it, or, if the reviewer judged it harmless, add it to that question's `accept`.
- **duplicate** — the same text as an existing query (its id named) or an earlier question in the file (its ordinal named): remove it.
- **empty** — a marker with no question under it.

Two refusals stop a run, a preview included, before any row. While another intake holds the queries directory, this one or the candidates intake, the run is refused: wait for it to finish, then run again. While the queries file holds a candidate query whose research case was never written, left by a candidates intake run that stopped, the run is refused until that run is finished: the maintaining office runs the candidates intake again and follows its fix.

A run is all or nothing: any refusal appends nothing, so fix the file and run it again; a run after a success refuses every question as a duplicate. After a successful run, add the pair its summary prints to `PINNED_PREFIXES` in `tests/test_judgments_queries.py` — beside the earlier pairs, never in place of one — and append the new ids, one a line, to the `judgments` slice's id list, `../slices/judgments/queries.ids`, which the intake does not write and the eval loader's test holds to the file's ids; both in the same commit as the appended lines, then run the gate. The questions file is the CSA's to delete once the commit is made.
